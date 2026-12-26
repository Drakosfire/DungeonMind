"""Exact parent and selected evidence for a dependent edit on one document."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DocumentPassageIntent:
    space_id: str
    parent_revision_id: str
    parent_envelope_sha256: str
    admission_id: str
    admission_sha256: str
    source_epoch: int
    evidence_sha256: str


@dataclass(frozen=True, slots=True)
class PdfPassageIntent:
    """A set of reviewed regions and any separately admitted text at one parent."""

    space_id: str
    parent_revision_id: str
    parent_envelope_sha256: str
    selection_sha256: str
    source_epoch: int
    evidence_sha256: str
