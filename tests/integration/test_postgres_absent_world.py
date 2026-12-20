"""Retire a reservation without ever creating or purging a graph."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_vnext_deletion import Host
from tests.integration.test_world_identity_claim import _state
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

pytestmark = pytest.mark.integration


def _reservation(pg):
    host = Host(pg)
    host.scope["absent_provisioning_id"] = "fixture:reserved"
    intent = {
        k: v for k, v in host.scope.items() if k not in {"actor_subject", "exclusive", "mode"}
    }
    intent.update(operation_id=str(uuid4()), target_kind="world", target_id=SPACE)
    return host, intent


def test_absent_retirement_replays_after_restart_and_blocks_delayed_publication(pg):
    host, intent = _reservation(pg)
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    other = genesis_command().model_copy(update={"space_id": "fixture:sibling"})
    repo.publish_revision(other)
    sibling = repo.get_head(other.space_id)
    preview = host.api.preview(request=intent)
    assert preview["request"] == intent
    assert not any(preview["counts"].values())
    assert preview["counts"] == preview["protected_shared"]
    with pg.database.transaction() as conn:
        assert _state(conn, SPACE) == dict(live=False, retired=False, claim=None)
    args = host.fence(preview)
    with pytest.raises(DeletionRefused):
        host.api.confirm(**args, confirmed=False)
    assert host.api.receipt(**args) is None
    receipt = host.api.confirm(**args, confirmed=True)
    assert receipt["result_revision_id"] is None
    assert receipt["counts"] == preview["counts"]
    reopened = Host(pg)
    reopened.scope.update(host.scope, mode="recovery", exclusive=False)
    assert reopened.api.receipt(**args) == receipt
    assert reopened.api.confirm(**args, confirmed=True) == receipt
    with pytest.raises(DeletionRefused):
        host.api.preview(request=dict(intent, operation_id=str(uuid4())))
    with pytest.raises(PersistenceIntegrityError, match="deleted space"):
        repo.publish_revision(genesis_command())
    assert repo.get_head(other.space_id) == sibling
    with pg.database.transaction() as conn:
        assert _state(conn, SPACE) == dict(live=False, retired=True, claim=True)
        conn.execute("DELETE FROM dungeonmind.world_identity_claim WHERE retired AND legacy")
    with pytest.raises(PersistenceIntegrityError, match="retirement claim"):
        reopened.api.receipt(**args)


@pytest.mark.parametrize("initialized", [False, True])
def test_first_publication_invalidates_absence_even_before_catalog_activation(pg, initialized):
    host, intent = _reservation(pg)
    args = host.fence(host.api.preview(request=intent))
    if initialized:
        PostgresKnowledgeRevisionRepository(pg.database).publish_revision(genesis_command())
    else:
        with pg.database.transaction() as conn:
            conn.execute("INSERT INTO dungeonmind.knowledge_spaces VALUES (%s, now())", (SPACE,))
    with pytest.raises(DeletionRefused):
        host.api.preview(request=intent)
    with pytest.raises(DeletionRefused):
        host.api.confirm(**args, confirmed=True)
    assert host.api.receipt(**args) is None
    with pg.database.transaction() as conn:
        assert _state(conn, SPACE) == dict(live=True, retired=False, claim=False)


def test_only_an_exact_owner_reservation_can_authorize_absence(pg):
    host, intent = _reservation(pg)
    for invalid in (
        dict(intent, target_kind="entity"),
        dict(intent, expected_revision_id="head"),
        dict(intent, absent_provisioning_id=None),
        dict(intent, absent_provisioning_id="  stale"),
    ):
        with pytest.raises(ValidationError):
            host.api.preview(request=invalid)
    with pytest.raises(DeletionRefused):
        Host(pg).api.preview(request=intent)
    args = host.fence(host.api.preview(request=intent))
    for changed in ({"actor_subject": "other"}, {"absent_provisioning_id": "other"}):
        altered = Host(pg)
        altered.scope.update(host.scope, **changed)
        with pytest.raises(DeletionRefused):
            altered.api.confirm(**args, confirmed=True)
        with pytest.raises(DeletionRefused):
            altered.api.receipt(**args)
    with pg.database.transaction() as conn:
        assert _state(conn, SPACE) == dict(live=False, retired=False, claim=None)


@pytest.mark.parametrize("name", ["worlds", "knowledge_spaces", "knowledge_deletion_receipts"])
def test_missing_storage_guard_stops_retirement(pg, name):
    host, intent = _reservation(pg)
    args = host.fence(host.api.preview(request=intent))
    table = "dungeonmind." + name
    with pg.database.transaction() as conn:
        conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER space_identity")
    try:
        with pytest.raises(PersistenceIntegrityError, match="retirement guard"):
            host.api.confirm(**args, confirmed=True)
        assert host.api.receipt(**args) is None
    finally:
        with pg.database.transaction() as conn:
            conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER space_identity")


@pytest.mark.parametrize("legacy", [False, True])
def test_creation_after_last_inventory_check_wins_without_losing_graph(pg, monkeypatch, legacy):
    from dungeonmind.infrastructure.postgres import vnext_deletion

    host, intent = _reservation(pg)
    args = host.fence(host.api.preview(request=intent))
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    original = vnext_deletion._absent_world

    def race(conn, request):
        plan = original(conn, request)
        if legacy:
            with pg.database.transaction() as writer:
                writer.execute("INSERT INTO dungeonmind.worlds VALUES (%s, now())", (SPACE,))
        else:
            repo.publish_revision(genesis_command())
        return plan

    monkeypatch.setattr(vnext_deletion, "_absent_world", race)
    with pytest.raises(PersistenceIntegrityError, match="world_identity_claim_pkey"):
        host.api.confirm(**args, confirmed=True)
    assert host.api.receipt(**args) is None
    with pg.database.transaction() as conn:
        assert not conn.execute("SELECT 1 FROM dungeonmind.knowledge_deletion_receipts").fetchone()
        if legacy:
            assert conn.execute(
                "SELECT 1 FROM dungeonmind.worlds WHERE world_id=%s", (SPACE,)
            ).fetchone()
        else:
            assert repo.get_head(SPACE) is not None
            assert _state(conn, SPACE) == dict(live=True, retired=False, claim=False)


def test_external_world_excludes_reservation(pg):
    host, intent = _reservation(pg)
    with pg.database.transaction() as conn:
        conn.execute("INSERT INTO dungeonmind.worlds VALUES (%s, now())", (SPACE,))
    with pytest.raises(DeletionRefused, match="external_authority"):
        host.api.preview(request=intent)
