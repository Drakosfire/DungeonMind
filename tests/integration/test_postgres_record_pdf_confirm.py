"""Confirm an unreferenced PDF deletion without advancing or truncating history."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg import sql

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_deletion,
)
from dungeonmind.infrastructure.postgres.record_conversion import restore_snapshot_history
from dungeonmind.infrastructure.postgres.record_conversion_audit import audit_record_conversion
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_deletion_role import _service
from tests.integration.test_postgres_record_export import _export, _publish
from tests.integration.test_postgres_record_pdf_inventory import _convert_head
from tests.integration.test_postgres_vnext_deletion import Host
from tests.integration.test_postgres_vnext_native_source_evidence_extension import snapshot
from tests.integration.test_postgres_vnext_pdf_deletion import (
    _child,
    _intent,
    _pdf,
    _space,
    _upload,
)
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "copy_db", "isolated"]
pytestmark = pytest.mark.integration


def _fence(host, revision) -> dict[str, Any]:
    host.scope.update(dependent_citations=0, dependent_publications=0, shared_byte_references=0)
    return host.fence(host.api.preview(request=_intent(host, revision)))


def test_two_confirms_preserve_equal_uploads_and_recover_after_next_edit(admitted):
    db, _, make = admitted
    pg = SimpleNamespace(database=db)
    _, head, ids = _person(admitted)
    repo = PostgresNativeSourceEvidenceRepository(db)
    upload, data, revision = _upload(repo)
    _space(repo, "space:other")
    other = repo.retain_native_pdf_source(upload.model_copy(update={"admission_id": "other"}), data)
    foreign = repo.retain_native_pdf_source(
        upload.model_copy(update={"space_id": "space:other"}), data
    )
    host = Host(pg)
    fence = _fence(host, revision)
    epoch = repo.open_native_source_view(SPACE).epoch
    before = snapshot(pg)
    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(lambda _: host.api.confirm(**fence, confirmed=True), range(2)))
    assert a == b
    assert a["result_revision_id"] == head
    assert a["counts"]["pdf_bytes"] == len(data)
    assert a["counts"]["revisions"] == 0
    assert a["protected_shared"]["pdf_sources"] == 1
    assert repo.open_native_source_view(SPACE).epoch == epoch + 1
    assert repo.list_public_native_pdf_revisions(SPACE) == [other]
    assert repo.list_public_native_pdf_revisions("space:other") == [foreign]
    assert repo.get_native_pdf_source(SPACE, revision.source_revision_id) is None
    after = snapshot(pg)
    assert {t for t in before if before[t] != after[t]} == {
        "knowledge_native_pdf_sources",
        "knowledge_native_source_authority",
        "knowledge_deletion_receipts",
        "deletion_decision",
    }
    with db.transaction() as conn:
        assert conn.execute(
            """SELECT pdf_head_revision_id,checkpoint_parent_revision_id
                    FROM dungeonmind.knowledge_deletion_receipts WHERE operation_id=%s""",
            (fence["request"]["operation_id"],),
        ).fetchone() == {"pdf_head_revision_id": head, "checkpoint_parent_revision_id": None}
    with pytest.raises(PersistenceIntegrityError):
        repo.retain_native_pdf_source(upload, data)
    assert snapshot(pg) == after
    link = _publish(db, make("link", head, ids["entity-op"]))
    assert _export(db, link.published_revision_id)
    before = snapshot(pg)
    recovery = Host(pg)
    recovery.scope = {**host.scope, "mode": "recovery"}
    assert recovery.api.confirm(**fence, confirmed=True) == a
    assert recovery.api.receipt(**fence) == a
    assert recovery.api.decision(**fence) == {"status": "committed", "receipt": a}
    assert snapshot(pg) == before


@pytest.fixture
def pending(copy_db):
    pg = SimpleNamespace(database=copy_db)
    repo, host, _, _, revision = _pdf(pg)
    command = _child(repo, [])
    command.graph_payload["entities"] = [{"entity_id": "entity:survivor"}]
    repo.publish_revision(command)
    _convert_head(copy_db, repo)
    return pg, host, revision


@pytest.mark.parametrize("fault", ["interrupt", "inventory"])
def test_failed_confirmation_rolls_back_bytes_epoch_and_ledgers(pending, monkeypatch, fault):
    pg, host, revision = pending
    fence = _fence(host, revision)
    before = snapshot(pg)
    delete = vnext_deletion.delete_pdf

    def interrupt(conn, request):
        delete(conn, request)
        if fault == "interrupt":
            raise RuntimeError("interrupted")
        assert conn.execute("DELETE FROM dungeonmind.knowledge_record_versions").rowcount == 1

    with monkeypatch.context() as patch:
        patch.setattr(vnext_deletion, "delete_pdf", interrupt)
        if fault == "interrupt":
            with pytest.raises(RuntimeError, match="interrupted"):
                host.api.confirm(**fence, confirmed=True)
        else:
            with pytest.raises(PersistenceIntegrityError, match="protected inventory"):
                host.api.confirm(**fence, confirmed=True)
    assert snapshot(pg) == before
    assert host.api.receipt(**fence) is None
    assert host.api.confirm(**fence, confirmed=True)["counts"]["pdf_sources"] == 1


def test_pdf_receipt_requires_forward_recovery_even_if_the_head_did_not_move(pending):
    pg, host, revision = pending
    fence = _fence(host, revision)
    saved = host.api.confirm(**fence, confirmed=True)
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="after record deletion"):
        audit_record_conversion(
            pg.database, space_id=SPACE, expected_head_revision_id=saved["result_revision_id"]
        )
    with pytest.raises(PersistenceIntegrityError, match="cannot reverse a record deletion"):
        restore_snapshot_history(
            pg.database, space_id=SPACE, expected_head_revision_id=saved["result_revision_id"]
        )
    assert snapshot(pg) == before
    assert host.api.confirm(**fence, confirmed=True) == saved


def test_cancelled_pdf_cannot_be_removed(pending):
    pg, host, revision = pending
    fence = _fence(host, revision)
    host.scope["cancellation_authorized"] = True
    cancelled = host.api.cancel(**fence)
    before = snapshot(pg)
    with pytest.raises(DeletionRefused, match="cancelled"):
        host.api.confirm(**fence, confirmed=True)
    assert host.api.decision(**fence) == cancelled
    assert snapshot(pg) == before


def test_record_pdf_requires_its_own_permission_and_retry_needs_no_delete(pending):
    pg, _, revision = pending
    db = pg.database
    with _service(db) as (service, role):
        host = Host(service)
        fence = _fence(host, revision)
        with db.transaction() as conn:
            conn.execute(
                sql.SQL(
                    "GRANT DELETE, UPDATE(space_id) ON "
                    "dungeonmind.knowledge_native_pdf_sources TO {}"
                ).format(role)
            )
        before = snapshot(pg)
        with pytest.raises(PersistenceIntegrityError, match="PDF receipt guards"):
            host.api.confirm(**fence, confirmed=True)
        assert snapshot(pg) == before
        with db.transaction() as conn:
            conn.execute(
                sql.SQL(
                    "GRANT EXECUTE ON FUNCTION dungeonmind.check_record_pdf_receipt() TO {}"
                ).format(role)
            )
        saved = host.api.confirm(**fence, confirmed=True)
        with db.transaction() as conn:
            conn.execute(
                sql.SQL("""
                REVOKE EXECUTE ON FUNCTION dungeonmind.check_record_pdf_receipt() FROM {role};
                REVOKE DELETE ON dungeonmind.knowledge_native_pdf_sources FROM {role}
            """).format(role=role)
            )
        recovery = Host(service)
        recovery.scope = {**host.scope, "mode": "recovery"}
        assert recovery.api.confirm(**fence, confirmed=True) == saved
        assert recovery.api.receipt(**fence) == saved


@pytest.mark.parametrize("change", ["disabled", "bytes", "withdrawn", "new_upload"])
def test_confirmation_rechecks_guards_bytes_visibility_and_inventory(pending, change):
    pg, host, revision = pending
    db = pg.database
    fence = _fence(host, revision)
    repo = PostgresNativeSourceEvidenceRepository(db)
    if change == "withdrawn":
        repo.withdraw_native_source(
            space_id=SPACE,
            source_artifact_id=revision.source_artifact_id,
            source_revision_id=revision.source_revision_id,
        )
    elif change == "new_upload":
        upload, data, _ = _upload(repo)
        repo.retain_native_pdf_source(upload.model_copy(update={"admission_id": "new"}), data)
    else:
        with db.transaction() as conn:
            if change == "disabled":
                conn.execute("""ALTER TABLE dungeonmind.knowledge_deletion_receipts
                    DISABLE TRIGGER check_record_pdf_receipt""")
            else:
                conn.execute("""UPDATE dungeonmind.knowledge_native_pdf_sources
                    SET body_bytes=body_bytes || 'extra'::bytea""")
    before = snapshot(pg)
    if change in ("withdrawn", "new_upload"):
        message = "unavailable" if change == "withdrawn" else "stale_preview"
        with pytest.raises(DeletionRefused, match=message):
            host.api.confirm(**fence, confirmed=True)
    else:
        message = "PDF receipt guards" if change == "disabled" else "PDF source integrity"
        with pytest.raises(PersistenceIntegrityError, match=message):
            host.api.confirm(**fence, confirmed=True)
    assert snapshot(pg) == before
