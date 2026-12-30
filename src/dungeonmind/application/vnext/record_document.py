"""Exact parent and selected evidence for a dependent edit across saved documents."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DocumentPassageIntent:
    """Primary admission and proof of all selected text.

    For one admission, admission_sha256 remains its original receipt hash.
    For several, it binds each admission to its receipt and evidence digest.
    evidence_sha256 always covers the full union of selected evidence bodies.
    """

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
