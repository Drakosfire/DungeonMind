"""Parity for a new object, its facts and a subsequent relationship."""

import json
from dataclasses import replace

import pytest

from dungeonmind.application.vnext import materialization, record_add
from dungeonmind.application.vnext.builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from dungeonmind.application.vnext.errors import (
    GovernedMaterializationIntegrityError,
    ProspectivePublicationIntegrityError,
)
from dungeonmind.application.vnext.native_source_access import NativeParsedRevisionCache
from dungeonmind.application.vnext.record_add import AddDependencies, plan_record_add
from dungeonmind.contracts.vnext.contribution import RetractAssertion
from dungeonmind.contracts.vnext.domain import AssertionV2, LiteralValue
from dungeonmind.contracts.vnext.prospective import (
    DurableEntityRef,
    ProspectiveKnowledgeContributionV2,
)
from dungeonmind.domain.canonical import canonical_json, sha256_text
from dungeonmind.infrastructure.memory.vnext_knowledge import InMemoryKnowledgeRevisionRepository
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _evidence, _lab_descriptors, _rejected
from tests.unit.test_vnext_prospective_publication import (
    _accepted,
    _assertion,
    _contribution,
    _entity,
    _publication,
    _publish,
)


def _seed(modern=False):
    repo = InMemoryKnowledgeRevisionRepository()
    command = genesis_command()
    if modern:
        command.graph_schema = NATIVE_AUDIENCE_GRAPH_SCHEMA
        for fact in command.graph_payload["assertions"]:
            fact["schema_version"] = "dm_assertion_v2"
            fact["metadata"].pop("standing")
            fact["metadata"]["lifecycle"] = "active"
            fact["metadata"]["explicit_release_allowed"] = False
    return repo, repo.publish_revision(command)


def _batch(items, modern):
    batch = _contribution(items)
    if not modern:
        return batch
    fields = batch.model_dump(mode="json")
    fields["schema_version"] = "dm_prospective_knowledge_contribution_v2"
    for item in fields["items"]:
        if "metadata" in item:
            metadata = item["metadata"]
            metadata.pop("standing")
            metadata["lifecycle"] = "active"
            metadata["visibility"] = {"kind": "labels_any", "labels": ["lab:hidden"]}
    return ProspectiveKnowledgeContributionV2.model_validate(fields)


def _args(parent, batch, name="add"):
    domain, profile = _lab_descriptors()
    return dict(
        parent=parent,
        prospective_contribution=batch,
        dispositions=_accepted(*(item.item_id for item in batch.items)),
        publication=_publication(parent.revision_id),
        publication_id=name,
        domain_contract=domain,
        semantic_profile=profile,
    )


def _matches(query):
    return AddDependencies(query, query.entity_ids & {"ent:alice"}, frozenset(), (_evidence(),))


@pytest.mark.parametrize("modern", [False, True])
def test_add_and_dependent_relationship_match_snapshot_publisher(modern, monkeypatch):
    repo, snapshot = _seed(modern)
    parent = snapshot.revision
    person = None
    requests = []
    for name in ("add", "relationship"):
        if person is None:
            items = [_entity()] + [
                _assertion(
                    item_id=title,
                    client_op_id=title,
                    predicate="lab:title",
                    value=LiteralValue(value=title),
                )
                for title in ("Scout", "Guide")
            ]
        else:
            items = [_assertion(subject=DurableEntityRef(entity_id=person))]
        batch = _batch(items, modern)
        args = _args(parent, batch, name)

        def read(query, person=person):
            requests.append(query)
            if person is None:
                assert len(query.entity_ids) == 1 and len(query.assertion_ids) == 2
                return _matches(query)
            assert query.entity_ids == {person, "ent:alice"} and len(query.assertion_ids) == 1
            return replace(_matches(query), entity_ids=query.entity_ids)

        with monkeypatch.context() as patch:
            for attr in (
                "encode_native_graph_payload",
                "decode_native_graph_payload",
                "_rebuild_child",
            ):
                patch.setattr(materialization, attr, lambda **kw: pytest.fail("snapshot operation"))
            plan = plan_record_add(**args, read=read)
        assert requests[-1].evidence_ids == {"ev:lab"}
        assert requests[-1].revision_id == parent.revision_id
        assert plan.revision.parent_revision_id == parent.revision_id
        plan.revision.verify_change(
            expected_id=plan.revision.revision_id,
            opened={(kind, key): (None, sha256_text(body)) for kind, key, body in plan.rows},
            closed={},
        )
        original = snapshot.graph_payload
        parsed = NativeParsedRevisionCache().parse(snapshot)
        receipt = _publish(repo, parsed, batch, args["dispositions"], name).prospective_result
        assert list(plan.bindings) == receipt.results
        if person is None:
            assert plan.revision.command_sha256 == receipt.prospective_request_sha256
            person = next(b.durable_id for b in plan.bindings if b.result_kind == "entity")
        for kind, _, body in plan.rows:
            original[kind].append(json.loads(body))
        original["entities"].sort(key=lambda e: e["entity_id"])
        original["assertions"].sort(key=lambda a: a["assertion_id"])
        snapshot = repo.get_revision(SPACE, receipt.published_revision_id)
        assert canonical_json(original) == canonical_json(snapshot.graph_payload)
        parent = plan.revision
    assert len(requests) == 2


@pytest.mark.parametrize("failure", ["occupied_entity", "occupied_fact", "missing_target"])
def test_create_new_and_reference_semantics(failure):
    _, snapshot = _seed()
    args = _args(snapshot.revision, _contribution([_entity(), _assertion()]))

    def read(query):
        result = _matches(query)
        if failure == "occupied_entity":
            return replace(result, entity_ids=query.entity_ids)
        if failure == "occupied_fact":
            return replace(result, assertion_ids=query.assertion_ids)
        return replace(result, entity_ids=frozenset())

    with pytest.raises(ProspectivePublicationIntegrityError) as error:
        plan_record_add(**args, read=read)
    assert error.value.reason == (
        "durable_entity_not_in_parent"
        if failure == "missing_target"
        else "identity_allocation_collision"
    )


@pytest.mark.parametrize("failure", ["missing", "extra", "stale", "descriptor", "predicate"])
def test_mismatched_dependencies_and_vocabulary(failure):
    _, snapshot = _seed()
    fact = _assertion(predicate="unknown:relation") if failure == "predicate" else _assertion()
    args = _args(snapshot.revision, _contribution([_entity(), fact]))
    if failure == "descriptor":
        args["domain_contract"].domain_revision = "other"

    def read(query):
        result = _matches(query)
        if failure == "missing":
            return replace(result, evidence=())
        if failure == "extra":
            return replace(result, assertion_ids=frozenset({"assertion:unrelated"}))
        if failure == "stale":
            return replace(result, lookup=replace(query, revision_id="other"))
        return result

    with pytest.raises(GovernedMaterializationIntegrityError):
        plan_record_add(**args, read=read)


def test_noncreation_unaccepted_or_stale_cannot_dispatch_lookup():
    _, snapshot = _seed()
    args = _args(snapshot.revision, _contribution([_entity()]))
    retract = RetractAssertion(item_id="i", target_assertion_id="a")
    for invalid in (
        _args(snapshot.revision, _contribution([retract])),
        args | {"dispositions": _rejected("create-1")},
        args | {"publication": _publication("other")},
    ):
        with pytest.raises(GovernedMaterializationIntegrityError):
            plan_record_add(**invalid, read=lambda _: pytest.fail("invalid lookup"))


def test_forged_binding_does_not_reach_record_plan(monkeypatch):
    _, snapshot = _seed()
    args = _args(snapshot.revision, _contribution([_entity(), _assertion()]))
    resolve = record_add._resolve_prospective_contribution

    def forged(**kw):
        result = resolve(**kw)
        return replace(result, committed_result_bindings=result.committed_result_bindings[:1])

    monkeypatch.setattr(record_add, "_resolve_prospective_contribution", forged)
    with pytest.raises(GovernedMaterializationIntegrityError) as error:
        plan_record_add(**args, read=_matches)
    assert error.value.reason == "record_add_binding_mismatch"


def test_old_omitted_default_keeps_its_bytes_and_interpretation():
    repo = InMemoryKnowledgeRevisionRepository()
    seed = genesis_command()
    seed.graph_schema = NATIVE_AUDIENCE_GRAPH_SCHEMA
    old = seed.graph_payload["assertions"][0]
    old["schema_version"] = "dm_assertion_v2"
    old["metadata"].pop("standing")
    old["metadata"]["lifecycle"] = "active"
    original = canonical_json(old)
    snapshot = repo.publish_revision(seed)
    batch = _batch([_entity()], True)
    args = _args(snapshot.revision, batch)
    plan = plan_record_add(**args, read=lambda q: AddDependencies(q, frozenset(), frozenset(), ()))
    assert [kind for kind, _, _ in plan.rows] == ["entities"]
    parsed = NativeParsedRevisionCache().parse(snapshot)
    receipt = _publish(repo, parsed, batch, args["dispositions"], "add").prospective_result
    projected = repo.get_revision(SPACE, receipt.published_revision_id).graph_payload["assertions"][
        0
    ]
    assert canonical_json(snapshot.graph_payload["assertions"][0]) == original
    assert "explicit_release_allowed" not in old["metadata"]
    assert projected["metadata"]["explicit_release_allowed"] is True
    assert AssertionV2.model_validate(old) == AssertionV2.model_validate(projected)
