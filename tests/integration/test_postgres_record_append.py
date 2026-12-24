"""Atomic record transitions in a separate database with an instrumented companion."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from dungeonmind.application.vnext.errors import (
    KnowledgePublicationIdempotencyConflictError,
    KnowledgeStaleParentRevisionError,
)
from dungeonmind.application.vnext.native_source_admission import plan_source_record_revision
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.domain.canonical import canonical_json
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.database import PostgresDatabase
from dungeonmind.infrastructure.postgres.record_append import (
    RecordAppend,
    commit_record_append,
    read_record_append,
)
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_migrations import _admin_url, _replace_db
from tests.integration.test_postgres_vnext_native_source_admission import _init
from tests.unit.test_vnext_native_source_admission import _request

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def isolated(database_url):
    # Never lift the activation check in the supplied database.
    name = "append_" + uuid4().hex
    url = _replace_db(database_url, name)
    with psycopg.connect(_admin_url(database_url), autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=Path(__file__).parents[2],
                env={**os.environ, "DUNGEONMIND_DATABASE_URL": url},
                check=True,
            )
            database = PostgresDatabase(url)
            with database.transaction() as conn:
                assert conn.info.dbname == name
                conn.execute("""
                    ALTER TABLE dungeonmind.knowledge_revisions
                        DROP CONSTRAINT native_record_activation_pending;
                    ALTER TABLE dungeonmind.knowledge_graph_storage
                        DROP CONSTRAINT graph_storage_activation_pending;
                    CREATE TABLE companion (
                        space_id text, publication_id text, child text, writer integer,
                        PRIMARY KEY (space_id, publication_id)
                    )
                """)
            yield database
        finally:
            admin.execute(f'DROP DATABASE "{name}"')


def _snapshot_seed(isolated):
    with isolated.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
        conn.execute("TRUNCATE companion")
    repo = PostgresNativeSourceEvidenceRepository(isolated)
    domain, profile, initial = _init(repo)
    parent = repo.get_revision(initial.space_id, initial.published_revision_id)
    assert parent is not None
    pins: dict[str, Any] = dict(domain_contract=domain, semantic_profile=profile)
    return isolated, parent.revision, pins


@pytest.fixture
def seed(isolated):
    db, parent, pins = _snapshot_seed(isolated)
    convert_fixture(db, parent)
    return db, parent, pins


def _store(conn, receipt):
    conn.execute(
        "INSERT INTO companion VALUES (%s,%s,%s,pg_backend_pid())",
        (receipt.space_id, receipt.publication_id, receipt.published_revision_id),
    )


def _command(parent, pins, key="source:1", body="one", store=_store):
    request = _request(
        space_id=parent.space_id, parent_revision_id=parent.revision_id, admission_id=key, body=body
    )
    _, child = plan_source_record_revision(parent=parent, request=request, **pins)

    def plan_locked(conn, current):
        assert current == parent
        plan, revision = plan_source_record_revision(parent=current, request=request, **pins)
        rows = tuple(
            ("evidence", item.evidence_ref_id, canonical_json(item.model_dump(mode="json")))
            for item in plan.parts.evidence
        )
        return RecordAppend(revision, rows, store)

    return dict(
        intent=RecordPublicationIntent.from_plan(key, child),
        check_access=lambda conn: None,
        expected_parent_revision_id=parent.revision_id,
        plan_locked=plan_locked,
    )


def _read(db, command):
    def check(conn, transition):
        row = conn.execute(
            "SELECT * FROM companion WHERE space_id=%s AND publication_id=%s",
            (transition.receipt.space_id, transition.receipt.publication_id),
        ).fetchone()
        if row is None or row["child"] != transition.revision.revision_id:
            raise PersistenceIntegrityError("companion mismatch")
        assert row["writer"] != conn.info.backend_pid
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        assert len(transition.opened) == 1 and not transition.closed
        return transition

    return read_record_append(
        db, intent=command["intent"], check_access=command["check_access"], verify_companion=check
    )


def test_recover_after_descendant_without_repeating_plan(seed):
    db, parent, pins = seed
    first = _command(parent, pins)
    assert _read(db, first) is None
    assert commit_record_append(db, **first) is None
    saved = _read(db, first)
    assert (
        read_record_append(
            db,
            intent=first["intent"],
            check_access=first["check_access"],
            verify_companion=lambda *args: None,
        )
        is None
    )
    second = _command(saved.revision, pins, "source:2")
    commit_record_append(db, **second)
    commit_record_append(db, **(first | dict(plan_locked=lambda *args: pytest.fail("replanned"))))
    assert _read(db, first) == saved
    assert _read(db, second).revision.parent_revision_id == saved.revision.revision_id
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        commit_record_append(db, **_command(parent, pins, body="different"))
    with pytest.raises(PersistenceIntegrityError, match="replay parent"):
        commit_record_append(db, **(first | dict(expected_parent_revision_id="other")))
    with db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM dungeonmind.knowledge_revisions "
                "WHERE graph_payload IS NULL"
            ).fetchone()["n"]
            == 3  # Converted genesis and both appends.
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM dungeonmind.knowledge_native_read_artifacts"
            ).fetchone()["n"]
            == 1
        )


def test_abort_companion_and_wrong_record_rollback_every_write(seed):
    db, parent, pins = seed

    def fail(conn, receipt):
        _store(conn, receipt)
        raise RuntimeError("injected companion failure")

    command = _command(parent, pins, store=fail)
    with pytest.raises(RuntimeError, match="injected"):
        commit_record_append(db, **command)
    assert _read(db, command) is None
    command = _command(parent, pins)

    def changed(conn, current):
        append = command["plan_locked"](conn, current)
        kind, key, body = append.rows[0]
        altered = body.replace('"support"', '"context"')
        assert altered != body
        return replace(append, rows=((kind, key, altered),))

    with pytest.raises(PersistenceIntegrityError, match="change mismatch"):
        commit_record_append(db, **(command | dict(plan_locked=changed)))
    assert _read(db, command) is None
    with db.transaction() as conn:
        assert conn.execute("SELECT * FROM companion").fetchall() == []
        assert conn.execute("SELECT * FROM dungeonmind.knowledge_record_versions").fetchall() == []
        assert (
            conn.execute("SELECT count(*) AS n FROM dungeonmind.knowledge_head_events").fetchone()[
                "n"
            ]
            == 1
        )
    commit_record_append(db, **command)
    assert _read(db, command)


@pytest.mark.parametrize("duplicate", [True, False])
def test_racing_appends_share_one_parent(seed, duplicate):
    db, parent, pins = seed
    first = _command(parent, pins)
    second = first if duplicate else _command(parent, pins, "source:2")

    def writer(command):
        try:
            commit_record_append(db, **command)
            return _read(db, command)
        except KnowledgeStaleParentRevisionError:
            return None

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(writer, [first, second])
    if duplicate:
        assert a and a == b
    else:
        assert (a is None) != (b is None)
    with db.transaction() as conn:
        assert len(conn.execute("SELECT * FROM companion").fetchall()) == 1


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM companion",
        "UPDATE dungeonmind.knowledge_heads SET head_revision_id="
        "(SELECT revision_id FROM dungeonmind.knowledge_revisions "
        "WHERE parent_revision_id IS NULL)",
        "UPDATE dungeonmind.knowledge_publication_receipts SET record_fingerprint='bad' "
        "WHERE header_sha256 IS NOT NULL",
        "UPDATE dungeonmind.knowledge_revisions SET created_at=created_at+interval '1 second' "
        "WHERE parent_revision_id IS NOT NULL",
        "DELETE FROM dungeonmind.knowledge_record_versions",
        "UPDATE dungeonmind.knowledge_head_events SET occurred_at=occurred_at+interval '1 second'",
    ],
)
def test_readback_requires_exact_companion_event_header_receipt_and_rows(seed, sql):
    db, parent, pins = seed
    command = _command(parent, pins)
    commit_record_append(db, **command)
    with db.transaction() as conn:
        conn.execute(sql)
    with pytest.raises(PersistenceIntegrityError):
        _read(db, command)


def test_snapshot_operation_cannot_be_claimed_as_a_record_append(seed):
    db, parent, pins = seed
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT publication_id FROM dungeonmind.knowledge_publication_receipts"
        ).fetchone()
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        commit_record_append(db, **_command(parent, pins, existing["publication_id"]))


def test_changed_locked_plan_fails_before_writing(seed):
    db, parent, pins = seed
    command = _command(parent, pins)
    changed = _command(parent, pins, body="substituted")
    with pytest.raises(PersistenceIntegrityError, match="locked append"):
        commit_record_append(db, **(command | dict(plan_locked=changed["plan_locked"])))
    assert _read(db, command) is None
