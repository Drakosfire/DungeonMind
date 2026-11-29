from datetime import UTC, datetime, timedelta

import pytest

from dungeonmind.application.vnext.audience_migration import (
    plan_audience_graph_migration,
    publish_audience_graph_migration,
    rollback_audience_graph_migration,
)
from dungeonmind.application.vnext.authority import commit_expected_parent, revision_from_command
from dungeonmind.application.vnext.errors import (
    GovernedMaterializationIntegrityError,
    KnowledgeStaleParentRevisionError,
)
from dungeonmind.application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from dungeonmind.application.vnext.native_source_access import NativeParsedRevisionCache
from dungeonmind.application.vnext.records import StoredKnowledgeRevision
from dungeonmind.contracts.vnext.common import KnowledgeStanding
from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.memory.vnext_knowledge import InMemoryKnowledgeRevisionRepository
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
    assert after.metadata.explicit_release_allowed == (standing == KnowledgeStanding.ESTABLISHED)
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


@pytest.mark.parametrize("intervening_write", [False, True])
def test_migration_and_rollback_use_exact_head_cas(intervening_write):
    domain, seed = _fixture()
    repo = InMemoryKnowledgeRevisionRepository()
    original = repo.publish_revision(seed)
    space_id = original.revision.space_id
    publish = dict(
        space_id=space_id,
        expected_parent_revision_id=original.revision.revision_id,
        domain_contract=domain,
        publication_id="pub:migrate",
        created_at=NOW + timedelta(seconds=1),
        gm_label=GM,
        player_label=PLAYER,
    )
    migrated = publish_audience_graph_migration(repo, **publish)
    assert publish_audience_graph_migration(repo, **publish) == migrated
    assert repo.get_head(space_id).head_revision_id == migrated.published_revision_id
    with pytest.raises(KnowledgeStaleParentRevisionError):
        publish_audience_graph_migration(repo, **{**publish, "publication_id": "pub:stale"})

    rollback = dict(
        space_id=space_id,
        migration_publication_id="pub:migrate",
        publication_id="pub:rollback",
        created_at=NOW + timedelta(seconds=2),
    )
    if intervening_write:
        head_id = migrated.published_revision_id
        stored = repo.get_revision(space_id, head_id)
        later = repo.publish_revision(
            seed.model_copy(
                update={
                    "parent_revision_id": head_id,
                    "expected_parent_revision_id": head_id,
                    "operation_ids": ["op:new"],
                    "graph_schema": stored.revision.graph_schema,
                    "graph_payload": stored.graph_payload,
                }
            )
        )
        with pytest.raises(KnowledgeStaleParentRevisionError):
            rollback_audience_graph_migration(repo, **rollback)
        assert repo.get_head(space_id).head_revision_id == later.revision.revision_id
    else:
        restored = rollback_audience_graph_migration(repo, **rollback)
        assert rollback_audience_graph_migration(repo, **rollback) == restored
        assert repo.get_head(space_id).head_revision_id == restored.published_revision_id
        assert restored.expected_parent_revision_id == migrated.published_revision_id
        assert restored.graph_payload_sha256 == original.graph_payload_sha256
        restored_revision = repo.get_revision(space_id, restored.published_revision_id)
        assert restored_revision.graph_payload == original.graph_payload
        assert repo.get_revision(space_id, original.revision.revision_id) == original
        assert repo.get_revision(
            space_id, migrated.published_revision_id
        ).revision.graph_schema != (original.revision.graph_schema)
        assert publish_audience_graph_migration(repo, **publish) == migrated
        assert repo.get_head(space_id).head_revision_id == restored.published_revision_id


def test_v2_replay_cannot_activate_a_matching_malformed_row():
    domain, seed = _fixture()
    parent, plan = _plan(domain, seed)
    plan.graph_payload["assertions"][0]["metadata"]["lifecycle"] = "unrecognized"
    existing = StoredKnowledgeRevision.seal(revision_from_command(plan), plan.graph_payload)
    repo = InMemoryKnowledgeRevisionRepository()
    repo.publish_revision(seed)
    changes = []
    with pytest.raises(GovernedMaterializationIntegrityError):
        commit_expected_parent(
            plan,
            read_head=lambda: repo.get_head(parent.revision.space_id),
            read_revision=lambda _: existing,
            insert_revision=changes.append,
            advance_head=lambda head, event: changes.append((head, event)),
        )
    assert not changes


@pytest.mark.parametrize("downgrade", [False, True])
def test_ordinary_publication_cannot_change_the_pinned_graph_schema(downgrade):
    domain, seed = _fixture()
    repo = InMemoryKnowledgeRevisionRepository()
    original = repo.publish_revision(seed)
    _, plan = _plan(domain, seed)
    if downgrade:
        migrated = publish_audience_graph_migration(
            repo,
            space_id=seed.space_id,
            expected_parent_revision_id=original.revision.revision_id,
            domain_contract=domain,
            publication_id="pub:authorized",
            created_at=NOW,
            gm_label=GM,
            player_label=PLAYER,
        )
        head_id = migrated.published_revision_id
        forged = seed
    else:
        head_id = original.revision.revision_id
        forged = plan
    forged = forged.model_copy(update={
        "parent_revision_id": head_id,
        "expected_parent_revision_id": head_id,
        "operation_ids": ["op:ordinary"],
    })
    with pytest.raises(PersistenceIntegrityError, match="differs from pinned parent"):
        repo.publish_revision(forged)
    assert repo.get_head(seed.space_id).head_revision_id == head_id
