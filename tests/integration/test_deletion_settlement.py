"""One terminal result under competing confirmations, cancellation and recovery."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from psycopg import sql

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import vnext_deletion as native
from tests.integration.test_postgres_absent_world import _reservation
from tests.integration.test_postgres_vnext_deletion import Host, _graph
from tests.integration.test_postgres_vnext_native_source_evidence_extension import snapshot
from tests.integration.test_postgres_vnext_pdf_deletion import _intent, _pdf
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

pytestmark = pytest.mark.integration


@pytest.fixture(params=["world", "entity", "assertion", "pdf_revision", "reserved"])
def pending(pg, request):
    kind = request.param
    if kind == "reserved":
        host, intent = _reservation(pg)
    elif kind == "pdf_revision":
        _, host, _, _, revision = _pdf(pg)
        intent = _intent(host, revision)
    else:
        _graph(pg)
        host = Host(pg)
        intent = host.request(
            kind, {"world": SPACE, "entity": "ent:alice", "assertion": "edge:1"}[kind]
        )
    args = host.fence(host.api.preview(request=intent))
    host.scope.update(cancellation_authorized=True)
    return host, args


@pytest.mark.parametrize("cancel_first", [True, False])
def test_settle_race_and_reopen(pg, pending, monkeypatch, cancel_first):
    host, args = pending
    before = snapshot(pg)
    assert host.api.decision(**args) is None
    locked, competing = Event(), Event()
    lock = native._lock_operation

    def ordered(conn, intent):
        if locked.is_set():
            competing.set()
            lock(conn, intent)
        else:
            lock(conn, intent)
            locked.set()
            assert competing.wait(5)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(native, "_lock_operation", ordered)
        if cancel_first:
            cancel = pool.submit(host.api.cancel, **args)
            assert locked.wait(5)
            commit = pool.submit(host.api.confirm, **args, confirmed=True)
        else:
            commit = pool.submit(host.api.confirm, **args, confirmed=True)
            assert locked.wait(5)
            cancel = pool.submit(host.api.cancel, **args)
    reopened = native.PostgresDeletionAuthority(pg.database, guard=host.guard)
    decision = reopened.decision(**args)
    assert decision == cancel.result() == reopened.cancel(**args)
    if cancel_first:
        assert decision["status"] == "cancelled"
        with pytest.raises(DeletionRefused, match="cancelled"):
            commit.result()
        with pytest.raises(DeletionRefused, match="cancelled"):
            reopened.confirm(**args, confirmed=True)
        with pytest.raises(DeletionRefused, match="cancelled"):
            reopened.receipt(**args)
        after = snapshot(pg)
        assert len(after.pop("deletion_decision")) == 1
        assert not before.pop("deletion_decision")
        assert before == after
        reopened.preview(request=args["request"] | {"operation_id": str(uuid4())})
    else:
        assert decision == {"status": "committed", "receipt": commit.result()}
        assert reopened.receipt(**args) == commit.result()
        assert reopened.confirm(**args, confirmed=True) == commit.result()


def test_reauthenticate_and_bind_original_decision(pg):
    host, intent = _reservation(pg)
    args = host.fence(host.api.preview(request=intent))
    with pytest.raises(DeletionRefused, match="cancellation_not_authorized"):
        host.api.cancel(**args)
    host.scope.update(cancellation_authorized=True, mode="recovery")
    with pytest.raises(DeletionRefused, match="cancellation_not_authorized"):
        host.api.cancel(**args)
    host.scope.update(mode="active", exclusive=False)
    with pytest.raises(DeletionRefused, match="shared_or_busy"):
        host.api.cancel(**args)
    host.scope.update(exclusive=True)
    assert host.api.decision(**args) is None
    host.api.cancel(**args)
    for action in (host.api.cancel, host.api.decision):
        host.scope.update(actor_subject="other")
        with pytest.raises(DeletionRefused, match="unavailable"):
            action(**args)
        host.scope.update(actor_subject=host.scope["owner_subject"])
        for change in (
            {"request": intent | {"operation_id": str(uuid4())}},
            {"preview_sha256": "b" * 64},
            {"purge_id": "purge:" + "1" * 64},
        ):
            changed = args | change
            host.scope.update(
                fenced_request_sha256=canonical_sha256(changed["request"]),
                confirmed_preview_sha256=changed["preview_sha256"],
                confirmed_purge_id=changed["purge_id"],
            )
            with pytest.raises(DeletionRefused, match="operation_conflict"):
                action(**changed)


def test_changed_target_does_not_block_settlement(pg):
    repo, first = _graph(pg)
    host = Host(pg)
    args = host.fence(host.api.preview(request=host.request()))
    repo.publish_revision(
        genesis_command(
            parent_revision_id=first, expected_parent_revision_id=first, operation_ids=["changed"]
        )
    )
    host.scope.update(cancellation_authorized=True)
    assert host.api.cancel(**args)["status"] == "cancelled"


def test_disabled_guard_or_damaged_proof_refuses_settlement(pg):
    host, intent = _reservation(pg)
    args = host.fence(host.api.preview(request=intent))
    host.scope.update(cancellation_authorized=True)
    host.api.cancel(**args)
    with pg.database.transaction() as conn:
        conn.execute(
            "ALTER TABLE dungeonmind.deletion_decision DISABLE TRIGGER protect_deletion_decision"
        )
    with pytest.raises(PersistenceIntegrityError, match="guards unavailable"):
        host.api.decision(**args)
    with pg.database.transaction() as conn:
        conn.execute("UPDATE dungeonmind.deletion_decision SET fingerprint=repeat('a',64)")
        conn.execute(
            "ALTER TABLE dungeonmind.deletion_decision ENABLE TRIGGER protect_deletion_decision"
        )
    for action in (host.api.decision, host.api.cancel):
        with pytest.raises(PersistenceIntegrityError, match="cancellation integrity"):
            action(**args)


@pytest.mark.parametrize(
    ("table", "trigger"),
    [
        ("knowledge_deletion_receipts", "protect_deletion_receipt"),
        ("knowledge_deletion_receipts", "commit_deletion_decision"),
        ("deletion_decision", "protect_deletion_decision"),
    ],
)
def test_incomplete_restore_cannot_settle(pg, table, trigger):
    host, intent = _reservation(pg)
    args = host.fence(host.api.preview(request=intent))
    host.scope.update(cancellation_authorized=True)
    host.api.confirm(**args, confirmed=True)
    relation, guard = sql.Identifier("dungeonmind", table), sql.Identifier(trigger)
    with pg.database.transaction() as conn:
        conn.execute(sql.SQL("ALTER TABLE {} DISABLE TRIGGER {}").format(relation, guard))
    try:
        for action in (host.api.decision, host.api.cancel):
            with pytest.raises(PersistenceIntegrityError, match="guards unavailable"):
                action(**args)
    finally:
        with pg.database.transaction() as conn:
            if trigger.startswith("protect_"):
                conn.execute(sql.SQL("DELETE FROM {}").format(relation))
            conn.execute(sql.SQL("ALTER TABLE {} ENABLE TRIGGER {}").format(relation, guard))
    if trigger.startswith("protect_"):
        before = snapshot(pg)
        for action in (host.api.decision, host.api.cancel):
            with pytest.raises(PersistenceIntegrityError, match="identity drift"):
                action(**args)
        assert snapshot(pg) == before
