"""Confirm, replay and roll back permanent deletions without a synthetic checkpoint."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_purge
from dungeonmind.infrastructure.postgres.record_conversion import restore_snapshot_history
from dungeonmind.infrastructure.postgres.record_conversion_audit import audit_record_conversion
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_conversion import _saved, copy_db
from tests.integration.test_postgres_record_export import _export, _publish
from tests.integration.test_postgres_vnext_deletion import Host, _graph
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "copy_db", "isolated"]
pytestmark = pytest.mark.integration


def _fence(host, kind, target) -> dict[str, Any]:
    preview = host.api.preview(request=host.request(kind, target))
    return host.fence(preview)


def test_assertion_then_entity_with_link_and_fresh_recovery(admitted):
    db, _, make = admitted
    pg = SimpleNamespace(database=db)
    source, person, ids = _person(admitted)
    original = _export(db, source)
    host = Host(pg)
    fence = _fence(host, "assertion", ids["Scout"])
    saved = host.api.confirm(**fence, confirmed=True)
    child = saved["result_revision_id"]
    assert _export(db, person) is None
    after = _export(db, child)
    assert after and ids["Scout"].encode() not in after
    link = _publish(db, make("link", child, ids["entity-op"]))
    second = Host(pg)
    again = _fence(second, "entity", ids["entity-op"])
    result = second.api.confirm(**again, confirmed=True)
    for rid in (person, child, link.published_revision_id):
        assert _export(db, rid) is None
    assert _export(db, result["result_revision_id"]) == _export(db, source) == original
    before = _saved(db)
    recovered = Host(pg)
    recovered.scope = {**host.scope, "mode": "recovery"}
    assert recovered.api.receipt(**fence) == saved
    assert recovered.api.confirm(**fence, confirmed=True) == saved
    assert recovered.api.decision(**fence) == {"status": "committed", "receipt": saved}
    assert _saved(db) == before
    assert _publish(db, make("after", result["result_revision_id"], "ent:alice"))
    with db.transaction() as conn:
        assert not conn.execute(
            "SELECT FROM dungeonmind.knowledge_revisions WHERE graph_payload IS NOT NULL"
        ).fetchall()
        assert not conn.execute(
            "SELECT FROM dungeonmind.knowledge_record_versions WHERE record_id=ANY(%s)",
            (list(ids.values()),),
        ).fetchall()


def test_first_edit_removes_snapshot_artifact_and_exact_reference_closure(copy_db):
    pg = SimpleNamespace(database=copy_db)
    repo, root = _graph(pg)
    parent = repo.get_revision(SPACE, root)
    assert parent is not None
    convert_fixture(copy_db, parent.revision)
    host = Host(pg)
    fence = _fence(host, "entity", "ent:alice")
    saved = host.api.confirm(**fence, confirmed=True)
    assert _export(copy_db, root) is None
    data = _export(copy_db, saved["result_revision_id"])
    assert data is not None
    assert b"ent:bob" in data and b"ent:alice" not in data
    assert saved["counts"]["aliases"] == 1 and saved["counts"]["assertions"] == 4
    with copy_db.transaction() as conn:
        assert not conn.execute(
            "SELECT FROM dungeonmind.knowledge_native_read_artifacts"
        ).fetchall()
    before = _saved(copy_db)
    with pytest.raises(PersistenceIntegrityError, match="after record deletion"):
        audit_record_conversion(
            copy_db, space_id=SPACE, expected_head_revision_id=saved["result_revision_id"]
        )
    with pytest.raises(PersistenceIntegrityError, match="cannot reverse a record deletion"):
        restore_snapshot_history(
            copy_db, space_id=SPACE, expected_head_revision_id=saved["result_revision_id"]
        )
    assert _saved(copy_db) == before
    assert host.api.confirm(**fence, confirmed=True) == saved


@pytest.mark.parametrize("phase", ["intervals", "receipt"])
def test_interrupted_confirmation_rolls_back_every_change_then_retries(
    admitted, monkeypatch, phase
):
    db, _, _ = admitted
    _, person, ids = _person(admitted)
    host = Host(SimpleNamespace(database=db))
    fence = _fence(host, "entity", ids["entity-op"])
    before = _saved(db)

    def fail(conn, *args):
        assert not conn.execute(
            "SELECT FROM dungeonmind.knowledge_record_versions WHERE record_id=%s",
            (ids["entity-op"],),
        ).fetchall()
        decided = conn.execute("SELECT FROM dungeonmind.deletion_decision").fetchall()
        assert len(decided) == int(phase == "receipt")
        raise RuntimeError("interrupt")

    with monkeypatch.context() as patch:
        patch.setattr(
            record_purge, "_advance_head" if phase == "intervals" else "verify_purge", fail
        )
        with pytest.raises(RuntimeError, match="interrupt"):
            host.api.confirm(**fence, confirmed=True)
    assert _saved(db) == before
    assert host.api.receipt(**fence) is None
    assert _export(db, person)
    assert host.api.confirm(**fence, confirmed=True)["result_revision_id"]


def test_concurrent_confirmation_commits_once_and_unauthorized_replay_fails(admitted):
    db, _, _ = admitted
    _, _, ids = _person(admitted)
    host = Host(SimpleNamespace(database=db))
    fence = _fence(host, "entity", ids["entity-op"])
    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(host.api.confirm, **fence, confirmed=True) for _ in range(2)]
        assert calls[0].result() == calls[1].result()
    host.scope["actor_subject"] = "intruder"
    with pytest.raises(DeletionRefused, match="unavailable"):
        host.api.confirm(**fence, confirmed=True)
    with db.transaction() as conn:
        assert len(conn.execute("SELECT FROM dungeonmind.deletion_decision").fetchall()) == 1


def test_missing_receipt_guard_cannot_authorize_purge(admitted):
    db, _, _ = admitted
    _, _, ids = _person(admitted)
    host = Host(SimpleNamespace(database=db))
    fence = _fence(host, "entity", ids["entity-op"])
    before = _saved(db)
    statement = "ALTER TABLE dungeonmind.knowledge_deletion_receipts"
    with db.transaction() as conn:
        conn.execute(statement + " DISABLE TRIGGER check_checkpoint_receipt")
    try:
        with pytest.raises(PersistenceIntegrityError, match="checkpoint receipt guards"):
            host.api.confirm(**fence, confirmed=True)
        assert _saved(db) == before
    finally:
        with db.transaction() as conn:
            conn.execute(statement + " ENABLE TRIGGER check_checkpoint_receipt")


def test_cancelled_operation_cannot_remove_records(admitted):
    db, _, _ = admitted
    _, _, ids = _person(admitted)
    host = Host(SimpleNamespace(database=db))
    fence = _fence(host, "entity", ids["entity-op"])
    host.scope["cancellation_authorized"] = True
    decision = host.api.cancel(**fence)
    before = _saved(db)
    with pytest.raises(DeletionRefused, match="cancelled"):
        host.api.confirm(**fence, confirmed=True)
    assert host.api.decision(**fence) == decision
    assert _saved(db) == before


def test_lost_surviving_row_before_verification_aborts_the_transaction(admitted, monkeypatch):
    db, _, _ = admitted
    _, person, ids = _person(admitted)
    host = Host(SimpleNamespace(database=db))
    fence = _fence(host, "entity", ids["entity-op"])
    before = _saved(db)
    verify = record_purge.verify_purge

    def damage(conn, *args):
        assert (
            conn.execute(
                "DELETE FROM dungeonmind.knowledge_record_versions WHERE record_id='ent:alice'"
            ).rowcount
            == 1
        )
        verify(conn, *args)

    monkeypatch.setattr(record_purge, "verify_purge", damage)
    with pytest.raises(PersistenceIntegrityError):
        host.api.confirm(**fence, confirmed=True)
    assert _saved(db) == before
    assert host.api.receipt(**fence) is None
    assert _export(db, person)
