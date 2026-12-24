"""Optional WorldKeeper consumer test. Put the matching checkout's src on PYTHONPATH."""

from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import pytest

from dungeonmind.domain.errors import PersistenceUnavailableError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_add import RecordAddCommand, read_record_preparation
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_vnext_native_source_evidence_extension import snapshot
from tests.unit.test_vnext_cas_publication import NOW, SPACE

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def flow(admitted, monkeypatch):
    wk = pytest.importorskip("worldkeeper.application.contracts")
    preparation = pytest.importorskip("worldkeeper.application.preparation")
    confirmation = pytest.importorskip("worldkeeper.application.commit")
    reader_module = pytest.importorskip("worldkeeper.integrations.dungeonmind.record_prepare")
    writer_module = pytest.importorskip("worldkeeper.integrations.dungeonmind.record_commit")
    db, receipt, make = admitted
    pg = SimpleNamespace(database=db)
    rid = receipt.publication_receipt.published_revision_id
    command = make("person", rid)
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))

    def policy(conn, request):
        return request.space_id == SPACE

    reader = partial(read_record_preparation, db, source=command.source, authorize=policy)
    meta = wk.AssertionMetadata(
        scope=(wk.ScopeBinding("lab:scope", "one"),),
        visibility=wk.Visibility(),
        epistemic_basis="asserted",
        claim_mode="lab:fact",
        standing="established",
        evidence_ref_ids=(receipt.bindings[0].evidence_ref_id,),
        temporal_scope=wk.TemporalScope(),
    )

    def prepare(key, parent, target=None, title="Scout"):
        authority = reader_module.DungeonMindRecordPreparationAuthority(
            reader, parent, command.source_intent
        )
        service = preparation.WorldChangePreparer(
            authority=authority,
            domain_contract=command.domain_contract,
            semantic_profile=command.semantic_profile,
            clock=lambda: NOW,
            prepared_id_factory=lambda: key,
        )
        if target is None:
            item = wk.CreateObject(
                "person", (wk.CreateFact("title", "lab:title", wk.LiteralFactValue(title), meta),)
            )
        else:
            item = wk.CreateRelationship(
                "edge",
                wk.DurableObjectRef(target),
                "lab:reports_to",
                wk.DurableObjectRef("ent:alice"),
                meta,
            )
        return service.prepare_change(wk.WorldChangeIntent(SPACE, "test:wk", (item,)))

    auth = writer_module.DungeonMindRecordCommitAuthority(db, command.source, policy)
    return pg, receipt, prepare, auth, confirmation


@pytest.mark.parametrize("lost", [False, True])
def test_add_dependent_link_and_historical_reconciliation(flow, monkeypatch, lost):
    pg, receipt, prepare, auth, wk = flow
    commit = wk.WorldChangeCommitter(auth).commit_prepared_change
    rid = receipt.publication_receipt.published_revision_id
    before = snapshot(pg)
    first = prepare("prepared:person", rid)
    conflict = prepare("prepared:person", rid, title="Guide")
    stale = prepare("prepared:stale", rid)
    assert first.record_parent.header_sha256 == receipt.publication_receipt.header_sha256
    assert first.parent_graph_payload_sha256 is None
    assert snapshot(pg) == before
    if lost:
        send = RecordAddCommand.dispatch

        def lose(*args, **kwargs):
            send(*args, **kwargs)
            raise PersistenceUnavailableError("lost reply after commit")

        monkeypatch.setattr(RecordAddCommand, "dispatch", lose)
    person = commit(first, "owner")
    assert person.record_child and person.child_graph_payload_sha256 is None
    created = person.object_results[0].durable_object_id
    with pytest.raises(wk.PreparedChangeStale):
        commit(stale, "owner")
    with pytest.raises(wk.PreparedChangeConflict):
        commit(conflict, "owner")
    link = prepare("prepared:link", person.child_revision_id, created)
    assert link.record_parent.header_sha256 == person.record_child.header_sha256
    linked = commit(link, "owner")
    assert linked.assertion_results[0].semantic_role == "relationship"
    with pg.database.transaction() as conn:
        rows = conn.execute(
            """SELECT record_id, body FROM dungeonmind.knowledge_record_versions
            WHERE space_id=%s AND kind='assertions' AND record_id=ANY(%s) AND end_at IS NULL""",
            (
                SPACE,
                [
                    person.assertion_results[0].durable_assertion_id,
                    linked.assertion_results[0].durable_assertion_id,
                ],
            ),
        ).fetchall()
        assert len(rows) == 2
        assert all(r["body"]["subject_entity_id"] == created for r in rows)
        assert all(
            r["body"]["metadata"]["evidence_ref_ids"] == [receipt.bindings[0].evidence_ref_id]
            for r in rows
        )
        values = {r["body"]["predicate"]: r["body"]["value"] for r in rows}
        assert values["lab:title"]["value"] == "Scout"
        assert values["lab:reports_to"]["entity_id"] == "ent:alice"
    after = snapshot(pg)
    assert commit(first, "owner") == person
    assert commit(link, "owner") == linked
    denied = replace(auth, authorize=lambda *_: False)
    with pytest.raises(wk.CommitAuthorityIntegrityFailure):
        wk.WorldChangeCommitter(denied).commit_prepared_change(first, "owner")
    assert snapshot(pg) == after


def test_withdrawal_after_preparation_cannot_publish(flow):
    pg, receipt, prepare, auth, wk = flow
    prepared = prepare("prepared:person", receipt.publication_receipt.published_revision_id)
    PostgresNativeSourceEvidenceRepository(pg.database).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    before = snapshot(pg)
    with pytest.raises(wk.CommitAuthorityIntegrityFailure):
        wk.WorldChangeCommitter(auth).commit_prepared_change(prepared, "owner")
    assert snapshot(pg) == before
