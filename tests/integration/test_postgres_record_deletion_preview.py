"""Exercise host-authorized deletion previews on converted Worlds."""

from types import SimpleNamespace
from typing import Any

import pytest

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.contracts.vnext.deletion import DeletionRequest
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.infrastructure.postgres import vnext_deletion
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_conversion import _saved, copy_db
from tests.integration.test_postgres_vnext_deletion import Host, _graph
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "copy_db", "isolated"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "kind, target, versions",
    [("entity", "ent:alice", 6), ("assertion", "edge:0", 1)],
)
def test_inventory_matches_snapshot_plus_removed_intervals(copy_db, kind, target, versions):
    pg = SimpleNamespace(database=copy_db)
    repo, root = _graph(pg)
    host = Host(pg)
    original = repo.get_revision(SPACE, root)
    assert original is not None
    request = host.request(kind, target)
    old = host.api.preview(request=request)
    convert_fixture(copy_db, original.revision)
    before = _saved(copy_db)
    preview = host.api.preview(request=request)
    assert preview["request"] == old["request"]
    assert preview["protected_shared"] == old["protected_shared"]
    expected = dict(old["counts"])
    expected["affected_rows"] += versions
    assert preview["counts"] == expected
    assert preview["state_sha256"] != old["state_sha256"]
    assert preview["preview_sha256"] == canonical_sha256(
        {k: v for k, v in preview.items() if k != "preview_sha256"}
    )
    assert host.api.preview(request=request) == preview
    with copy_db.transaction() as conn:
        locked = vnext_deletion._plan(
            conn, DeletionRequest.model_validate(request), lock=True, host_blockers={}
        )
        assert locked.preview == preview
    assert _saved(copy_db) == before


def test_record_preview_binds_intervals_and_rejects_stale_fence(admitted):
    db, _, _ = admitted
    _, _, ids = _person(admitted)
    host = Host(SimpleNamespace(database=db))
    request = host.request("entity", ids["entity-op"])
    preview = host.api.preview(request=request)
    assert preview["counts"]["entities"] == 1
    assert preview["counts"]["assertions"] == 2
    assert preview["counts"]["revisions"] == 1
    assert preview["protected_shared"]["native_sources"] == 1
    fence: dict[str, Any] = host.fence(preview)
    with db.transaction() as conn:
        # Rewrite an identical surviving row. The head and graph bytes stay unchanged.
        conn.execute("""
            CREATE TEMP TABLE moved ON COMMIT DROP AS
                SELECT * FROM dungeonmind.knowledge_record_versions WHERE record_id='ent:alice';
            DELETE FROM dungeonmind.knowledge_record_versions WHERE record_id='ent:alice'
        """)
        assert (
            conn.execute(
                "INSERT INTO dungeonmind.knowledge_record_versions SELECT * FROM moved"
            ).rowcount
            == 1
        )
    assert host.api.preview(request=request)["state_sha256"] != preview["state_sha256"]
    before = _saved(db)
    with pytest.raises(DeletionRefused, match="stale_preview"):
        host.api.confirm(**fence, confirmed=True)
    assert _saved(db) == before


def test_scope_checked_before_read_and_protected_sources_remain_blocked(admitted, monkeypatch):
    db, _, _ = admitted
    host = Host(SimpleNamespace(database=db))
    request = host.request("entity", "ent:alice")
    with pytest.raises(DeletionRefused, match="shared_source_proof"):
        host.api.preview(request=request)
    host.scope["actor_subject"] = "another"
    monkeypatch.setattr(db, "transaction", lambda: pytest.fail("opened a database transaction"))
    with pytest.raises(DeletionRefused, match="unavailable"):
        host.api.preview(request=request)
