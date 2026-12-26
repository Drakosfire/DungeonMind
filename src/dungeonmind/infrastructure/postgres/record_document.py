"""Authorize a set of existing passages, preserving each publication's original proof."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any

from psycopg import Connection

from ...application.vnext.record_document import DocumentPassageIntent
from ...contracts.vnext.native_source import (
    MAX_NATIVE_TEXT_SPANS,
    NativeSourceAdmissionReceiptV1,
    NativeSourceAdmissionReceiptV2,
)
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase, jsonb
from .record_admission import RecordAdmissionSelection, _verify_selection
from .record_append import _header
from .record_converted_passage import (
    ConvertedExtensionSelection,
    ConvertedPassage,
    _verified_passage,
)
from .record_extension_passage import RecordExtensionLookup, _verified_extension_passage
from .record_head import _registered_header, _retained_metadata
from .vnext_sources import _reject_cross_format_admission

_Check = Callable[[Connection[Any], RecordAdmissionSelection, frozenset[str]], bool]
_Receipt = NativeSourceAdmissionReceiptV1 | NativeSourceAdmissionReceiptV2


@dataclass(frozen=True, slots=True)
class RecordDocumentUse:
    """The host must admit the document and all selected evidence independently."""

    selection: RecordAdmissionSelection
    evidence_ref_ids: frozenset[str]
    authorize: _Check
    authorize_recovery: _Check | None = None

    def prepare(self, database: PostgresDatabase) -> DocumentPassageIntent:
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            intent = self._verify(conn)
            _registered_header(conn, intent.space_id, intent.parent_revision_id)
            return intent

    def _verify(
        self,
        conn: Connection[Any],
        withdrawn: _Receipt | None = None,
        *,
        publication_id: str | None = None,
    ) -> DocumentPassageIntent:
        pin, keys = self.selection, self.evidence_ref_ids
        check = self.authorize if withdrawn is None else self.authorize_recovery
        if (
            type(pin) is not RecordAdmissionSelection
            or type(pin.source_epoch) is not int
            or pin.source_epoch < 1
            or type(keys) is not frozenset
            or not 0 < len(keys) <= MAX_NATIVE_TEXT_SPANS
            or check is None
            or check(conn, pin, keys) is not True
        ):
            raise PermissionError("document passage selection denied")
        _reject_cross_format_admission(
            conn, pin.space_id, pin.admission_id, other_table="knowledge_native_pdf_sources"
        )
        # A later source save may overtake a lost acknowledgement. Only a
        # publication already present at this parent can take this path.
        if publication_id is not None:
            # Existence only. RecordAddCommand checks the exact transition
            # and result before reporting a save or accepting a replay.
            saved = conn.execute(
                """SELECT 1 FROM dungeonmind.knowledge_publication_receipts
                   WHERE space_id=%s AND publication_id=%s AND expected_parent_revision_id=%s
                     AND schema_version='dm_knowledge_publication_receipt_v2'""",
                (pin.space_id, publication_id, pin.revision_id),
            ).fetchone()
            if saved is not None:
                metadata = _retained_metadata(conn, pin.space_id, pin.revision_id)
                if not metadata or metadata[2].source_epoch < pin.source_epoch:
                    raise PermissionError("invalid document replay epoch")
                pin = replace(pin, source_epoch=metadata[2].source_epoch)
        old = withdrawn if isinstance(withdrawn, NativeSourceAdmissionReceiptV1) else None
        new = withdrawn if isinstance(withdrawn, NativeSourceAdmissionReceiptV2) else None
        verified = None if old else _verify_selection(conn, pin, withdrawn_receipt=new)
        root = (
            _verified_passage(conn, pin, withdrawn_receipt=old).receipt
            if verified is None
            else verified[1]
        )
        if withdrawn is not None and root != withdrawn:
            raise PersistenceIntegrityError("document journal differs from admission")
        root_ids = {b.evidence_ref_id for b in root.bindings}
        hashes: dict[str, str] = {}
        for key in keys & root_ids:
            if verified is not None:
                hashes[key] = verified[0].opened["evidence", key][1]
            else:
                original = _verified_passage(
                    conn, replace(pin, evidence_ref_id=key), withdrawn_receipt=old
                )
                hashes[key] = original.intent.evidence_sha256
        for key in keys - root_ids:
            hashes[key] = _extension_hash(conn, pin, key, root, withdrawn)
        parent, _ = _header(conn, pin.space_id, pin.revision_id)
        return DocumentPassageIntent(
            pin.space_id,
            pin.revision_id,
            canonical_sha256(parent.model_dump(mode="json")),
            pin.admission_id,
            canonical_sha256(root.model_dump(mode="json")),
            self.selection.source_epoch,
            canonical_sha256(hashes),
        )


def _extension_hash(
    conn: Connection[Any],
    pin: RecordAdmissionSelection,
    key: str,
    root: _Receipt,
    withdrawn: _Receipt | None,
) -> str:
    # An indexed proof locates the extension. The verifier checks the exact
    # original publication, membership at the requested parent and withdrawal.
    rows = conn.execute(
        """SELECT e.extension_id, p.schema_version
           FROM dungeonmind.knowledge_native_source_extensions e
           JOIN dungeonmind.knowledge_publication_receipts p
             ON p.space_id=e.space_id AND p.publication_id=e.extension_id
           WHERE e.space_id=%s AND e.original_admission_id=%s AND e.source_revision_id=%s
             AND e.receipt_payload->'proofs' @> %s""",
        (pin.space_id, pin.admission_id, pin.source_revision_id, jsonb([{"evidence_ref_id": key}])),
    ).fetchall()
    if len(rows) != 1:
        raise PersistenceIntegrityError("missing or ambiguous document extension")
    extension = rows[0]["extension_id"]
    if rows[0]["schema_version"] == "dm_knowledge_publication_receipt_v1":
        if not isinstance(root, NativeSourceAdmissionReceiptV1):
            raise PersistenceIntegrityError("converted extension requires original admission")
        selected = ConvertedExtensionSelection(
            **asdict(replace(pin, evidence_ref_id=key)), extension_id=extension
        )
        result = _verified_passage(conn, selected, withdrawn_receipt=root if withdrawn else None)
        return result.intent.evidence_sha256
    lookup = RecordExtensionLookup(
        pin.space_id,
        pin.revision_id,
        pin.source_epoch,
        extension,
        key,
        pin.source_artifact_id,
        pin.source_revision_id,
        pin.body_sha256,
    )
    saved = _verified_extension_passage(conn, lookup, withdrawn_receipt=withdrawn)
    if (
        isinstance(saved, ConvertedPassage)
        or saved.receipt != root
        or (saved.extension is None) != (withdrawn is not None)
    ):
        raise PersistenceIntegrityError("extension differs from document")
    return saved.transition.opened["evidence", key][1]
