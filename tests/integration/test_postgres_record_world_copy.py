"""Exercise guest copy proof and replay using the real PostgreSQL record writer."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest

from dungeonmind.application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from dungeonmind.application.vnext.native_source_access import (
    open_admitted_native_text,
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.world_copy import copy_native_world
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres import record_world_copy as adapter
from tests.integration.conftest import record_schema
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated, seed
from tests.integration.test_postgres_record_source import _operation
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_native_source_admission import NOW

__all__ = ["admitted", "isolated", "seed"]
pytestmark = pytest.mark.integration


@pytest.fixture
def record_seed(seed):
    with record_schema(seed[0]):
        yield seed


@pytest.fixture
def record_admitted(admitted):
    with record_schema(admitted[0]):
        yield admitted


@pytest.mark.parametrize("admitted", ["native_only"], indirect=True)
def test_record_copy_preserves_entities_and_remaps_evidence(record_admitted):
    db, receipt, make = record_admitted
    repo = PostgresNativeSourceEvidenceRepository(db)
    parent = receipt.publication_receipt.published_revision_id
    command = make("copy-template-person", parent)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    pin = command.read(db, intent).published_revision_id
    source = json.loads(repo._read_record_graph(intent.space_id, pin)._payload_json)
    params = dict(
        operation_id="guest:copy-full",
        source_space_id=intent.space_id,
        source_revision_id=pin,
        created_at=NOW,
        domain_contract=command.domain_contract,
        semantic_profile=command.semantic_profile,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: adapter.copy_record_native_world(db, **params), range(2))
    assert first == second
    assert first.space_id != params["source_space_id"]
    result = json.loads(repo._read_record_graph(first.space_id, first.revision_id)._payload_json)
    assert result["entities"] == source["entities"]
    original_refs = {item["evidence_ref_id"] for item in source["evidence"]}
    copied_refs = {item["evidence_ref_id"] for item in result["evidence"]}
    assert len(copied_refs) == len(original_refs) and copied_refs.isdisjoint(original_refs)
    for old, new in zip(source["assertions"], result["assertions"], strict=True):
        assert old["assertion_id"] == new["assertion_id"]
        assert set(new["metadata"]["evidence_ref_ids"]) <= copied_refs
    context = open_native_text_source_access_context(
        repository=repo, space_id=first.space_id, revision_id=first.revision_id,
        domain_contract=command.domain_contract,
    )
    assert all(open_admitted_native_text(context, ref).status == "available" for ref in copied_refs)
    assert adapter.read_native_copy_completion(
        db, space_id=first.space_id, expected_revision_id=first.revision_id,
    )
    assert not adapter.read_native_copy_completion(
        db, space_id=first.space_id, expected_revision_id=pin,
    )
    assert repo.get_head(params["source_space_id"]).head_revision_id == pin
    with db.transaction() as conn:
        assert conn.execute(
            """SELECT bool_and(record_backed AND graph_payload IS NULL) AS all_records
               FROM dungeonmind.knowledge_revisions WHERE space_id=%s""", (first.space_id,),
        ).fetchone()["all_records"]
        assert not conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_native_read_artifacts WHERE space_id=%s""",
            (first.space_id,),
        ).fetchone()

    host = Host(SimpleNamespace(database=db), first.space_id)
    request = host.request("entity", result["entities"][0]["entity_id"])
    args = host.fence(host.api.preview(request=request))
    assert host.api.confirm(**args, confirmed=True) == host.api.receipt(**args)
    assert adapter.read_native_copy_completion(
        db, space_id=first.space_id, expected_revision_id=first.revision_id,
    )
    whole = host.fence(host.api.preview(request=host.request()))
    assert host.api.confirm(**whole, confirmed=True) == host.api.receipt(**whole)
    assert repo.get_head(first.space_id) is None
    assert repo.get_head(params["source_space_id"]).head_revision_id == pin


def test_record_copy_recovers_a_partial_source_and_rejects_another_pin(record_seed, monkeypatch):
    db, parent, pins = record_seed
    source = _operation(parent, pins)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    pin = source.read(db, intent).publication_receipt.published_revision_id
    params = dict(
        operation_id="guest:copy-interrupted",
        source_space_id=parent.space_id,
        source_revision_id=pin,
        created_at=NOW,
        **pins,
    )

    def fail_after_source(*_args):
        raise RuntimeError("lost source reply")

    with monkeypatch.context() as scoped:
        scoped.setattr(adapter.RecordSourceCommand, "read", fail_after_source)
        with pytest.raises(RuntimeError, match="lost source reply"):
            adapter.copy_record_native_world(db, **params)

    repo = PostgresNativeSourceEvidenceRepository(db)
    reserved = repo.get_space_provisioning_receipt("native-world-copy:" + params["operation_id"])
    assert not adapter.read_native_copy_completion(
        db, space_id=reserved.space_id,
        expected_revision_id=reserved.publication_receipt.published_revision_id,
    )
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        adapter.copy_record_native_world(db, **{**params, "source_revision_id": parent.revision_id})

    result = adapter.copy_record_native_world(db, **params)
    assert result.space_id == reserved.space_id
    assert result == adapter.copy_record_native_world(db, **params)


def test_empty_copy_has_a_completion_and_can_recover_after_lost_reply(record_seed, monkeypatch):
    db, parent, pins = record_seed
    params = dict(
        operation_id="guest:copy-empty",
        source_space_id=parent.space_id,
        source_revision_id=parent.revision_id,
        created_at=NOW,
        **pins,
    )
    repo = PostgresNativeSourceEvidenceRepository(db)

    def lose_response(*_args, **_kwargs):
        raise RuntimeError("lost final reply")

    with monkeypatch.context() as scoped:
        scoped.setattr(adapter, "read_native_copy_completion", lose_response)
        with pytest.raises(RuntimeError, match="lost final reply"):
            adapter.copy_record_native_world(db, **params)
    result = adapter.copy_record_native_world(db, **params)
    assert repo.get_head(result.space_id).head_revision_id == result.revision_id
    assert adapter.read_native_copy_completion(
        db, space_id=result.space_id, expected_revision_id=result.revision_id,
    )
    with pytest.raises(PersistenceIntegrityError, match="binding"):
        adapter.copy_record_native_world(
            db, **{**params, "created_at": NOW + timedelta(seconds=1)}
        )


def test_reopening_legacy_copy_uses_its_saved_receipt_without_publishing(seed, monkeypatch):
    db, parent, pins = seed
    repo = PostgresNativeSourceEvidenceRepository(db)
    params = dict(
        operation_id="guest:legacy-destination",
        source_space_id=parent.space_id,
        source_revision_id=parent.revision_id,
        created_at=NOW,
        **pins,
    )
    result = copy_native_world(repository=repo, **params)
    events = repo.head_events(result.space_id)
    assert adapter.read_native_copy_completion(
        db, space_id=result.space_id, expected_revision_id=result.revision_id,
    )

    def unexpected_write(*_args, **_kwargs):
        pytest.fail("reopening a saved guest must not publish")

    monkeypatch.setattr(adapter, "_publish_copy_stage", unexpected_write)
    assert adapter.copy_record_native_world(db, **params) == result
    assert repo.head_events(result.space_id) == events
