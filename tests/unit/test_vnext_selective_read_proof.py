"""Exact pin and selective fact/bucket integrity."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest

from dungeonmind.application.vnext._read_artifact import _decode_authenticated_fact_rows
from dungeonmind.application.vnext._selective_read_proof import (
    SOURCE_SUPPORT_DIRECTORY,
    SOURCE_SUPPORT_PAGE,
    SOURCE_SUPPORT_PAGE_SIZE,
    _qualify_event_directory,
    _source_support_buckets,
    build_selective_read_projection,
    build_selective_read_proof,
    open_selective_read_proof,
    source_support_key,
    verify_selective_buckets,
    verify_selective_records,
)
from dungeonmind.application.vnext.admission import predicate_value_kind_allowed
from dungeonmind.application.vnext.builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from dungeonmind.application.vnext.event_passage_reads import EventPassageTerms
from dungeonmind.application.vnext.records import StoredKnowledgeRevision
from dungeonmind.contracts.semantic_profile import SemanticProfileRef
from dungeonmind.contracts.vnext.common import (
    EpistemicBasis,
    KnowledgeStanding,
    PublicVisibility,
    TimelessTemporalScope,
)
from dungeonmind.contracts.vnext.domain import (
    Assertion,
    AssertionMetadata,
    DomainContractRef,
    Entity,
    EntityRefValue,
    SemanticProfileDescriptorV2,
    SemanticProfileDescriptorV3,
)
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError, PersistenceUnavailableError


@pytest.fixture
def sample():
    entities = [Entity(entity_id=name).model_dump(mode="json") for name in ("a", "b")]
    edge = Assertion(
        assertion_id="ab",
        subject_entity_id="a",
        predicate="demo:edge",
        value=EntityRefValue(entity_id="b"),
        metadata=AssertionMetadata(
            standing=KnowledgeStanding.ESTABLISHED,
            visibility=PublicVisibility(),
            epistemic_basis=EpistemicBasis.ASSERTED,
            claim_mode="demo:fact",
            temporal_scope=TimelessTemporalScope(),
        ),
    ).model_dump(mode="json")
    payload = dict(entities=entities, assertions=[edge], aliases=[], evidence=[])
    revision = KnowledgeRevision(
        space_id="space",
        revision_id="revision",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        operation_ids=["op:seed"],
        graph_schema="dm_vnext_graph_v1",
        graph_payload_sha256=canonical_sha256(payload),
        domain_contract_ref=DomainContractRef(
            domain_id="demo.world",
            domain_revision="1",
            descriptor_sha256="a" * 64,
        ),
        semantic_profile_ref=SemanticProfileRef(
            profile_id="demo.world.profile",
            profile_revision="1",
            descriptor_sha256="b" * 64,
        ),
    )
    content = build_selective_read_proof(StoredKnowledgeRevision.seal(revision, payload))
    return revision, edge, content


def open_trusted(revision, content):
    return open_selective_read_proof(
        content,
        expected_sha256=sha256(content).hexdigest(),
        revision=revision,
    )


def test_revision_binding_and_independent_digest(sample):
    revision, _, content = sample
    open_trusted(revision, content)
    with pytest.raises(PersistenceIntegrityError, match="revision binding"):
        open_trusted(revision.model_copy(update={"revision_id": "other"}), content)
    with pytest.raises(PersistenceIntegrityError, match="revision binding"):
        open_trusted(revision.model_copy(update={"operation_ids": ["other"]}), content)

    changed = json.loads(content)
    changed["buckets"]["outgoing"].clear()
    with pytest.raises(PersistenceIntegrityError, match="digest mismatch"):
        open_selective_read_proof(
            json.dumps(changed).encode(),
            expected_sha256=sha256(content).hexdigest(),
            revision=revision,
        )


def test_bucket_completeness_and_exact_direction(sample):
    revision, _, content = sample
    proof = open_trusted(revision, content)
    verify_selective_buckets(proof, "outgoing", ["a", "b"], [("a", [["ab", "a", "b"]]), ("b", [])])
    verify_selective_buckets(proof, "incoming", ["b"], [("b", [["ab", "a", "b"]])])
    with pytest.raises(PersistenceIntegrityError, match="missing or duplicated"):
        verify_selective_buckets(proof, "outgoing", ["a", "b"], [("a", [["ab", "a", "b"]])])
    with pytest.raises(PersistenceIntegrityError, match="seal mismatch"):
        verify_selective_buckets(proof, "outgoing", ["a"], [("a", [])])
    with pytest.raises(PersistenceIntegrityError, match="seal mismatch"):
        verify_selective_buckets(proof, "outgoing", ["a"], [("a", [["ab", "a", "wrong"]])])


def test_selected_fact_integrity_and_absence(sample):
    revision, edge, content = sample
    proof = open_trusted(revision, content)
    verify_selective_records(proof, "assertions", ["ab", "absent"], [("ab", edge)])
    with pytest.raises(PersistenceIntegrityError, match="missing or unexpected"):
        verify_selective_records(proof, "assertions", ["ab"], [])
    with pytest.raises(PersistenceIntegrityError, match="seal mismatch"):
        verify_selective_records(
            proof, "assertions", ["ab"], [("ab", edge | {"subject_entity_id": "wrong"})]
        )


def test_source_support_groups_exact_pins_and_pages_in_stable_order():
    evidence = SimpleNamespace(
        evidence_role="support", can_open_source=True, can_highlight_span=True,
        source_artifact_id="artifact", source_revision_id="r1", source_span_ref_id="span",
    )
    other = SimpleNamespace(
        evidence_role="support", can_open_source=True, can_highlight_span=True,
        source_artifact_id="artifact", source_revision_id="r2", source_span_ref_id="span",
    )
    ids = tuple(f"assertion:{i:03}" for i in range(SOURCE_SUPPORT_PAGE_SIZE + 1))
    parsed = SimpleNamespace(
        evidence_by_id={"second": other, "first": evidence, "unreferenced": evidence},
        evidence_supporters={"first": tuple(reversed(ids)), "second": ("other",)},
    )
    selector = {
        "scope": [], "visibility": {"kind": "public"}, "standing": "established", "lifecycle": None,
        "evidence_ref_ids": [], "predicate": "demo:edge", "value_kind": "entity_ref",
        "self_edge": False, "claim_mode": "demo:fact", "temporal_schema": None,
        "metadata_schemas": [],
    }
    selectors = {identifier: selector for identifier in (*ids, "other")}
    buckets = _source_support_buckets(parsed, selectors)
    group = canonical_sha256(selector)
    key = source_support_key("artifact", "r1")
    other_key = source_support_key("artifact", "r2")
    assert buckets[SOURCE_SUPPORT_DIRECTORY] == {
        key: [[group, selector, len(ids)]], other_key: [[group, selector, 1]],
    }
    assert buckets[SOURCE_SUPPORT_PAGE] == {
        f"{key}:{group}:0": [[identifier, "first"] for identifier in ids[:-1]],
        f"{key}:{group}:1": [[ids[-1], "first"]],
        f"{other_key}:{group}:0": [["other", "second"]],
    }


def test_source_postings_require_a_surviving_group_containing_their_own_span():
    evidence = {
        key: SimpleNamespace(
            evidence_role="support", can_open_source=True, can_highlight_span=True,
            source_artifact_id=f"artifact:{key}", source_revision_id=f"revision:{key}",
            source_span_ref_id=f"span:{key}",
        )
        for key in ("a", "b", "shared")
    }
    parsed = SimpleNamespace(
        evidence_by_id=evidence, evidence_supporters={key: ("assertion",) for key in evidence},
    )
    selector = {
        "evidence_ref_ids": ["a", "b", "shared"],
        "evidence_groups": [["a", "shared"], ["b", "shared"]],
    }
    directory = _source_support_buckets(parsed, {"assertion": selector})[SOURCE_SUPPORT_DIRECTORY]
    assert directory[source_support_key("artifact:a", "revision:a")][0][1] == {
        "evidence_ref_ids": ["a", "shared"], "evidence_groups": [["a", "shared"]],
    }
    assert directory[source_support_key("artifact:b", "revision:b")][0][1] == {
        "evidence_ref_ids": ["b", "shared"], "evidence_groups": [["b", "shared"]],
    }
    assert directory[source_support_key("artifact:shared", "revision:shared")][0][1] == selector


def test_legacy_projection_keeps_existing_postings_readable(sample):
    revision, edge, _ = sample
    payload = {
        "entities": [Entity(entity_id=name).model_dump(mode="json") for name in ("a", "b")],
        "assertions": [edge],
        "aliases": [],
        "evidence": [],
    }
    stored = StoredKnowledgeRevision.seal(revision, payload)
    legacy = build_selective_read_projection(stored)
    terms = EventPassageTerms(
        placement_predicate="demo:edge", label_predicate="demo:name",
        observed_claim_mode="demo:fact", temporal_schema="demo:anchor",
    )
    projected = build_selective_read_projection(stored, event_terms=terms)
    legacy_proof = open_trusted(revision, legacy.proof)
    current_proof = open_trusted(revision, projected.proof)
    assert legacy_proof.event_terms is None
    assert current_proof.event_terms == terms
    assert SOURCE_SUPPORT_DIRECTORY not in legacy_proof.buckets
    assert legacy_proof.records == current_proof.records
    assert legacy_proof.buckets == {
        key: current_proof.buckets[key] for key in legacy_proof.buckets
    }
    verify_selective_buckets(legacy_proof, "incoming", ["b"], [("b", [["ab", "a", "b"]])])


def test_audience_graph_proof_binds_revision_and_decodes_selected_records(sample):
    v1_revision, edge, _ = sample
    edge["schema_version"] = "dm_assertion_v2"
    edge["metadata"].pop("standing")
    edge["metadata"]["lifecycle"] = "retracted"
    payload = {
        "entities": [Entity(entity_id=name).model_dump(mode="json") for name in ("a", "b")],
        "assertions": [edge],
        "aliases": [],
        "evidence": [],
    }
    revision = v1_revision.model_copy(update={
        "graph_schema": NATIVE_AUDIENCE_GRAPH_SCHEMA,
        "graph_payload_sha256": canonical_sha256(payload),
    })
    projection = build_selective_read_projection(StoredKnowledgeRevision.seal(revision, payload))
    proof = open_trusted(revision, projection.proof)
    selected = projection.records["assertions"]["ab"]
    verify_selective_records(proof, "assertions", ["ab"], [("ab", selected)])
    facts = _decode_authenticated_fact_rows(
        {**payload, "assertions": [selected]}, graph_schema=revision.graph_schema,
    )
    assert facts is not None
    assert facts.assertions[0].metadata.lifecycle == "retracted"
    assert facts.assertions[0].metadata.standing is None

    with pytest.raises(PersistenceIntegrityError, match="revision binding"):
        open_trusted(
            revision.model_copy(update={"graph_schema": v1_revision.graph_schema}),
            projection.proof,
        )
    with pytest.raises(PersistenceIntegrityError, match="seal mismatch"):
        verify_selective_records(
            proof, "assertions", ["ab"],
            [("ab", {**selected, "metadata": {**selected["metadata"], "lifecycle": "active"}})],
        )

@pytest.mark.parametrize(
    ("constant", "ceiling", "message"),
    [
        ("_MAX_EVENT_DIRECTORY_ENTRIES", 2, "partitions"),
        ("_MAX_EVENT_DIRECTORY_DEPENDENCIES", 4, "evidence references"),
        ("_MAX_EVENT_DIRECTORY_BYTES", 1, "directory bytes"),
    ],
)
def test_event_directory_checks_worst_scope_before_activation(monkeypatch, constant, ceiling,
                                                            message):
    from dungeonmind.application.vnext import _selective_read_proof

    entry = ["group", {"evidence_ref_ids": ["a", "b"]}, 99]
    directory = {"one": [entry], "two": [entry, entry], "three": [entry]}
    _qualify_event_directory(directory, max_keys=2)
    monkeypatch.setattr(_selective_read_proof, constant, ceiling)
    with pytest.raises(PersistenceUnavailableError, match=message):
        _qualify_event_directory(directory, max_keys=2)

@pytest.mark.parametrize("version", [2, 3])
def test_last_fixed_predicate_declaration_remains_authoritative(version):
    profile_data = {
        "profile_id": "demo.profile",
        "profile_revision": "1",
        "term_namespaces": ["demo", "open"],
        "predicates": [
            {"term": "demo:edge", "allowed_value_kinds": ["literal"]},
            {"term": "demo:edge", "allowed_value_kinds": ["entity_ref"]},
        ],
    }
    if version == 3:
        profile = SemanticProfileDescriptorV3.model_validate({
            **profile_data,
            "open_predicate_namespaces": [
                {"namespace": "open", "allowed_value_kinds": ["entity_ref"]},
            ],
        })
    else:
        profile = SemanticProfileDescriptorV2.model_validate(profile_data)
    assert predicate_value_kind_allowed("demo:edge", "entity_ref", semantic_profile=profile)
    assert not predicate_value_kind_allowed("demo:edge", "literal", semantic_profile=profile)
