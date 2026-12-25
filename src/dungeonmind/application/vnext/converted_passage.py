"""Pins for one original text admission used by a later record edit."""

from dataclasses import dataclass

from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.native_source import NativeSourceAdmissionReceiptV1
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

    @classmethod
    def from_selection(
        cls,
        parent: KnowledgeRevision | RecordRevision,
        receipt: NativeSourceAdmissionReceiptV1,
        evidence: EvidenceRefV3,
        epoch: int,
    ) -> "ConvertedPassageIntent":
        if (
            not isinstance(receipt, NativeSourceAdmissionReceiptV1)
            or parent.space_id != receipt.space_id
            or evidence.source_artifact_id != receipt.source_artifact_id
            or evidence.source_revision_id != receipt.source_revision_id
            or type(epoch) is not int
            or epoch < receipt.source_authority_epoch
            or [
                b.span_id for b in receipt.bindings if b.evidence_ref_id == evidence.evidence_ref_id
            ]
            != [evidence.source_span_ref_id]
        ):
            raise ValueError("converted source selection differs")
        return cls(
            parent.space_id,
            receipt.admission_id,
            parent.revision_id,
            canonical_sha256(parent.model_dump(mode="json")),
            canonical_sha256(receipt.model_dump(mode="json")),
            evidence.evidence_ref_id,
            canonical_sha256(evidence.model_dump(mode="json")),
            epoch,
        )
