"""Pins for one original text admission used by a later record edit."""

from dataclasses import dataclass

from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeSourceEvidenceExtensionReceiptV1,
)
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.canonical import canonical_sha256

from .record_revision import RecordRevision


@dataclass(frozen=True, slots=True)
class ConvertedPassageIntent:
    """Selection identity only. No new source publication or inferred revision address."""

    space_id: str
    publication_id: str
    parent_revision_id: str
    parent_envelope_sha256: str
    admission_sha256: str
    evidence_ref_id: str
    evidence_sha256: str
    source_epoch: int

    @staticmethod
    def from_selection(
        parent: KnowledgeRevision | RecordRevision,
        receipt: NativeSourceAdmissionReceiptV1,
        evidence: EvidenceRefV3,
        epoch: int,
        *,
        extension: NativeSourceEvidenceExtensionReceiptV1 | None = None,
    ) -> "ConvertedPassageIntent":
        if not isinstance(receipt, NativeSourceAdmissionReceiptV1) or type(epoch) is not int:
            raise ValueError("invalid original passage")
        digest = canonical_sha256(receipt.model_dump(mode="json"))
        if extension is not None and (
            extension.original_admission_id != receipt.admission_id
            or extension.original_admission_sha256 != digest
            or extension.space_id != receipt.space_id
            or extension.source_artifact_id != receipt.source_artifact_id
            or extension.source_revision_id != receipt.source_revision_id
            or extension.origin != receipt.origin
            or not receipt.source_authority_epoch < extension.source_authority_epoch <= epoch
        ):
            raise ValueError("extension differs from original admission")
        bindings = receipt.bindings if extension is None else extension.bindings
        if (
            parent.space_id != receipt.space_id
            or evidence.source_artifact_id != receipt.source_artifact_id
            or evidence.source_revision_id != receipt.source_revision_id
            or epoch < receipt.source_authority_epoch
            or [b.span_id for b in bindings if b.evidence_ref_id == evidence.evidence_ref_id]
            != [evidence.source_span_ref_id]
        ):
            raise ValueError("converted source selection differs")
        fields = (
            parent.space_id,
            receipt.admission_id,
            parent.revision_id,
            canonical_sha256(parent.model_dump(mode="json")),
            digest,
            evidence.evidence_ref_id,
            canonical_sha256(evidence.model_dump(mode="json")),
            epoch,
        )

        if extension is None:
            return ConvertedPassageIntent(*fields)
        return ConvertedExtensionIntent(
            *fields, extension.extension_id, canonical_sha256(extension.model_dump(mode="json"))
        )


@dataclass(frozen=True, slots=True)
class ConvertedExtensionIntent(ConvertedPassageIntent):
    """publication_id names the original admission. The extension owns the selected span."""

    extension_id: str
    extension_sha256: str
