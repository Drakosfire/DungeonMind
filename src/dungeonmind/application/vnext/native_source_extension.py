"""Additional evidence on an immutable source; no source or semantic replacement."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from dungeonmind.contracts.vnext.domain import (
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
    SemanticProfileDescriptorV3,
)
from dungeonmind.contracts.vnext.knowledge import (
    KnowledgeRevision,
    PublishKnowledgeRevisionCommand,
)
from dungeonmind.contracts.vnext.native_source import (
    GovernedNativeSourceEvidenceExtensionReceiptV1,
    GovernedNativeSourceEvidenceExtensionV1,
    GovernedNativeSourceEvidenceExtensionV2,
    NativeContextSupportGrantV1,
    NativeSourceAdmissionReceiptV1,
    NativeSourceEvidenceExtensionReceiptV1,
    NativeSourceEvidenceExtensionV1,
    NativeTextSourceAdmissionBindingV1,
    NativeUtf8SpanProofV1,
)
from dungeonmind.contracts.vnext.prospective import ProspectiveResultBinding
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceipt
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .authority import verify_stored_revision
from .builder import NATIVE_AUDIENCE_GRAPH_SCHEMA, build_parsed_knowledge_revision
from .errors import KnowledgePublicationIdempotencyConflictError, KnowledgeStaleParentRevisionError
from .materialization import (
    NATIVE_VNEXT_GRAPH_SCHEMA,
    GovernedPublicationIdentity,
    decode_native_graph_payload,
    encode_native_graph_payload,
)
from .native_source_access import open_admitted_native_text, open_native_text_source_access_context
from .native_source_admission import (
    _descriptor_refs,
    _fail,
    _metadata_declared,
    _span_slice,
    allocate_native_source_id,
)
from .prospective import _plan_prospective_publication
from .publication import _verify_receipt, get_publication_receipt


@dataclass(frozen=True)
class ExtensionPlan:
    command: PublishKnowledgeRevisionCommand
    root: NativeSourceAdmissionReceiptV1
    proofs: tuple[NativeUtf8SpanProofV1, ...]
    bindings: tuple[NativeTextSourceAdmissionBindingV1, ...]
    intent_sha256: str
    result_bindings: tuple[ProspectiveResultBinding, ...] | None = None


def extension_intent(
    request: NativeSourceEvidenceExtensionV1,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
) -> str:
    return canonical_sha256(
        {
            "request": request.model_dump(mode="json"),
            "domain": domain_contract.model_dump(mode="json"),
            "profile": semantic_profile.model_dump(mode="json"),
        }
    )


def _require_original_ancestor(
    repository: Any,
    space_id: str,
    root_revision: str,
    revision_id: str,
    *,
    verify_envelopes: bool = False,
    read_ancestor_header: Callable[[str, str], KnowledgeRevision | None] | None = None,
) -> None:
    seen = set()
    current = revision_id
    while current != root_revision:
        if current in seen:
            _fail("extension_source_lineage_cycle")
        seen.add(current)
        stored = None
        if read_ancestor_header is None or verify_envelopes:
            stored = repository.get_revision(space_id, current)
            revision = stored.revision if stored is not None else None
            if stored is None and current != revision_id:
                # Permanent deletion can retire an intermediate snapshot.
                # Only its authenticated parent link may survive. The exact
                # parent and support origin still require readable payloads.
                retired = getattr(repository, "get_retired_ancestor_header", None)
                if callable(retired):
                    header = retired(space_id, current)
                    if isinstance(header, KnowledgeRevision):
                        revision = header
        else:
            revision = read_ancestor_header(space_id, current)
        if (
            revision is None
            or revision.space_id != space_id
            or revision.graph_schema not in {
                NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA,
            }
            or revision.revision_id != current
        ):
            _fail("extension_source_lineage_missing")
        if stored is not None and verify_envelopes:
            verify_stored_revision(stored)
        current = revision.parent_revision_id
        if current is None:
            _fail("extension_original_admission_not_ancestor")


def registered_root_intervals(
    request: NativeSourceEvidenceExtensionV1, proofs: Sequence[NativeUtf8SpanProofV1]
) -> set[tuple[int, int]]:
    """Only the exact named root proof may be reused. Never filter later grants."""
    return {
        (proof.start_byte, proof.end_byte)
        for proof in proofs
        if not (
            type(request) is NativeContextSupportGrantV1
            and proof.evidence_ref_id == request.context_evidence_ref_id
        )
    }


def extension_plan(
    *,
    repository: Any,
    request: NativeSourceEvidenceExtensionV1,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
    audience_labels: Sequence[str],
    registered_intervals: set[tuple[int, int]],
    read_ancestor_header: Callable[[str, str], KnowledgeRevision | None] | None = None,
) -> ExtensionPlan | NativeSourceEvidenceExtensionReceiptV1:
    """Called while the owning repository holds its epoch and publication lock."""
    head = repository.get_head(request.space_id)
    if head is None:
        _fail("extension_world_missing")
    root = repository.get_native_source_admission_receipt(
        request.space_id, request.original_admission_id
    )
    if root is None or (root.source_artifact_id, root.source_revision_id) != (
        request.source_artifact_id,
        request.source_revision_id,
    ):
        _fail("extension_original_admission_mismatch")
    context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=head.head_revision_id,
        domain_contract=domain_contract,
        audience_labels=audience_labels,
    )
    target = (
        request.context_evidence_ref_id
        if type(request) is NativeContextSupportGrantV1
        else root.bindings[0].evidence_ref_id
    )
    access = open_admitted_native_text(context, target)
    if access.status != "available" or (
        access.source_artifact_id,
        access.source_revision_id,
        access.body_sha256,
    ) != (request.source_artifact_id, request.source_revision_id, request.expected_body_sha256):
        _fail("extension_source_inaccessible")
    if access.body_text is None:
        _fail("extension_source_body_missing")
    if type(request) is NativeContextSupportGrantV1:
        current = context.parsed.get_evidence(target)
        if current is None or current.evidence_role != "context":
            _fail("context_grant_role_mismatch")
        span = request.spans[0]
        if (access.span_start_byte, access.span_end_byte, access.span_sha256) != (
            span.start_byte, span.end_byte, span.expected_slice_sha256
        ):
            _fail("context_grant_interval_mismatch")
    body = access.body_text.encode("utf-8")
    intent = extension_intent(request, domain_contract, semantic_profile)
    prior = repository.get_native_source_evidence_extension_receipt(
        request.space_id, request.extension_id
    )
    if prior is not None and prior.intent_sha256 != intent:
        raise KnowledgePublicationIdempotencyConflictError(
            space_id=request.space_id, publication_id=request.extension_id
        )
    # Replay is authorized above, but independent of today's parent and epoch.
    if prior is None:
        if head.head_revision_id != request.expected_parent_revision_id:
            raise KnowledgeStaleParentRevisionError(
                space_id=request.space_id,
                expected_parent_revision_id=request.expected_parent_revision_id,
                actual_head_revision_id=head.head_revision_id,
            )
        if context.source_view.epoch != request.expected_source_authority_epoch:
            _fail("extension_source_epoch_stale")
        if repository.get_publication_receipt(request.space_id, request.extension_id) is not None:
            raise KnowledgePublicationIdempotencyConflictError(
                space_id=request.space_id, publication_id=request.extension_id
            )
    if head.head_revision_id != request.expected_parent_revision_id:
        _require_original_ancestor(
            repository, request.space_id, root.published_revision_id, head.head_revision_id
        )
    plan = _reconstruct_extension_plan(
        repository=repository,
        request=request,
        domain_contract=domain_contract,
        semantic_profile=semantic_profile,
        root=root,
        intent=intent,
        body=body,
        registered_intervals=registered_intervals,
        prior=prior,
        # A retry is verifying a recorded outcome, so keep its full-history read.
        read_ancestor_header=read_ancestor_header if prior is None else None,
    )
    if prior is not None:
        if type(request) is NativeContextSupportGrantV1:
            ref = prior.bindings[0].evidence_ref_id
            support = context.parsed.get_evidence(ref)
            if (
                support is None
                or support.evidence_role != "support"
                or open_admitted_native_text(context, ref).status != "available"
            ):
                _fail("context_grant_support_unavailable")
        verify_extension_receipt(repository, prior, plan)
        return prior.model_copy(deep=True)
    return plan


def _reconstruct_extension_plan(
    *,
    repository: Any,
    request: NativeSourceEvidenceExtensionV1,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
    root: NativeSourceAdmissionReceiptV1,
    intent: str,
    body: bytes | None,
    registered_intervals: set[tuple[int, int]],
    prior: NativeSourceEvidenceExtensionReceiptV1 | None,
    verify_envelopes: bool = False,
    read_ancestor_header: Callable[[str, str], KnowledgeRevision | None] | None = None,
) -> ExtensionPlan:
    """Reconstruct immutable intent; only publication revalidates source bytes."""
    parent = repository.get_revision(request.space_id, request.expected_parent_revision_id)
    if parent is None or parent.revision.graph_schema not in {
        NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA,
    }:
        _fail("extension_parent_missing")
    if (parent.revision.space_id, parent.revision.revision_id) != (
        request.space_id,
        request.expected_parent_revision_id,
    ):
        raise PersistenceIntegrityError("extension parent identity drift")
    if verify_envelopes:
        verify_stored_revision(parent)
    _require_original_ancestor(
        repository,
        request.space_id,
        root.published_revision_id,
        request.expected_parent_revision_id,
        verify_envelopes=verify_envelopes,
        read_ancestor_header=read_ancestor_header,
    )
    domain_ref, profile_ref = _descriptor_refs(domain_contract, semantic_profile)
    if (
        parent.revision.domain_contract_ref != domain_ref
        or parent.revision.semantic_profile_ref != profile_ref
    ):
        _fail("extension_descriptor_mismatch")
    content = decode_native_graph_payload(
        parent.graph_payload, graph_schema=parent.revision.graph_schema,
    )
    evidence = {e.evidence_ref_id: e for e in content.evidence}
    if len(evidence) != len(content.evidence):
        _fail("extension_parent_evidence_duplicate")
    if type(request) is NativeContextSupportGrantV1:
        ref = request.context_evidence_ref_id
        original = repository.get_revision(request.space_id, root.published_revision_id)
        if original is None:
            _fail("context_grant_origin_missing")
        verify_stored_revision(original)
        graph = decode_native_graph_payload(
            original.graph_payload, graph_schema=original.revision.graph_schema
        )
        item = evidence.get(ref)
        if (
            item is None
            or item.evidence_role != "context"
            or item not in graph.evidence
            or item.source_revision_id != request.source_revision_id
            or item.source_artifact_id != request.source_artifact_id
            or not any(
                b.evidence_ref_id == ref and b.span_id == item.source_span_ref_id
                for b in root.bindings
            )
        ):
            _fail("context_grant_origin_mismatch")
    proofs, bindings = [], []
    for span in request.spans:
        if prior is None and (span.start_byte, span.end_byte) in registered_intervals:
            _fail("extension_interval_already_registered")
        if body is not None:
            selected = _span_slice(body, span)
            if hashlib.sha256(selected).hexdigest() != span.expected_slice_sha256:
                _fail("extension_slice_digest_mismatch")
        if not _metadata_declared(
            span.domain_metadata, declared=frozenset(domain_contract.source_annotation_schemas)
        ):
            _fail("extension_source_annotation_undeclared")
        ids = {
            kind: allocate_native_source_id(
                space_id=request.space_id,
                admission_id=request.extension_id,
                identity_kind=kind,
                client_ref=span.client_ref,
            )
            for kind in ("span", "evidence")
        }
        if ids["evidence"] in evidence:
            _fail("extension_evidence_identity_collision")
        evidence[ids["evidence"]] = EvidenceRefV3(
            evidence_ref_id=ids["evidence"],
            source_artifact_id=request.source_artifact_id,
            source_revision_id=request.source_revision_id,
            evidence_role=span.evidence_role,
            can_open_source=True,
            can_highlight_span=True,
            source_span_ref_id=ids["span"],
            domain_metadata=span.domain_metadata,
        )
        proofs.append(
            NativeUtf8SpanProofV1(
                span_id=ids["span"],
                source_revision_id=request.source_revision_id,
                evidence_ref_id=ids["evidence"],
                start_byte=span.start_byte,
                end_byte=span.end_byte,
                slice_sha256=span.expected_slice_sha256,
            )
        )
        bindings.append(
            NativeTextSourceAdmissionBindingV1(
                client_ref=span.client_ref, span_id=ids["span"], evidence_ref_id=ids["evidence"]
            )
        )
    command = PublishKnowledgeRevisionCommand(
        space_id=request.space_id,
        parent_revision_id=request.expected_parent_revision_id,
        expected_parent_revision_id=request.expected_parent_revision_id,
        operation_ids=[request.extension_id],
        graph_schema=parent.revision.graph_schema,
        graph_payload=encode_native_graph_payload(
            entities={e.entity_id: e for e in content.entities},
            assertions={a.assertion_id: a for a in content.assertions},
            aliases={a.alias_id: a for a in content.aliases},
            evidence=evidence,
        ),
        domain_contract_ref=domain_ref,
        semantic_profile_ref=profile_ref,
        migration_origin_ref=parent.revision.migration_origin_ref,
        created_at=request.created_at,
    )
    result_bindings = None
    if isinstance(
        request,
        (GovernedNativeSourceEvidenceExtensionV1, GovernedNativeSourceEvidenceExtensionV2),
    ):
        parsed_parent = build_parsed_knowledge_revision(
            revision=parent.revision,
            decoded_content=content,
        )
        _materialization, resolved, command = _plan_prospective_publication(
            parent=parsed_parent,
            prospective_contribution=request.contribution,
            dispositions=request.dispositions,
            publication_id=request.extension_id,
            publication=GovernedPublicationIdentity(
                operation_ids=(request.extension_id,),
                created_at=request.created_at,
                expected_parent_revision_id=request.expected_parent_revision_id,
            ),
            domain_contract=domain_contract,
            semantic_profile=semantic_profile,
            admitted_evidence=tuple(evidence[binding.evidence_ref_id] for binding in bindings),
        )
        result_bindings = resolved.committed_result_bindings
    return ExtensionPlan(command, root, tuple(proofs), tuple(bindings), intent, result_bindings)


def make_extension_receipt(
    plan: ExtensionPlan, epoch: int, publication_receipt: KnowledgePublicationReceipt
) -> NativeSourceEvidenceExtensionReceiptV1:
    receipt = NativeSourceEvidenceExtensionReceiptV1(
        space_id=plan.root.space_id,
        extension_id=publication_receipt.publication_id,
        original_admission_id=plan.root.admission_id,
        original_admission_sha256=canonical_sha256(plan.root.model_dump(mode="json")),
        intent_sha256=plan.intent_sha256,
        source_artifact_id=plan.root.source_artifact_id,
        source_revision_id=plan.root.source_revision_id,
        origin=plan.root.origin,
        source_authority_epoch=epoch,
        bindings=list(plan.bindings),
        proofs=list(plan.proofs),
        publication_receipt=publication_receipt,
    )
    if plan.result_bindings is None:
        return receipt
    return GovernedNativeSourceEvidenceExtensionReceiptV1(
        **receipt.model_dump(),
        result_bindings=list(plan.result_bindings),
    )


def verify_extension_receipt(
    repository: Any, receipt: NativeSourceEvidenceExtensionReceiptV1, plan: ExtensionPlan
) -> None:
    if receipt != make_extension_receipt(
        plan, receipt.source_authority_epoch, receipt.publication_receipt
    ):
        raise PersistenceIntegrityError("extension receipt lineage or proof drift")
    _verify_receipt(
        receipt.publication_receipt,
        plan.command,
        publication_id=receipt.extension_id,
        repository=repository,
    )
    view = repository.open_native_source_view(receipt.space_id)
    if receipt.source_authority_epoch > view.epoch:
        raise PersistenceIntegrityError("extension receipt epoch ahead of source authority")
    for proof in plan.proofs:
        source = view.get_native_text_source(
            source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
            span_id=proof.span_id,
        )
        if (
            source is None
            or source.span_proof != proof
            or source.authority_epoch != receipt.source_authority_epoch
        ):
            raise PersistenceIntegrityError("extension receipt source proof drift")


def snapshot_extension_inputs(
    request: NativeSourceEvidenceExtensionV1,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
) -> tuple[
    NativeSourceEvidenceExtensionV1,
    DomainContractDescriptor,
    SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
]:
    request_snapshot = type(request).model_validate(request.model_dump(mode="json"))
    domain_snapshot = DomainContractDescriptor.model_validate(
        domain_contract.model_dump(mode="json")
    )
    if type(semantic_profile) not in (SemanticProfileDescriptorV2, SemanticProfileDescriptorV3):
        _fail("extension_profile_invalid")
    profile_snapshot = type(semantic_profile).model_validate(
        semantic_profile.model_dump(mode="json")
    )
    return request_snapshot, domain_snapshot, profile_snapshot


def preview_native_source_evidence_extension(
    *,
    repository: Any,
    request: NativeSourceEvidenceExtensionV1,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
    audience_labels: Sequence[str] = (),
) -> tuple[EvidenceRefV3, ...]:
    """Validate candidate evidence at a pin without reserving it.

    Publication revalidates under the repository locks, including registered
    intervals and the source authority epoch.
    """
    if type(request) is not NativeSourceEvidenceExtensionV1:
        _fail("extension_preview_requires_evidence_only")
    request, domain, profile = snapshot_extension_inputs(request, domain_contract, semantic_profile)
    plan = extension_plan(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
        audience_labels=tuple(audience_labels),
        registered_intervals=set(),
    )
    if isinstance(plan, NativeSourceEvidenceExtensionReceiptV1):
        _fail("extension_preview_already_published")
    evidence = {
        item.evidence_ref_id: item
        for item in decode_native_graph_payload(
            plan.command.graph_payload, graph_schema=plan.command.graph_schema,
        ).evidence
    }
    return tuple(evidence[binding.evidence_ref_id] for binding in plan.bindings)


def publish_native_source_evidence_extension(
    *,
    repository: Any,
    request: NativeSourceEvidenceExtensionV1,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
    audience_labels: Sequence[str] = (),
) -> NativeSourceEvidenceExtensionReceiptV1:
    """Trusted host supplies its current audience; repository atomically owns all validation."""
    request, domain, profile = snapshot_extension_inputs(request, domain_contract, semantic_profile)
    return repository.publish_native_source_evidence_extension(
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
        audience_labels=tuple(audience_labels),
    )


def _recover_native_source_evidence_extension(
    *,
    repository: Any,
    request: NativeSourceEvidenceExtensionV1,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
) -> NativeSourceEvidenceExtensionReceiptV1 | None:
    """Verify an exact committed outcome without source access or writes.

    The trusted host must authorize current principal/World ownership before
    calling. This privileged receipt capability grants no source-reading rights.
    It verifies retained committed metadata, not fresh source byte boundaries.
    Absence is an observation, never permission to retry a publication here.
    """
    request, domain, profile = snapshot_extension_inputs(request, domain_contract, semantic_profile)
    receipt = repository.get_native_source_evidence_extension_receipt(
        request.space_id, request.extension_id
    )
    publication = get_publication_receipt(
        request.space_id, request.extension_id, repository=repository
    )
    if receipt is None:
        if publication is None:
            return None
        # An atomic commit may have completed between the two observations.
        receipt = repository.get_native_source_evidence_extension_receipt(
            request.space_id, request.extension_id
        )
        if receipt is None:
            raise PersistenceIntegrityError("publication missing extension receipt")
    intent = extension_intent(request, domain, profile)
    if receipt.intent_sha256 != intent:
        raise KnowledgePublicationIdempotencyConflictError(
            space_id=request.space_id, publication_id=request.extension_id
        )
    if receipt.source_authority_epoch != request.expected_source_authority_epoch + 1:
        raise PersistenceIntegrityError("extension committed source epoch drift")
    if publication is None or publication != receipt.publication_receipt:
        raise PersistenceIntegrityError("extension publication receipt drift")
    root = repository.get_native_source_admission_receipt(
        request.space_id, request.original_admission_id
    )
    if root is None or (
        root.space_id,
        root.admission_id,
        root.source_artifact_id,
        root.source_revision_id,
    ) != (
        request.space_id,
        request.original_admission_id,
        request.source_artifact_id,
        request.source_revision_id,
    ):
        raise PersistenceIntegrityError("extension original admission missing or mismatched")
    original = get_publication_receipt(request.space_id, root.admission_id, repository=repository)
    if original is None or original != root.publication_receipt:
        raise PersistenceIntegrityError("extension original publication drift")
    for revision_id in (root.published_revision_id, publication.published_revision_id):
        stored = repository.get_revision(request.space_id, revision_id)
        if stored is None or (stored.revision.space_id, stored.revision.revision_id) != (
            request.space_id,
            revision_id,
        ):
            raise PersistenceIntegrityError("extension immutable revision missing or mismatched")
        verify_stored_revision(stored)
    try:
        plan = _reconstruct_extension_plan(
            repository=repository,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
            root=root,
            intent=intent,
            body=None,
            registered_intervals=set(),
            prior=receipt,
            verify_envelopes=True,
        )
    except KnowledgePublicationIdempotencyConflictError:
        raise
    except PersistenceIntegrityError:
        raise
    except Exception as exc:
        raise PersistenceIntegrityError("extension immutable reconstruction failed") from exc
    if receipt != make_extension_receipt(plan, receipt.source_authority_epoch, publication):
        raise PersistenceIntegrityError("extension immutable proof or result mapping drift")
    _verify_receipt(
        publication, plan.command, publication_id=request.extension_id, repository=repository
    )
    return receipt.model_copy(deep=True)


def recover_native_source_evidence_extension(
    *,
    repository: Any,
    request: NativeSourceEvidenceExtensionV1,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
) -> NativeSourceEvidenceExtensionReceiptV1 | None:
    """Recover verified committed metadata; host authorizes ownership before IO.

    No source views, source bytes, current head, writes or retries are opened.
    This verifies the committed result, not fresh citation/source availability.
    """
    # Validate caller inputs separately from malformed persisted model data.
    request, domain, profile = snapshot_extension_inputs(request, domain_contract, semantic_profile)
    try:
        return _recover_native_source_evidence_extension(
            repository=repository, request=request, domain_contract=domain, semantic_profile=profile
        )
    except ValidationError as exc:
        raise PersistenceIntegrityError("extension persisted metadata invalid") from exc
