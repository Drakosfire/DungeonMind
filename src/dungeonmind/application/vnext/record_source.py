"""Verify an exact native admission before reusing its evidence in another change."""

from collections.abc import Callable, Sequence

from dungeonmind.contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV2,
    NativeTextSourceAdmissionBindingV1,
    NativeTextSourceAdmissionV1,
    NativeTextSourceOriginV1,
    NativeUtf8SpanProofV1,
)
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceiptV2
from dungeonmind.contracts.vnext.source import SourceArtifactV3, SourceRevisionV2
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .native_source_admission import (
    NativeSourceWriteParts,
    build_native_source_write_parts,
    source_record_command_sha256,
)
from .record_publication import RecordPublicationIntent
from .record_revision import RecordRevision, RecordVersions, change_digest


def source_companion(
    *,
    request: NativeTextSourceAdmissionV1,
    publication: KnowledgePublicationReceiptV2,
    epoch: int,
) -> tuple[NativeSourceAdmissionReceiptV2, NativeSourceWriteParts]:
    """Derive bindings from the original request, never from the stored span index."""
    parts = build_native_source_write_parts(request=request)
    opened = {
        ("evidence", item.evidence_ref_id): (None, canonical_sha256(item.model_dump(mode="json")))
        for item in parts.evidence
    }
    if (
        publication.change_sha256 != change_digest(opened=opened, closed={})
        or publication.space_id != request.space_id
        or publication.publication_id != request.admission_id
        or publication.expected_parent_revision_id != request.expected_parent_revision_id
        or publication.command_sha256 != source_record_command_sha256(request, parts)
    ):
        raise PersistenceIntegrityError("source publication request mismatch")
    companion = NativeSourceAdmissionReceiptV2(
        schema_version="dm_native_source_admission_receipt_v2",
        publication_receipt=publication.model_copy(deep=True),
        source_authority_epoch=epoch,
        source_artifact_id=parts.artifact.source_artifact_id,
        source_revision_id=parts.revision.source_revision_id,
        origin=request.origin.model_copy(deep=True) if request.origin else None,
        bindings=[
            NativeTextSourceAdmissionBindingV1(
                client_ref=span.client_ref,
                span_id=proof.span_id,
                evidence_ref_id=proof.evidence_ref_id,
            )
            for span, proof in zip(request.spans, parts.span_proofs, strict=True)
        ],
    )
    return companion, parts


def verify_record_source(
    *,
    intent: RecordPublicationIntent,
    request: NativeTextSourceAdmissionV1,
    publication: KnowledgePublicationReceiptV2,
    revision: RecordRevision,
    read_change: Callable[[int, int], tuple[RecordVersions, RecordVersions]],
    companion: NativeSourceAdmissionReceiptV2,
    artifact: SourceArtifactV3,
    source_revision: SourceRevisionV2,
    origin: NativeTextSourceOriginV1 | None,
    body: bytes,
    proofs: Sequence[NativeUtf8SpanProofV1],
    admission_epoch: int,
    current_epoch: int,
    withdrawn: set[tuple[str, str]],
) -> NativeSourceAdmissionReceiptV2 | None:
    """Verify history first. A withdrawn source supplies no reusable bindings.

    The repository authenticates the row fingerprint, mirrored span index and
    publication event in the same snapshot as these reads. Current scope and
    visibility still apply before disclosing or consuming the returned IDs.
    """
    intent.verify(receipt=publication, revision=revision, read_change=read_change)
    if not 1 <= admission_epoch <= current_epoch:
        raise PersistenceIntegrityError("source admission epoch mismatch")
    expected, parts = source_companion(
        request=request, publication=publication, epoch=admission_epoch
    )
    if canonical_json(companion.model_dump(mode="json")) != canonical_json(
        expected.model_dump(mode="json")
    ):
        raise PersistenceIntegrityError("source admission companion mismatch")
    if (
        body != parts.body_bytes
        or origin != request.origin
        or canonical_json(artifact.model_dump(mode="json"))
        != canonical_json(parts.artifact.model_dump(mode="json"))
        or canonical_json(source_revision.model_dump(mode="json"))
        != canonical_json(parts.revision.model_dump(mode="json"))
        or tuple(proofs) != parts.span_proofs
    ):
        raise PersistenceIntegrityError("source admission proof mismatch")
    if (expected.source_artifact_id, expected.source_revision_id) in withdrawn:
        return None
    return expected
