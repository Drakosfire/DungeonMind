"""Internal companion for a native text extension on a record revision."""

from collections.abc import Sequence
from hashlib import sha256
from typing import Literal

from pydantic import Field, model_validator

from dungeonmind.contracts.base import DungeonMindModel
from dungeonmind.contracts.vnext.common import NonBlankId, Sha256Hex
from dungeonmind.contracts.vnext.native_source import (
    MAX_NATIVE_TEXT_SPANS,
    NativeSourceAdmissionReceiptV1,
    NativeSourceAdmissionReceiptV2,
    NativeTextSourceAdmissionBindingV1,
    NativeTextSourceOriginV1,
    NativeUtf8SpanProofV1,
)
from dungeonmind.contracts.vnext.prospective import ProspectiveResultBinding
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceiptV2
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .native_source_admission import allocate_native_source_id
from .record_publication import RecordPublicationIntent
from .record_revision import RecordRevision, RecordVersions


class RecordExtensionProof(DungeonMindModel):
    """Fields bound into the prepared command before the child address exists."""

    space_id: NonBlankId
    extension_id: NonBlankId
    original_admission_id: NonBlankId
    original_admission_sha256: Sha256Hex
    intent_sha256: Sha256Hex
    source_artifact_id: NonBlankId
    source_revision_id: NonBlankId
    origin: NativeTextSourceOriginV1 | None
    body_sha256: Sha256Hex
    source_authority_epoch: int = Field(ge=2, strict=True)
    bindings: list[NativeTextSourceAdmissionBindingV1] = Field(
        min_length=1, max_length=MAX_NATIVE_TEXT_SPANS
    )
    proofs: list[NativeUtf8SpanProofV1] = Field(min_length=1, max_length=MAX_NATIVE_TEXT_SPANS)

    @model_validator(mode="after")
    def _check_spans(self) -> "RecordExtensionProof":
        if (
            self.extension_id == self.original_admission_id
            or len({b.client_ref for b in self.bindings}) != len(self.bindings)
            or len({(p.start_byte, p.end_byte) for p in self.proofs}) != len(self.proofs)
        ):
            raise ValueError("duplicate extension identity or interval")
        for binding, proof in zip(self.bindings, self.proofs, strict=True):
            if (
                proof.source_revision_id != self.source_revision_id
                or proof.span_id != binding.span_id
                or proof.evidence_ref_id != binding.evidence_ref_id
                or binding.span_id
                != allocate_native_source_id(
                    space_id=self.space_id,
                    admission_id=self.extension_id,
                    identity_kind="span",
                    client_ref=binding.client_ref,
                )
                or binding.evidence_ref_id
                != allocate_native_source_id(
                    space_id=self.space_id,
                    admission_id=self.extension_id,
                    identity_kind="evidence",
                    client_ref=binding.client_ref,
                )
            ):
                raise ValueError("extension span binding mismatch")
        return self

    @property
    def command_sha256(self) -> str:
        # The receipt adds the child address. Only the prior proof enters the command.
        model = (
            GovernedExtensionProof
            if isinstance(self, GovernedExtensionProof)
            else RecordExtensionProof
        )
        return canonical_sha256(
            {
                "schema": "dm_record_extension_command_v1",
                "proof": self.model_dump(mode="json", include=set(model.model_fields)),
            }
        )


class GovernedExtensionProof(RecordExtensionProof):
    result_bindings: list[ProspectiveResultBinding] = Field(min_length=1)


class RecordExtensionReceipt(RecordExtensionProof):
    schema_version: Literal["dm_native_source_evidence_extension_receipt_v2"]
    publication_receipt: KnowledgePublicationReceiptV2

    @model_validator(mode="after")
    def _check_publication(self) -> "RecordExtensionReceipt":
        publication = self.publication_receipt
        if (
            publication.space_id != self.space_id
            or publication.publication_id != self.extension_id
            or publication.command_sha256 != self.command_sha256
        ):
            raise ValueError("extension publication identity mismatch")
        return self


class GovernedExtensionReceipt(GovernedExtensionProof, RecordExtensionReceipt):
    """The same source proof plus the exact allocations from this child."""


def parse_extension_receipt(payload: dict) -> RecordExtensionReceipt:
    model = GovernedExtensionReceipt if "result_bindings" in payload else RecordExtensionReceipt
    return model.model_validate(payload)


def verify_record_extension(
    *,
    intent: RecordPublicationIntent,
    revision: RecordRevision,
    publication: KnowledgePublicationReceiptV2,
    companion: RecordExtensionReceipt,
    root: NativeSourceAdmissionReceiptV1 | NativeSourceAdmissionReceiptV2,
    body: bytes,
    evidence: Sequence[EvidenceRefV3],
    current_epoch: int,
    withdrawn: bool,
    graph_rows: RecordVersions | None = None,
) -> RecordExtensionReceipt | None:
    """Verify even withdrawn history. The caller authenticates the event and root first."""
    try:
        receipt = parse_extension_receipt(companion.model_dump(mode="json"))
    except (ValueError, TypeError) as exc:
        raise PersistenceIntegrityError("invalid extension receipt") from exc
    if (
        receipt.publication_receipt != publication
        or revision.operation_ids != (receipt.extension_id,)
        or root.publication_receipt.space_id != receipt.space_id
        or root.publication_receipt.publication_id != receipt.original_admission_id
        or canonical_sha256(root.model_dump(mode="json")) != receipt.original_admission_sha256
        or root.source_artifact_id != receipt.source_artifact_id
        or root.source_revision_id != receipt.source_revision_id
        or root.origin != receipt.origin
        or type(withdrawn) is not bool
        or type(current_epoch) is not int
        or not root.source_authority_epoch < receipt.source_authority_epoch <= current_epoch
        or sha256(body).hexdigest() != receipt.body_sha256
    ):
        raise PersistenceIntegrityError("record extension lineage mismatch")
    rows = {e.evidence_ref_id: e for e in evidence}
    if len(rows) != len(evidence) or set(rows) != {p.evidence_ref_id for p in receipt.proofs}:
        raise PersistenceIntegrityError("record extension evidence set mismatch")
    for proof in receipt.proofs:
        item = rows[proof.evidence_ref_id]
        selected = body[proof.start_byte : proof.end_byte]
        try:
            selected.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PersistenceIntegrityError("invalid extension byte interval") from exc
        if (
            item.source_artifact_id != receipt.source_artifact_id
            or item.source_revision_id != receipt.source_revision_id
            or item.source_span_ref_id != proof.span_id
            or not item.can_open_source
            or not item.can_highlight_span
            or proof.end_byte > len(body)
            or sha256(selected).hexdigest() != proof.slice_sha256
        ):
            raise PersistenceIntegrityError("record extension evidence mismatch")
    bindings = receipt.result_bindings if isinstance(receipt, GovernedExtensionReceipt) else []
    created = graph_rows or {}
    keys = {
        ("entities" if b.result_kind == "entity" else "assertions", b.durable_id) for b in bindings
    }
    if len(keys) != len(bindings) or keys != created.keys():
        raise PersistenceIntegrityError("extension allocation mismatch")
    opened: dict[tuple[str, str], tuple[int | None, str]] = {
        ("evidence", key): (None, canonical_sha256(item.model_dump(mode="json")))
        for key, item in rows.items()
    }
    opened.update(created)
    intent.verify(receipt=publication, revision=revision, read_change=lambda *_: (opened, {}))
    return None if withdrawn else receipt
