"""Plan additional spans on an authorized immutable source without a graph payload."""

from dataclasses import dataclass
from hashlib import sha256

from dungeonmind.contracts.vnext.domain import (
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
    SemanticProfileDescriptorV3,
)
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeSourceAdmissionReceiptV2,
    NativeSourceEvidenceExtensionV1,
)
from dungeonmind.domain.canonical import canonical_sha256

from .builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from .materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from .native_source_admission import _descriptor_refs, _fail
from .native_source_extension import (
    ExtensionParts,
    _extension_parts,
    extension_intent,
    snapshot_extension_inputs,
)
from .record_extension_receipt import RecordExtensionProof
from .record_revision import RecordRevision, change_digest


@dataclass(frozen=True, slots=True)
class RecordExtensionPlan:
    request: NativeSourceEvidenceExtensionV1
    proof: RecordExtensionProof
    parts: ExtensionParts
    revision: RecordRevision


def plan_record_extension(
    *,
    parent: KnowledgeRevision | RecordRevision,
    request: NativeSourceEvidenceExtensionV1,
    root: NativeSourceAdmissionReceiptV1 | NativeSourceAdmissionReceiptV2,
    body: bytes,
    source_epoch: int,
    registered_intervals: set[tuple[int, int]],
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
) -> RecordExtensionPlan:
    """The repository supplies the authorized root, verified parent and interval conflicts.

    This plans evidence only. Never discard an accompanying governed contribution.
    The caller must recheck access, epoch, conflicts and parent under the publication locks.
    """
    if type(request) is not NativeSourceEvidenceExtensionV1:
        _fail("extension_requires_evidence_only")
    request, domain_contract, semantic_profile = snapshot_extension_inputs(
        request, domain_contract, semantic_profile
    )
    if (
        parent.space_id != request.space_id
        or parent.revision_id != request.expected_parent_revision_id
        or parent.graph_schema not in {NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA}
    ):
        _fail("extension_parent_mismatch")
    if (parent.domain_contract_ref, parent.semantic_profile_ref) != _descriptor_refs(
        domain_contract, semantic_profile
    ):
        _fail("extension_descriptor_mismatch")
    if (
        root.publication_receipt.space_id != request.space_id
        or root.publication_receipt.publication_id != request.original_admission_id
        or root.source_artifact_id != request.source_artifact_id
        or root.source_revision_id != request.source_revision_id
        or request.extension_id == request.original_admission_id
        or sha256(body).hexdigest() != request.expected_body_sha256
    ):
        _fail("extension_original_admission_mismatch")
    if (
        type(source_epoch) is not int
        or request.expected_source_authority_epoch != source_epoch
        or root.source_authority_epoch > source_epoch
    ):
        _fail("extension_source_epoch_stale")
    parts = _extension_parts(
        request=request,
        domain_contract=domain_contract,
        body=body,
        registered_intervals=registered_intervals,
    )
    opened = {
        ("evidence", item.evidence_ref_id): (None, canonical_sha256(item.model_dump(mode="json")))
        for item in parts.evidence
    }
    root_digest = canonical_sha256(root.model_dump(mode="json"))
    intent = extension_intent(request, domain_contract, semantic_profile)
    proof = RecordExtensionProof(
        space_id=request.space_id,
        extension_id=request.extension_id,
        original_admission_id=request.original_admission_id,
        original_admission_sha256=root_digest,
        intent_sha256=intent,
        source_artifact_id=request.source_artifact_id,
        source_revision_id=request.source_revision_id,
        origin=root.origin.model_copy(deep=True) if root.origin else None,
        body_sha256=request.expected_body_sha256,
        source_authority_epoch=source_epoch + 1,
        bindings=[binding.model_copy(deep=True) for binding in parts.bindings],
        proofs=[item.model_copy(deep=True) for item in parts.proofs],
    )
    revision = RecordRevision(
        space_id=parent.space_id,
        parent_revision_id=parent.revision_id,
        operation_ids=(request.extension_id,),
        created_at=request.created_at,
        graph_schema=parent.graph_schema,
        domain_contract_ref=parent.domain_contract_ref.model_copy(deep=True),
        semantic_profile_ref=parent.semantic_profile_ref.model_copy(deep=True),
        migration_origin_ref=(
            parent.migration_origin_ref.model_copy(deep=True)
            if parent.migration_origin_ref
            else None
        ),
        command_sha256=proof.command_sha256,
        change_sha256=change_digest(opened=opened, closed={}),
        opened=len(opened),
        closed=0,
    )
    return RecordExtensionPlan(request, proof, parts, revision)
