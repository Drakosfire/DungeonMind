"""World preview fences every physical graph row and source in one owner scope."""

from types import SimpleNamespace

import pytest

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.contracts.vnext.deletion import DeletionRequest
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_deletion,
)
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_deletion_confirm import _fence
from tests.integration.test_postgres_record_pdf_inventory import _convert_head
from tests.integration.test_postgres_vnext_deletion import Host
from tests.integration.test_postgres_vnext_native_source_evidence_extension import snapshot
from tests.integration.test_postgres_vnext_pdf_deletion import _child, _pdf, _space, _upload
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "copy_db", "isolated"]
pytestmark = pytest.mark.integration


def test_conversion_counts_closed_intervals_registration_and_retired_history(copy_db):
    pg = SimpleNamespace(database=copy_db)
    repo, host, _, data, _ = _pdf(pg)
    _space(repo, "space:other")
    first = _child(repo, [])
    first.graph_payload["entities"] = [{"entity_id": "entity:past"}]
    repo.publish_revision(first)
    second = _child(repo, [])
    second.graph_payload["entities"] = [
        {"entity_id": "entity:removed"},
        {"entity_id": "entity:kept"},
    ]
    repo.publish_revision(second)
    host.api.confirm(**_fence(host, "entity", "entity:removed"), confirmed=True)
    owner = Host(pg)
    request = owner.request()
    original = owner.api.preview(request=request)
    _convert_head(copy_db, repo)
    before = snapshot(pg)
    preview = owner.api.preview(request=request)
    assert preview["protected_shared"] == original["protected_shared"]
    assert preview["counts"]["revisions"] == 4
    assert preview["counts"]["pdf_bytes"] == len(data)
    assert preview["counts"]["entities"] == 1
    with copy_db.transaction() as conn:
        plan = vnext_deletion._plan(
            conn, DeletionRequest.model_validate(request), lock=True, host_blockers={}
        )
        assert isinstance(plan, vnext_deletion._Plan)
        assert plan.preview == preview
        assert plan.rows["knowledge_graph_storage"] == 1
        assert plan.rows["knowledge_record_versions"] == 2
        assert set(plan.affected) == {
            r["revision_id"]
            for r in conn.execute(
                "SELECT revision_id FROM dungeonmind.knowledge_revisions WHERE space_id=%s",
                (SPACE,),
            )
        }
    expected = dict(original["counts"])
    expected["affected_rows"] += 3
    assert preview["counts"] == expected
    assert preview["state_sha256"] != original["state_sha256"]
    assert snapshot(pg) == before


def test_preview_counts_native_sources_and_keeps_permanent_decisions_outside_purge(admitted):
    db, _, _ = admitted
    pg = SimpleNamespace(database=db)
    _, _, ids = _person(admitted)
    repo = PostgresNativeSourceEvidenceRepository(db)
    _, data, _ = _upload(repo)
    host = Host(pg)
    host.api.confirm(**_fence(host, "assertion", ids["Scout"]), confirmed=True)
    before = snapshot(pg)
    assert before["knowledge_deletion_receipts"] and before["deletion_decision"]
    owner = Host(pg)
    preview = owner.api.preview(request=owner.request())
    counts = preview["counts"]
    assert counts["native_sources"] == 1 and counts["pdf_sources"] == 1
    assert counts["pdf_bytes"] == len(data)
    assert counts["publications"] == len(before["knowledge_publication_receipts"])
    assert counts["revisions"] == len(before["knowledge_revisions"])
    assert not any(preview["protected_shared"].values())
    assert counts["affected_rows"] == sum(len(before[t]) for t in vnext_deletion._RECORD_SPACE)
    assert snapshot(pg) == before


def test_world_preview_rejects_damaged_interval_history(admitted):
    db, _, _ = admitted
    _person(admitted)
    host = Host(SimpleNamespace(database=db))
    with db.transaction() as conn:
        assert conn.execute(
            "DELETE FROM dungeonmind.knowledge_record_versions WHERE kind='assertions'"
        ).rowcount
    before = snapshot(SimpleNamespace(database=db))
    with pytest.raises(PersistenceIntegrityError):
        host.api.preview(request=host.request())
    assert snapshot(SimpleNamespace(database=db)) == before


def test_undeclared_cascade_from_registration_is_refused(admitted):
    db, _, _ = admitted
    host = Host(SimpleNamespace(database=db))
    with db.transaction() as conn:
        conn.execute("""CREATE TABLE dungeonmind.unexpected_dependency(
            space_id text REFERENCES dungeonmind.knowledge_graph_storage(space_id)
            ON DELETE CASCADE)""")
    with pytest.raises(DeletionRefused, match="unsupported_dependency"):
        host.api.preview(request=host.request())
