from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dungeonmind.application.vnext import native_source_admission as admission
from dungeonmind.application.vnext.audience_migration import publish_audience_graph_migration
from dungeonmind.application.vnext.authority import revision_from_command
from dungeonmind.application.vnext.builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from dungeonmind.application.vnext.errors import (
    KnowledgePublicationIdempotencyConflictError,
    KnowledgeStaleParentRevisionError,
    NativeTextSourceAccessIntegrityError,
    NativeTextSourceAdmissionIntegrityError,
)
from dungeonmind.application.vnext.initialization import initialize_empty_knowledge_space
from dungeonmind.application.vnext.native_source_access import (
    open_admitted_native_text,
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.native_source_admission import (
    _snapshot_command,
    native_source_command_sha256,
    plan_native_source_append,
    publish_native_text_source_evidence,
)
from dungeonmind.contracts.vnext.common import LabelsAnyVisibility, PublicVisibility
from dungeonmind.contracts.vnext.domain import (
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
)
from dungeonmind.contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeTextEvidenceSpanRequestV1,
    NativeTextSourceAccessV1,
    NativeTextSourceAdmissionV1,
    NativeTextSourceOriginV1,
    NativeUtf8SpanProofV1,
)
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.memory.vnext_sources import (
    InMemoryNativeSourceEvidenceRepository,
)

NOW = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
BODY = "A quiet map — with exact bytes.\n"
CONTRACT_PATH = (
    Path(__file__).parents[2]
    / "Docs"
    / "Contracts"
    / "vnext"
    / "dm_native_source_admission_v1.json"
)


def _domain(*, visibility_labels: list[str] | None = None) -> DomainContractDescriptor:
    return DomainContractDescriptor(
        domain_id="test.native-source",
        domain_revision="1",
        visibility_labels=visibility_labels or [],
        source_annotation_schemas=[],
        admission_policy_id="test.native-source.allow",
    )


def _profile() -> SemanticProfileDescriptorV2:
    return SemanticProfileDescriptorV2(
        profile_id="test.native-source.profile",
        profile_revision="1",
        term_namespaces=["test"],
    )


def _request(
    *,
    space_id: str = "space:native-source",
    admission_id: str = "admit:map-1",
    parent_revision_id: str,
    body: str = BODY,
    visibility: PublicVisibility | LabelsAnyVisibility | None = None,
) -> NativeTextSourceAdmissionV1:
    encoded = body.encode("utf-8")
    return NativeTextSourceAdmissionV1(
        space_id=space_id,
        admission_id=admission_id,
        expected_parent_revision_id=parent_revision_id,
        created_at=NOW + timedelta(minutes=1),
        body_text=body,
        expected_body_sha256=hashlib.sha256(encoded).hexdigest(),
        source_classification="test:authored_text",
        authority="primary",
        visibility=visibility or PublicVisibility(kind="public"),
        spans=[
            NativeTextEvidenceSpanRequestV1(
                client_ref="opening",
                evidence_role="support",
                start_byte=0,
                end_byte=len(encoded),
                expected_slice_sha256=hashlib.sha256(encoded).hexdigest(),
            )
        ],
    )


def _initialized(*, visibility_labels=None):
    repository = InMemoryNativeSourceEvidenceRepository()
    domain = _domain(visibility_labels=visibility_labels)
    profile = _profile()
    genesis = initialize_empty_knowledge_space(
        repository=repository,
        space_id="space:native-source",
        initialization_id="init:native-source",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    return repository, domain, profile, genesis


@pytest.mark.parametrize("migrated", [False, True])
def test_public_admission_commits_exact_body_span_and_child_evidence(migrated):
    gm_label, player_label = "test.visibility:gm", "test.visibility:player"
    repository, domain, profile, genesis = _initialized(
        visibility_labels=[gm_label, player_label] if migrated else None,
    )
    parent = genesis
    if migrated:
        parent = publish_audience_graph_migration(
            repository,
            space_id=genesis.space_id,
            expected_parent_revision_id=genesis.published_revision_id,
            domain_contract=domain,
            publication_id="test:audience-migration",
            created_at=NOW,
            gm_label=gm_label,
            player_label=player_label,
        )
    request = _request(parent_revision_id=parent.published_revision_id)

    receipt = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )

    # Full companion and publication receipts emitted by b1072e5.
    expected = (
        "d2ae4d530f15324108b90040947022c9fa102a633b2dce82cd472cc536c58748"
        if migrated else "0a05aee0abc2cdcf750cce53b43ae07c5d92798b4e91aed9b8a6c15bcaabd88d"
    )
    assert canonical_sha256(receipt.model_dump(mode="json")) == expected
    assert repository.get_head(request.space_id).head_revision_id == receipt.published_revision_id
    child = repository.get_revision(request.space_id, receipt.published_revision_id)
    assert child is not None
    assert (child.revision.graph_schema == NATIVE_AUDIENCE_GRAPH_SCHEMA) is migrated
    assert child.graph_payload["entities"] == []
    assert child.graph_payload["assertions"] == []
    assert child.graph_payload["aliases"] == []
    assert len(child.graph_payload["evidence"]) == 1
    evidence_id = receipt.bindings[0].evidence_ref_id
    evidence = next(
        item for item in child.graph_payload["evidence"] if item["evidence_ref_id"] == evidence_id
    )

    context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=receipt.published_revision_id,
        domain_contract=domain,
    )
    access = open_admitted_native_text(context, evidence_id)
    assert access.status == "available"
    assert access.body_text == BODY
    assert access.body_sha256 == request.expected_body_sha256
    assert access.span_start_byte == 0
    assert access.span_end_byte == len(BODY.encode("utf-8"))
    assert evidence["source_artifact_id"] == receipt.source_artifact_id


def _assert_exact_origin_admissions(repository, domain, profile, genesis):
    def publish(admission, namespace, obj, origin_revision, parent):
        request = _request(
            space_id=genesis.space_id,
            admission_id=admission,
            parent_revision_id=parent,
        ).model_copy(update={"origin": NativeTextSourceOriginV1(
            namespace=namespace, object_id=obj, revision_id=origin_revision,
        )})
        return publish_native_text_source_evidence(
            repository=repository, request=request,
            domain_contract=domain, semantic_profile=profile,
        )

    first = publish(
        "admit:z", "producer:build", "doc:one", "version:1", genesis.published_revision_id,
    )
    other = publish(
        "admit:c", "producer:other", "doc:one", "version:1", first.published_revision_id,
    )
    neighbor = publish(
        "admit:b", "producer:build", "doc:two", "version:1", other.published_revision_id,
    )
    second = publish(
        "admit:a", "producer:build", "doc:one", "version:2", neighbor.published_revision_id,
    )
    query = dict(space_id=genesis.space_id, namespace="producer:build", object_id="doc:one")

    first_page = repository.list_native_origin_admissions(
        **query, through_epoch=second.source_authority_epoch, limit=1,
    )
    assert first_page == (first,)
    assert repository.list_native_origin_admissions(
        **query, through_epoch=second.source_authority_epoch,
        after_epoch=first.source_authority_epoch,
    ) == (second,)
    assert repository.list_native_origin_admissions(
        **query, through_epoch=neighbor.source_authority_epoch,
    ) == (first,)
    assert repository.list_native_origin_admissions(
        **{**query, "space_id": "space:unrelated"}, through_epoch=second.source_authority_epoch,
    ) == ()

    repository.withdraw_native_source(
        space_id=genesis.space_id, source_artifact_id=first.source_artifact_id,
        source_revision_id=first.source_revision_id,
    )
    current_epoch = repository.open_native_source_view(genesis.space_id).epoch
    assert repository.list_native_origin_admissions(
        **query, through_epoch=current_epoch,
    ) == (first, second)


def test_lists_exact_retained_origin_admissions_at_pinned_epoch():
    _assert_exact_origin_admissions(*_initialized())


def test_old_epoch_view_cannot_observe_later_admission():
    repository, domain, profile, genesis = _initialized()
    old_view = repository.open_native_source_view("space:native-source")
    request = _request(parent_revision_id=genesis.published_revision_id)
    receipt = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )

    assert (
        old_view.get_native_text_source(
            source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
            span_id=receipt.bindings[0].span_id,
        )
        is None
    )
    new_view = repository.open_native_source_view("space:native-source")
    assert new_view.epoch == receipt.source_authority_epoch
    assert (
        new_view.get_native_text_source(
            source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
            span_id=receipt.bindings[0].span_id,
        )
        is not None
    )


def test_private_preview_is_non_disclosing_without_exact_audience():
    private_label = "test:private"
    domain = _domain(visibility_labels=[private_label])
    profile = _profile()
    repository = InMemoryNativeSourceEvidenceRepository()
    genesis = initialize_empty_knowledge_space(
        repository=repository,
        space_id="space:native-source",
        initialization_id="init:native-source",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    request = _request(
        parent_revision_id=genesis.published_revision_id,
        visibility=LabelsAnyVisibility(kind="labels_any", labels=[private_label]),
    )
    receipt = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )
    evidence_id = receipt.bindings[0].evidence_ref_id
    hidden_context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=receipt.published_revision_id,
        domain_contract=domain,
    )
    hidden = open_admitted_native_text(hidden_context, evidence_id)
    assert hidden.status == "unavailable"
    assert hidden.body_text is None
    assert hidden.source_artifact_id is None
    visible_context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=receipt.published_revision_id,
        domain_contract=domain,
        audience_labels=[private_label],
    )
    visible = open_admitted_native_text(visible_context, evidence_id)
    assert visible.status == "available"
    assert visible.body_text == BODY
    foreign = open_admitted_native_text(visible_context, "foreign-evidence")
    assert foreign == hidden


@pytest.mark.parametrize("failpoint", ["revision", "publication_receipt", "source", "receipt"])
def test_atomic_failure_rolls_back_child_receipts_events_and_epoch(failpoint: str):
    def fail() -> None:
        raise RuntimeError("injected failure")

    repository = InMemoryNativeSourceEvidenceRepository(
        after_native_source_insert=fail if failpoint == "source" else None,
        after_native_receipt_insert=fail if failpoint == "receipt" else None,
    )
    domain, profile = _domain(), _profile()
    genesis = initialize_empty_knowledge_space(
        repository=repository,
        space_id="space:native-source",
        initialization_id="init:native-source",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    repository._after_revision_insert = fail if failpoint == "revision" else None
    repository._after_native_publication_receipt_insert = (
        fail if failpoint == "publication_receipt" else None
    )
    before_events = repository.head_events("space:native-source")
    request = _request(parent_revision_id=genesis.published_revision_id)
    parent = repository.get_revision("space:native-source", genesis.published_revision_id)
    assert parent is not None
    append = plan_native_source_append(
        request=request, parent=parent.revision, domain_contract=domain, semantic_profile=profile,
    )
    parts = append.parts
    command = _snapshot_command(append, admission.decode_native_graph_payload(parent.graph_payload))
    command_sha = native_source_command_sha256(
        request=request,
        command=command,
        domain_contract=domain,
        semantic_profile=profile,
    )

    with pytest.raises(RuntimeError):
        repository.publish_native_text_source_evidence(
            request=request,
            command=command,
            command_sha256=command_sha,
            domain_contract=domain,
            semantic_profile=profile,
            source_artifact=parts.artifact,
            source_revision=parts.revision,
            body_bytes=parts.body_bytes,
            span_proofs=parts.span_proofs,
        )

    assert (
        repository.get_head("space:native-source").head_revision_id == genesis.published_revision_id
    )
    assert repository.head_events("space:native-source") == before_events
    assert (
        repository.get_native_source_admission_receipt("space:native-source", request.admission_id)
        is None
    )
    assert repository.open_native_source_view("space:native-source").epoch == 0
    assert (
        repository.get_revision("space:native-source", revision_from_command(command).revision_id)
        is None
    )


def test_exact_replay_returns_original_receipt_and_changed_body_conflicts():
    repository, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)
    first = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )
    assert (
        publish_native_text_source_evidence(
            repository=repository,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )
        == first
    )
    changed = _request(
        parent_revision_id=genesis.published_revision_id,
        body="A changed body.\n",
    )
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        publish_native_text_source_evidence(
            repository=repository,
            request=changed,
            domain_contract=domain,
            semantic_profile=profile,
        )


@pytest.mark.parametrize("lose_response", [False, True])
def test_admission_reads_child_once_and_reuses_only_this_calls_parse(monkeypatch, lose_response):
    repository, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)
    read = repository.get_revision
    build = admission.build_parsed_knowledge_revision
    publish = repository.publish_native_text_source_evidence
    reads, builds = [], []

    def counted_read(space_id, revision_id):
        reads.append(revision_id)
        return read(space_id, revision_id)

    def counted_build(**kwargs):
        builds.append(kwargs["revision"].revision_id)
        return build(**kwargs)

    def commit(**kwargs):
        result = publish(**kwargs)
        if lose_response:
            raise TimeoutError("lost source receipt after commit")
        return result

    monkeypatch.setattr(repository, "get_revision", counted_read)
    monkeypatch.setattr(admission, "build_parsed_knowledge_revision", counted_build)
    monkeypatch.setattr(repository, "publish_native_text_source_evidence", commit)
    receipts = []
    for _ in range(2):
        reads.clear()
        builds.clear()
        receipt = publish_native_text_source_evidence(
            repository=repository,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )
        receipts.append(receipt)
        assert reads == builds == [genesis.published_revision_id, receipt.published_revision_id]
    assert receipts[0] == receipts[1]
    assert len(repository.head_events(request.space_id)) == 2


@pytest.mark.parametrize("fault", ["missing", "payload", "envelope", "source"])
def test_admission_replay_still_verifies_child_and_live_source(monkeypatch, fault):
    repository, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)

    def admit():
        return publish_native_text_source_evidence(
            repository=repository,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )

    receipt = admit()
    read = repository.get_revision

    def faulty_read(space_id, revision_id):
        stored = read(space_id, revision_id)
        if revision_id != receipt.published_revision_id:
            return stored
        if fault == "missing":
            return None
        if fault == "payload":
            return replace(stored, _payload_json="{}")
        if fault == "envelope":
            revision = stored.revision.model_copy(update={"graph_payload_sha256": "0" * 64})
            return replace(stored, revision=revision)
        return stored

    monkeypatch.setattr(repository, "get_revision", faulty_read)
    if fault == "source":
        del repository._native_records[request.space_id, receipt.source_artifact_id]
    with pytest.raises(PersistenceIntegrityError):
        admit()
    assert len(repository.head_events(request.space_id)) == 2


def test_concurrent_same_admission_is_one_exact_replay():
    repository, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)

    def publish():
        return publish_native_text_source_evidence(
            repository=repository,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = tuple(pool.map(lambda _: publish(), range(2)))
    assert first == second
    assert len(repository.head_events(request.space_id)) == 2
    assert repository.open_native_source_view(request.space_id).epoch == 1


def test_concurrent_distinct_admissions_from_same_parent_have_one_winner():
    repository, domain, profile, genesis = _initialized()
    requests = (
        _request(admission_id="admit:first", parent_revision_id=genesis.published_revision_id),
        _request(admission_id="admit:second", parent_revision_id=genesis.published_revision_id),
    )

    def publish(request):
        try:
            return publish_native_text_source_evidence(
                repository=repository,
                request=request,
                domain_contract=domain,
                semantic_profile=profile,
            )
        except KnowledgeStaleParentRevisionError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(publish, requests))
    assert sum(not isinstance(item, KnowledgeStaleParentRevisionError) for item in outcomes) == 1
    assert sum(isinstance(item, KnowledgeStaleParentRevisionError) for item in outcomes) == 1
    assert len(repository.head_events("space:native-source")) == 2
    assert repository.open_native_source_view("space:native-source").epoch == 1


def test_corrupt_native_body_fails_closed_without_returning_bytes():
    repository, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)
    receipt = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )
    context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=receipt.published_revision_id,
        domain_contract=domain,
    )
    key = (request.space_id, receipt.source_artifact_id)
    object.__setattr__(repository._native_records[key], "body", b"tampered bytes")
    with pytest.raises(NativeTextSourceAccessIntegrityError):
        open_admitted_native_text(context, receipt.bindings[0].evidence_ref_id)


def test_invalid_utf8_span_is_rejected_before_mutation():
    repository, domain, profile, genesis = _initialized()
    body = "évidence".encode()
    request = NativeTextSourceAdmissionV1(
        space_id="space:native-source",
        admission_id="admit:bad-span",
        expected_parent_revision_id=genesis.published_revision_id,
        created_at=NOW + timedelta(minutes=1),
        body_text=body.decode("utf-8"),
        expected_body_sha256=hashlib.sha256(body).hexdigest(),
        source_classification="test:authored_text",
        authority="primary",
        visibility=PublicVisibility(kind="public"),
        spans=[
            NativeTextEvidenceSpanRequestV1(
                client_ref="mid-codepoint",
                evidence_role="support",
                start_byte=1,
                end_byte=3,
                expected_slice_sha256=hashlib.sha256(body[1:3]).hexdigest(),
            )
        ],
    )
    before_events = repository.head_events("space:native-source")
    with pytest.raises(NativeTextSourceAdmissionIntegrityError):
        publish_native_text_source_evidence(
            repository=repository,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )
    assert (
        repository.get_head("space:native-source").head_revision_id == genesis.published_revision_id
    )
    assert repository.head_events("space:native-source") == before_events
    assert repository.open_native_source_view("space:native-source").epoch == 0


def test_additive_native_source_contract_artifact_is_reproducible():
    models = (
        NativeTextSourceAdmissionV1,
        NativeUtf8SpanProofV1,
        NativeSourceAdmissionReceiptV1,
        NativeTextSourceAccessV1,
    )
    bundle = {
        "schema": "dm_native_source_admission_contract_v1",
        "contracts": [
            {
                "name": model.__name__,
                "schema": model.model_json_schema(
                    by_alias=True,
                    ref_template="#/$defs/{model}",
                ),
            }
            for model in models
        ],
    }
    bundle["aggregate_sha256"] = canonical_sha256(bundle)
    expected = json.dumps(bundle, sort_keys=True, indent=2) + "\n"
    assert CONTRACT_PATH.read_text(encoding="utf-8") == expected


def test_append_plan_uses_only_header_and_declared_source_inputs(monkeypatch):
    repository, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)
    header = repository.get_revision(request.space_id, genesis.published_revision_id).revision
    request.origin = NativeTextSourceOriginV1(namespace="lab", object_id="doc", revision_id="v1")
    request.spans.append(request.spans[0].model_copy(update={"client_ref": "another"}))

    def forbidden(*args, **kwargs):
        pytest.fail("planning must not materialize a graph")

    for name in ("encode_native_graph_payload", "decode_native_graph_payload", "_snapshot_command"):
        monkeypatch.setattr(admission, name, forbidden)
    plan = plan_native_source_append(
        parent=header, request=request, domain_contract=domain, semantic_profile=profile,
    )
    assert plan.parts.body_bytes == BODY.encode()
    assert len(plan.parts.evidence) == len(plan.parts.span_proofs) == 2
    for item, proof in zip(plan.parts.evidence, plan.parts.span_proofs, strict=True):
        assert proof.evidence_ref_id == item.evidence_ref_id
        assert proof.span_id == item.source_span_ref_id
        assert proof.slice_sha256 == request.expected_body_sha256
    request.spans.clear()
    request.origin.object_id = "other"
    header.operation_ids.clear()
    assert plan.request.origin.object_id == "doc"
    assert len(plan.request.spans) == 2
    assert plan.parent.operation_ids
    assert repository.get_head(request.space_id).head_revision_id == genesis.published_revision_id


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("space", "parent_space_mismatch"),
        ("revision", "parent_revision_mismatch"),
        ("schema", "graph_schema_not_native"),
        ("domain", "descriptor_snapshot_mismatch"),
        ("profile", "descriptor_snapshot_mismatch"),
        ("label", "artifact_visibility_undeclared"),
        ("span", "span_digest_mismatch"),
        ("body", "body_digest_mismatch"),
        ("duplicate", "allocated_evidence_collision"),
    ],
)
def test_append_refuses_invalid_inputs_before_graph_decode(monkeypatch, fault, reason):
    repo, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)
    parent = repo.get_revision(request.space_id, genesis.published_revision_id).revision
    if fault == "space":
        request.space_id = "wrong"
    elif fault == "revision":
        request.expected_parent_revision_id = "another"
    elif fault == "schema":
        parent.graph_schema = "unsupported"
    elif fault == "domain":
        domain.domain_revision = "changed"
    elif fault == "profile":
        profile.profile_revision = "changed"
    elif fault == "label":
        request.visibility = LabelsAnyVisibility(kind="labels_any", labels=["test:unknown"])
    elif fault == "span":
        request.spans[0].expected_slice_sha256 = "0" * 64
    elif fault == "body":
        request.body_text += "changed"
    elif fault == "duplicate":
        request.spans.append(request.spans[0].model_copy(update={"client_ref": "another"}))
        allocate = admission.allocate_native_source_id

        def collide(**kwargs):
            if kwargs["identity_kind"] == "evidence":
                return "ev:collision"
            return allocate(**kwargs)

        monkeypatch.setattr(admission, "allocate_native_source_id", collide)
    with pytest.raises(NativeTextSourceAdmissionIntegrityError) as error:
        plan_native_source_append(
            parent=parent, request=request, domain_contract=domain, semantic_profile=profile,
        )
    assert error.value.reason == reason


def test_snapshot_publication_decodes_each_graph_once_before_repository_lock(monkeypatch):
    repo, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)
    decode = admission.decode_native_graph_payload
    publish = repo.publish_native_text_source_evidence
    seen = []

    def track(payload, **kwargs):
        seen.append(len(payload["evidence"]))
        return decode(payload, **kwargs)

    def intercept(**kwargs):
        assert seen == [0, 1]
        return publish(**kwargs)

    monkeypatch.setattr(admission, "decode_native_graph_payload", track)
    monkeypatch.setattr(repo, "publish_native_text_source_evidence", intercept)
    publish_native_text_source_evidence(
        repository=repo, request=request, domain_contract=domain, semantic_profile=profile,
    )
    # The locked repository must independently inspect both snapshots.
    assert seen == [0, 1, 0, 1]


@pytest.mark.parametrize("fault", ["evidence", "operation", "other_records"])
def test_snapshot_projection_drift_fails_before_publication(monkeypatch, fault):
    repo, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)
    project = admission._snapshot_command

    def damaged(*args):
        command = project(*args)
        if fault == "evidence":
            command.graph_payload["evidence"][0]["evidence_role"] = "context"
        elif fault == "operation":
            command.operation_ids = ["op:wrong"]
        else:
            command.graph_payload["entities"].append({"entity_id": "ent:wrong"})
        return command

    monkeypatch.setattr(admission, "_snapshot_command", damaged)
    monkeypatch.setattr(
        repo, "publish_native_text_source_evidence",
        lambda **kwargs: pytest.fail("unexpected dispatch"),
    )
    with pytest.raises(NativeTextSourceAdmissionIntegrityError):
        publish_native_text_source_evidence(
            repository=repo, request=request, domain_contract=domain, semantic_profile=profile,
        )
    assert repo.get_head(request.space_id).head_revision_id == genesis.published_revision_id


@pytest.mark.parametrize("change", ["profile", "domain", "visibility"])
def test_replay_with_changed_pins_or_declarations_is_still_a_conflict(change):
    repo, domain, profile, genesis = _initialized()
    request = _request(parent_revision_id=genesis.published_revision_id)

    def publish():
        return publish_native_text_source_evidence(
            repository=repo, request=request, domain_contract=domain, semantic_profile=profile,
        )

    first = publish()
    if change == "domain":
        domain.domain_revision = "different"
    elif change == "profile":
        profile.profile_revision = "different"
    else:
        request.visibility = LabelsAnyVisibility(kind="labels_any", labels=["test:other"])
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        publish()
    assert repo.get_head(request.space_id).head_revision_id == first.published_revision_id
    assert repo.get_native_source_admission_receipt(request.space_id, request.admission_id) == first
