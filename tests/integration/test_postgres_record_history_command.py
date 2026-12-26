"""Execute the offline operator command on synthetic PostgreSQL histories."""

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import record_history as command

from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import _saved, copy_db
from tests.integration.test_postgres_record_import import _pin, _retired_history
from tests.unit.test_vnext_cas_publication import genesis_command

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration
ROOT = Path(__file__).parents[2]


def _target(db, repo):
    with db.transaction() as conn:
        row = conn.execute(
            """SELECT current_database() AS database, oid::text AS database_oid,
                      (pg_control_system()).system_identifier::text AS system_identifier
               FROM pg_database WHERE datname=current_database()"""
        ).fetchone()
    return {**row, **_pin(repo)}


def _run(db, action, pins, error=None, *, offline=True):
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    if offline:
        env["DUNGEONMIND_OFFLINE_DATABASE_URL"] = db._database_url
    else:
        env.pop("DUNGEONMIND_OFFLINE_DATABASE_URL", None)
        env["DUNGEONMIND_DATABASE_URL"] = db._database_url
    process = subprocess.run(
        [sys.executable, "scripts/record_history.py", action],
        input=pins if isinstance(pins, str) else json.dumps(pins),
        cwd=ROOT,
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
    )
    if error:
        assert process.returncode in (1, 2) and not process.stdout
        assert process.stderr.strip() == error
        return None
    assert process.returncode == 0, process.stderr
    assert not process.stderr
    return json.loads(process.stdout)


def test_command_round_trip_and_duplicate_attempts(copy_db):
    repo, first, second = _retired_history(SimpleNamespace(database=copy_db))
    target = _target(copy_db, repo)
    status = _run(copy_db, "status", target)
    assert status == {"status": "registered", "storage": "snapshots"}
    baseline = _run(copy_db, "stage", target)
    assert baseline["history"]["retired_revisions"] == 2
    assert baseline["status"] == "verified" and baseline["storage"] == "snapshots"
    assert _run(copy_db, "stage", target) == baseline
    assert all(key not in str(baseline) for key in (first, second, "ent:historical"))
    before = _saved(copy_db)
    pins = dict(target, history_sha256=baseline["history_sha256"])
    _run(copy_db, "convert", dict(target, history_sha256="0" * 64), "history_mismatch")
    assert _saved(copy_db) == before
    after = _run(copy_db, "convert", pins)
    assert after == dict(baseline, storage="records")
    assert _run(copy_db, "status", target) == dict(status, storage="records")
    _run(copy_db, "convert", pins, "unexpected_storage")
    _run(copy_db, "stage", target, "unexpected_storage")
    _run(copy_db, "verify", dict(pins, storage="snapshots"), "unexpected_storage")
    assert _run(copy_db, "verify", dict(pins, storage="records")) == after
    assert _run(copy_db, "restore", pins) == baseline
    _run(copy_db, "restore", pins, "unexpected_storage")
    assert _run(copy_db, "verify", dict(pins, storage="snapshots")) == baseline
    assert _saved(copy_db) == before


def test_refuse_invalid_targets_implicit_dsn_and_previous_schema(copy_db, monkeypatch):
    from tests.integration.test_postgres_graph_storage import _migration

    db = copy_db
    repo = PostgresKnowledgeRevisionRepository(db)
    repo.publish_revision(genesis_command())
    target = _target(db, repo)
    original = _saved(db)
    for key in ("system_identifier", "database_oid", "database"):
        _run(db, "stage", {**target, key: "wrong"}, "database_mismatch")
    _run(db, "stage", target, "missing_offline_database", offline=False)
    _run(db, "stage", dict(target, expected_head_revision_id="private"), "operation_unverified")
    _run(db, "stage", json.dumps(target)[:-1] + ',"database":"private"}', "invalid_pins")
    _run(db, "stage", dict(target, extra="private"), "invalid_pins")
    _run(db, "convert", target, "invalid_pins")
    assert _saved(db) == original
    stage = _run(db, "stage", target)
    staged = _saved(db)
    with db.transaction() as conn:
        _migration(conn, monkeypatch, "0051_record_storage")["downgrade"]()
    try:
        _run(
            db, "convert", dict(target, history_sha256=stage["history_sha256"]), "activation_fenced"
        )
    finally:
        with db.transaction() as conn:
            _migration(conn, monkeypatch, "0051_record_storage")["upgrade"]()
    assert _saved(db) == staged
    assert _run(db, "status", target)["storage"] == "snapshots"


@pytest.mark.parametrize("failure", ["precommit", "ack", "readback"])
def test_reconcile_at_original_pin(copy_db, monkeypatch, capsys, failure):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    repo.publish_revision(genesis_command())
    target = _target(copy_db, repo)
    baseline = _run(copy_db, "stage", target)
    pins = dict(target, history_sha256=baseline["history_sha256"])
    monkeypatch.setenv("DUNGEONMIND_OFFLINE_DATABASE_URL", copy_db._database_url)
    monkeypatch.setattr(sys, "argv", ["record_history.py", "convert"])
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(pins)))

    def fail(*args, **kwargs):
        raise ConnectionError("private details")

    if failure == "ack":
        transaction = command._OfflineDatabase.transaction

        @contextmanager
        def lose_reply(db):
            with transaction(db) as conn:
                yield conn
            fail()

        monkeypatch.setattr(command._OfflineDatabase, "transaction", lose_reply)
    elif failure == "precommit":
        audit = command._audit

        def lose_audit(*args):
            result = audit(*args)
            if result.storage == "records":
                fail()
            return result

        monkeypatch.setattr(command, "_audit", lose_audit)
    else:
        monkeypatch.setattr(command, "audit_record_conversion", fail)
    assert command.main() == 1
    output = capsys.readouterr()
    error = "committed_readback_failed" if failure == "readback" else "operation_unverified"
    assert output.err.strip() == error and not output.out
    expected = "snapshots" if failure == "precommit" else "records"
    assert _run(copy_db, "status", target)["storage"] == expected
    assert _run(copy_db, "verify", dict(pins, storage=expected)) == dict(baseline, storage=expected)
