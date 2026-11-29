from datetime import UTC, datetime

import pytest

from dungeonmind.application.vnext.audience_migration import plan_audience_graph_migration
from dungeonmind.application.vnext.authority import revision_from_command
from dungeonmind.application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from dungeonmind.application.vnext.native_source_access import NativeParsedRevisionCache
from dungeonmind.application.vnext.records import StoredKnowledgeRevision
from dungeonmind.contracts.vnext.common import KnowledgeStanding
from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.unit.test_vnext_entity_reads import _lab_contract
from tests.unit.test_vnext_parsed_knowledge_revision import _make_base_revision
from tests.unit.test_vnext_source_wire import _payload

NOW = datetime(2026, 11, 28, tzinfo=UTC)
GM = "test:gm"
PLAYER = "test:player"


def _fixture():
    payload = _payload()
    used_labels = {
        label
        for row in payload["assertions"]
        for label in row["metadata"]["visibility"].get("labels", [])
    }
    domain = _lab_contract().model_copy(
        update={
            "visibility_labels": sorted(used_labels | {GM, PLAYER, "test:one", "test:two"}),
        }
    )
    domain_ref = _make_base_revision().domain_contract_ref.model_copy(
        update={
            "domain_id": domain.domain_id,
            "domain_revision": domain.domain_revision,
            "descriptor_sha256": canonical_sha256(domain.model_dump(mode="json")),
        }
    )
    command = PublishKnowledgeRevisionCommand(
        space_id="space:migration",
        operation_ids=["op:seed"],
        graph_schema=NATIVE_VNEXT_GRAPH_SCHEMA,
        graph_payload=payload,
        domain_contract_ref=domain_ref,
        semantic_profile_ref=_make_base_revision().semantic_profile_ref,
        created_at=NOW,
    )
    return domain, command


def _plan(domain, seed):
    parent = StoredKnowledgeRevision.seal(revision_from_command(seed), seed.graph_payload)
    plan = plan_audience_graph_migration(
        parent,
        domain_contract=domain,
        operation_id="op:migrate",
        created_at=NOW,
        gm_label=GM,
        player_label=PLAYER,
    )
    assert parent.graph_payload == seed.graph_payload
    return parent, plan


@pytest.mark.parametrize("standing", list(KnowledgeStanding))
@pytest.mark.parametrize(
    "visibility",
    [
        {"kind": "public"},
        {"kind": "labels_any", "labels": [PLAYER]},
        {"kind": "labels_any", "labels": [GM]},
        {"kind": "labels_any", "labels": [GM, PLAYER]},
        {"kind": "labels_all", "labels": [PLAYER, "test:one"]},
    ],
)
def test_pinned_child_preserves_graph_data_and_effective_role_access(standing, visibility):
    from dungeonmind.application.vnext.admission import visibility_visible

    domain, seed = _fixture()
    seed.graph_payload["assertions"][0]["metadata"].update(
        standing=standing.value, visibility=visibility
    )
    seed.graph_payload["aliases"][0]["standing"] = standing.value
    parent, plan = _plan(domain, seed)
    assert plan == _plan(domain, seed)[1]
    assert (
        plan.parent_revision_id == plan.expected_parent_revision_id == parent.revision.revision_id
    )
    assert plan.domain_contract_ref == parent.revision.domain_contract_ref
    assert plan.semantic_profile_ref == parent.revision.semantic_profile_ref

    old = NativeParsedRevisionCache().parse(parent)
    child = StoredKnowledgeRevision.seal(revision_from_command(plan), plan.graph_payload)
    new = NativeParsedRevisionCache().parse(child)
    assert old.entities_by_id == new.entities_by_id
    assert old.evidence_by_id == new.evidence_by_id
    assertion_id = seed.graph_payload["assertions"][0]["assertion_id"]
    alias_id = seed.graph_payload["aliases"][0]["alias_id"]
    before = old.assertions_by_id[assertion_id]
    after = new.assertions_by_id[assertion_id]
    alias = new.aliases_by_id[alias_id]
    assert before.value == after.value
    assert before.metadata.evidence_ref_ids == after.metadata.evidence_ref_ids
    assert before.metadata.claim_mode == after.metadata.claim_mode
    assert before.metadata.epistemic_basis == after.metadata.epistemic_basis
    assert after.metadata.standing is None
    assert alias.visibility is not None
    assert alias.evidence_ref_ids == old.aliases_by_id[alias_id].evidence_ref_ids
    for audience in (frozenset({GM}), frozenset({PLAYER}), frozenset({GM, PLAYER})):
        labels = frozenset(domain.visibility_labels)
        allowed = standing == KnowledgeStanding.ESTABLISHED or (
            standing == KnowledgeStanding.PROVISIONAL and GM in audience
        )
        assert (
            after.metadata.lifecycle == "active"
            and visibility_visible(
                after.metadata.visibility, audience=audience, declared_labels=labels
            )
        ) == (
            allowed
            and visibility_visible(
                before.metadata.visibility, audience=audience, declared_labels=labels
            )
        )
        assert (
            alias.lifecycle == "active"
            and visibility_visible(alias.visibility, audience=audience, declared_labels=labels)
        ) == allowed


def test_unrepresentable_audience_is_rejected_without_widening_access():
    domain, seed = _fixture()
    seed.graph_payload["assertions"][0]["metadata"].update(
        standing="provisional",
        visibility={"kind": "labels_any", "labels": ["test:one", "test:two"]},
    )
    with pytest.raises(PersistenceIntegrityError, match="cannot represent"):
        _plan(domain, seed)
