import subprocess
import sys
from pathlib import Path

import pytest
from scripts.generate_vnext_contract_bundle import make_bundle

from dungeonmind.contracts import vnext


@pytest.mark.parametrize("revision", ["v1", "v2"])
def test_checked_in_vnext_bundle_is_reproducible(revision: str) -> None:
    root = Path(__file__).parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "scripts/generate_vnext_contract_bundle.py",
            "--revision",
            revision,
            "--check",
        ],
        cwd=root,
        check=False,
    )
    assert result.returncode == 0


def test_bundle_inventory_matches_public_contract_models() -> None:
    bundle = make_bundle()
    bundle_names = {item["public_name"] for item in bundle["contracts"]}
    model_names = {model.__name__ for model in vnext.PUBLIC_CONTRACT_MODELS}
    assert bundle_names == model_names
    assert model_names <= set(vnext.__all__)
    assert "semantic_invariants" in bundle
    assert bundle["semantic_invariants"]["invariant_count"] == len(
        bundle["semantic_invariants"]["invariants"]
    )


def test_source_publication_contracts_are_additive_outside_frozen_inventory():
    assert tuple(m.__name__ for m in vnext.PUBLIC_CONTRACT_MODELS) == (
        "Assertion",
        "ContributionDisposition",
        "DomainContractDescriptor",
        "DomainContractRef",
        "Entity",
        "EvidenceRefV3",
        "IdentityAlias",
        "IdentityDecisionV3",
        "KnowledgeContribution",
        "KnowledgeHead",
        "KnowledgeRevision",
        "ProjectionRequest",
        "ProjectionSnapshot",
        "PublishKnowledgeRevisionCommand",
        "SemanticProfileDescriptorV2",
        "SourceArtifactV3",
        "SourceRevisionV2",
    )
    assert vnext.GovernedNativeSourcePublicationV1 not in vnext.PUBLIC_CONTRACT_MODELS
    assert vnext.GovernedNativeSourcePublicationReceiptV1 not in vnext.PUBLIC_CONTRACT_MODELS


def test_audience_bundle_advertises_the_new_wire_records() -> None:
    bundle = make_bundle(revision="v2")
    assert bundle["validation_scope"] == "structural_only"
    assert "semantic_invariants" not in bundle
    contracts = {
        item["public_name"]: item["canonical_json_schema"]
        for item in bundle["contracts"]
    }
    assert set(contracts) == {
        "AssertionV2",
        "GovernedNativeSourcePublicationV2",
        "IdentityAliasV2",
        "KnowledgeContributionV2",
        "ProspectiveAliasContributionV2",
        "ProspectiveKnowledgeContributionV2",
        "ProjectionRequestV2",
        "ProjectionSnapshotV2",
    }
    assert "standing_selector" not in contracts["ProjectionRequestV2"]["properties"]
    metadata = contracts["AssertionV2"]["$defs"]["AssertionMetadataV2"]
    assert {"visibility", "lifecycle"} <= set(metadata["required"])
    assert "standing" not in metadata["properties"]


def test_write_contracts_require_explicit_audience_and_reject_legacy_standing() -> None:
    from pydantic import ValidationError

    fields = {
        "contribution_id": "contribution:one",
        "space_id": "space:one",
        "producer": "test",
        "produced_at": "2026-11-28T00:00:00Z",
        "status": "ready",
    }
    assertion = {
        "kind": "create_assertion",
        "item_id": "item:one",
        "client_op_id": "op:one",
        "subject": {"kind": "durable_entity", "entity_id": "entity:one"},
        "predicate": "test:title",
        "value": {"kind": "literal", "value": "Test room"},
        "metadata": {
            "visibility": {"kind": "public"},
            "epistemic_basis": "asserted",
            "claim_mode": "test:fact",
            "temporal_scope": {"kind": "timeless"},
            "lifecycle": "active",
        },
    }
    parsed = vnext.ProspectiveKnowledgeContributionV2.model_validate(
        {**fields, "items": [assertion]}
    )
    assert parsed.model_dump(mode="json")["items"][0]["metadata"] == {
        "visibility": {"kind": "public"},
        "epistemic_basis": "asserted",
        "claim_mode": "test:fact",
        "temporal_scope": {"kind": "timeless"},
        "lifecycle": "active",
        "explicit_release_allowed": True,
        "scope": [],
        "evidence_ref_ids": [],
        "domain_metadata": [],
    }
    assertion["metadata"]["standing"] = "provisional"
    with pytest.raises(ValidationError, match="standing"):
        vnext.ProspectiveKnowledgeContributionV2.model_validate({**fields, "items": [assertion]})
    alias_add = {
        "kind": "propose_identity_decision",
        "item_id": "item:alias",
        "decision": {
            "decision_id": "decision:alias",
            "space_id": fields["space_id"],
            "decision_kind": "alias_add",
            "subject_entity_ids": ["entity:one"],
            "alias": "The Architect",
            "status": "active",
            "created_at": fields["produced_at"],
        },
    }
    with pytest.raises(ValidationError, match="alias_visibility is required"):
        vnext.KnowledgeContributionV2.model_validate({**fields, "items": [alias_add]})
    alias_add["alias_visibility"] = {"kind": "labels_any", "labels": ["test:gm"]}
    vnext.KnowledgeContributionV2.model_validate({**fields, "items": [alias_add]})
