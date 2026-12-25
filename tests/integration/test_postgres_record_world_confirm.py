"""A confirmed World purge retires both namespaces and preserves all decisions."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg import errors, sql

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_deletion,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_receipt_storage import _waiting
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_deletion_confirm import _fence
from tests.integration.test_postgres_record_deletion_role import _service
from tests.integration.test_postgres_vnext_deletion import Host
from tests.integration.test_postgres_vnext_native_source_evidence_extension import snapshot
from tests.integration.test_postgres_vnext_pdf_deletion import _space, _upload
from tests.integration.test_postgres_vnext_space_provisioning import _create
from tests.integration.test_world_identity_claim import _insert, _state
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "copy_db", "isolated"]
pytestmark = pytest.mark.integration


def _world(host) -> dict[str, Any]:
    return host.fence(host.api.preview(request=host.request()))


def _recover(pg, host, fence, saved):
    recovery = Host(pg)
    recovery.scope = {**host.scope, "mode": "recovery", "exclusive": False}
    assert recovery.api.receipt(**fence) == saved
    assert recovery.api.decision(**fence) == dict(status="committed", receipt=saved)
    assert recovery.api.confirm(**fence, confirmed=True) == saved


def test_confirm_preserves_foreign_world_prior_decisions_and_equal_pdf_bytes(admitted):
    db, _, _ = admitted
    pg = SimpleNamespace(database=db)
    _, _, ids = _person(admitted)
    repo = PostgresNativeSourceEvidenceRepository(db)
    host = Host(pg)
    prior = _fence(host, "entity", ids["entity-op"])
    saved = host.api.confirm(**prior, confirmed=True)
    upload, data, _ = _upload(repo)
    _space(repo, "foreign")
    other = repo.retain_native_pdf_source(upload.model_copy(update={"space_id": "foreign"}), data)
    epoch = repo.open_native_source_view(SPACE).epoch
    owner = Host(pg)
    fence = _world(owner)
    with ThreadPoolExecutor(2) as pool:
        one, two = list(pool.map(lambda _: owner.api.confirm(**fence, confirmed=True), range(2)))
    assert one == two and one["result_revision_id"] is None
    assert one["counts"]["pdf_bytes"] == len(data)
    assert repo.open_native_source_view("foreign").epoch == epoch + 1
    assert repo.list_public_native_pdf_revisions("foreign") == [other]
    with db.transaction() as conn:
        assert not any(
            vnext_deletion._inventory(conn, SPACE, None, vnext_deletion._RECORD_SPACE)[0].values()
        )
        assert _state(conn, SPACE) == {"live": False, "retired": True, "claim": True}
        assert _state(conn, "foreign") == {"live": True, "retired": False, "claim": False}
    before = snapshot(pg)
    _recover(pg, owner, fence, one)
    _recover(pg, host, prior, saved)
    assert snapshot(pg) == before


def test_isolated_release_role_cannot_change_format_or_erase_without_grant(admitted):
    db, _, _ = admitted
    _person(admitted)
    pg = SimpleNamespace(database=db)
    with _service(db) as (service, role):
        with db.transaction() as conn:
            conn.execute(
                sql.SQL("GRANT DELETE ON {} TO {}").format(
                    sql.SQL(",").join(
                        sql.Identifier("dungeonmind", table) for table in vnext_deletion._SPACE
                    ),
                    role,
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON dungeonmind.world_identity_claim TO {}").format(role)
            )
            # FOR UPDATE on the allocation proof needs one column privilege.
            conn.execute(
                sql.SQL(
                    "GRANT UPDATE(space_id) ON "
                    "dungeonmind.knowledge_space_provisioning_receipts TO {}"
                ).format(role)
            )
        host = Host(service)
        fence = _world(host)
        before = snapshot(pg)
        with pytest.raises(PersistenceIntegrityError, match="World release unavailable"):
            host.api.confirm(**fence, confirmed=True)
        assert snapshot(pg) == before
        with db.transaction() as conn:
            conn.execute(
                sql.SQL(
                    "GRANT EXECUTE ON FUNCTION dungeonmind.release_record_world(text) TO {}"
                ).format(role)
            )
        saved = host.api.confirm(**fence, confirmed=True)
        with db.transaction() as conn:
            conn.execute(
                sql.SQL(
                    "REVOKE EXECUTE ON FUNCTION dungeonmind.release_record_world(text) FROM {}"
                ).format(role)
            )
        _recover(service, host, fence, saved)


def test_interruption_before_receipt_restores_entire_world_and_allocation(copy_db, monkeypatch):
    db = copy_db
    pg = SimpleNamespace(database=db)
    allocation = "fixture:allocated"
    receipt = _create(db._database_url, allocation)
    repo = PostgresNativeSourceEvidenceRepository(db)
    space = receipt.space_id
    head = repo.get_head(space)
    assert head is not None
    root = repo.get_revision(space, head.head_revision_id)
    assert root is not None
    convert_fixture(db, root.revision)
    owner = Host(pg, space)
    fence = _world(owner)
    before = snapshot(pg)
    purge = vnext_deletion._purge

    def interrupt(conn, plan, *, world):
        purge(conn, plan, world=world)
        assert not _state(conn, space)["live"]
        raise RuntimeError("after release")

    with monkeypatch.context() as patch:
        patch.setattr(vnext_deletion, "_purge", interrupt)
        with pytest.raises(RuntimeError, match="after release"):
            owner.api.confirm(**fence, confirmed=True)
    assert snapshot(pg) == before
    assert owner.api.receipt(**fence) is None
    saved = owner.api.confirm(**fence, confirmed=True)
    with pytest.raises(PersistenceIntegrityError, match="deleted allocation"):
        _create(db._database_url, allocation)
    _recover(pg, owner, fence, saved)


def test_waiting_creator_cannot_reclaim_deleted_world(admitted, monkeypatch):
    db, _, _ = admitted
    _person(admitted)
    owner = Host(SimpleNamespace(database=db))
    fence = _world(owner)
    purge = vnext_deletion._purge
    ready, release = Event(), Event()
    writers = []

    def pause(conn, plan, *, world):
        purge(conn, plan, world=world)
        writers.append(conn)
        ready.set()
        assert release.wait(10)

    monkeypatch.setattr(vnext_deletion, "_purge", pause)
    with db.connect() as creator, db.connect() as observer, ThreadPoolExecutor(2) as pool:
        creator.execute("SET LOCAL statement_timeout='8s'")
        confirm = pool.submit(owner.api.confirm, **fence, confirmed=True)
        try:
            assert ready.wait(6)
            create = pool.submit(_insert, creator, SPACE, False)
            _waiting(observer, writers[0], creator, create)
        finally:
            release.set()
        assert confirm.result()["result_revision_id"] is None
        with pytest.raises((errors.RaiseException, errors.UniqueViolation)):
            create.result()
        creator.rollback()
        assert _state(observer, SPACE) == {"live": False, "retired": True, "claim": True}


def test_pdf_upload_invalidates_world_preview(admitted):
    db, _, _ = admitted
    pg = SimpleNamespace(database=db)
    host = Host(pg)
    fence = _world(host)
    _upload(PostgresNativeSourceEvidenceRepository(db))
    before = snapshot(pg)
    with pytest.raises(DeletionRefused, match="stale_preview"):
        host.api.confirm(**fence, confirmed=True)
    assert snapshot(pg) == before
