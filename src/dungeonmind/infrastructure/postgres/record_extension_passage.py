"""Bind a selected passage to the original admission and its exact extension."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.record_extension_receipt import RecordExtensionReceipt
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeSourceAdmissionReceiptV2,
)
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_admission import RecordAdmissionSelection, _VerifiedAdmission, _verify_selection
from .record_append import RecordTransition, _header, _verify_transition
from .record_converted_passage import (
    ConvertedExtensionSelection,
    ConvertedPassage,
    _verified_passage,
)
from .record_head import RecordHead, _retained_metadata
from .record_source_audit import _audit_extension
from .vnext_sources import _reject_cross_format_admission


@dataclass(frozen=True, slots=True)
class RecordExtensionLookup:
    """Caller-approved source identity and evidence at one retained revision."""

    space_id: str
    revision_id: str
    source_epoch: int
    extension_id: str
    evidence_ref_id: str
    source_artifact_id: str
    source_revision_id: str
    body_sha256: str

    def _root(self, admission_id: str, evidence_ref_id: str) -> RecordAdmissionSelection:
        return RecordAdmissionSelection(
            self.space_id,
            self.revision_id,
            self.source_epoch,
            admission_id,
            evidence_ref_id,
            self.source_artifact_id,
            self.source_revision_id,
            self.body_sha256,
        )


@dataclass(frozen=True, slots=True)
class RecordExtensionPassage:
    """The publication intent names the extension. The receipt names the original source."""

    intent: RecordPublicationIntent
    receipt: NativeSourceAdmissionReceiptV1 | NativeSourceAdmissionReceiptV2
    extension: RecordExtensionReceipt


def read_record_extension_passage(
    database: PostgresDatabase,
    *,
    selection: RecordExtensionLookup,
    authorize: Callable[[Connection[Any], RecordExtensionLookup], bool],
) -> RecordExtensionPassage | ConvertedPassage:
    """Verify provenance after independent admission of the exact selected evidence.

    The caller must apply its source projection and audience rules. No edit
    authority or entitlement to sibling passages is inferred from these receipts.
    """
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, selection) is not True:
            raise PermissionError("extension passage access denied")
        result = _verified_extension_passage(conn, selection)
        if isinstance(result, ConvertedPassage):
            return result
        if result.extension is None:
            raise PermissionError("extension passage withdrawn")
        return RecordExtensionPassage(result.intent, result.receipt, result.extension)


@dataclass(frozen=True, slots=True)
class _VerifiedExtension:
    intent: RecordPublicationIntent
    transition: RecordTransition
    receipt: NativeSourceAdmissionReceiptV1 | NativeSourceAdmissionReceiptV2
    extension: RecordExtensionReceipt | None


@dataclass(frozen=True, slots=True)
class RecordExtensionUse:
    """Reference only the reviewed evidence. Cannot publish an admission or extension."""

    selection: RecordExtensionLookup
    authorize: Callable[[Connection[Any], RecordExtensionLookup], bool]
    authorize_recovery: Callable[[Connection[Any], RecordExtensionLookup], bool] | None = None

    def _transition(
        self,
        conn: Connection[Any],
        space_id: str,
        parent_revision_id: str,
        intent: RecordPublicationIntent,
        *,
        withdrawn_receipt: NativeSourceAdmissionReceiptV1
        | NativeSourceAdmissionReceiptV2
        | None = None,
    ) -> RecordTransition:
        pin = self.selection
        if (
            pin.space_id != space_id
            or pin.revision_id != parent_revision_id
            or pin.extension_id != intent.publication_id
            or intent.space_id != space_id
        ):
            raise PersistenceIntegrityError("extension differs from dependent edit")
        check = self.authorize if withdrawn_receipt is None else self.authorize_recovery
        if check is None or check(conn, pin) is not True:
            raise PermissionError("extension passage use denied")
        result = _verified_extension_passage(conn, pin, withdrawn_receipt=withdrawn_receipt)
        if not isinstance(result, _VerifiedExtension) or result.intent != intent:
            raise PersistenceIntegrityError("extension differs from reviewed publication")
        if (result.extension is None) != (withdrawn_receipt is not None):
            raise PermissionError("extension passage availability changed")
        return result.transition


def _verified_extension_passage(
    conn: Connection[Any],
    pin: RecordExtensionLookup,
    *,
    withdrawn_receipt: NativeSourceAdmissionReceiptV1
    | NativeSourceAdmissionReceiptV2
    | None = None,
    verified_root: _VerifiedAdmission | None = None,
    additional_evidence_ref_ids: frozenset[str] = frozenset(),
    retained_context: tuple[int, RecordHead] | None = None,
) -> _VerifiedExtension | ConvertedPassage:
    """Resolve one extension for evidence already authorized in this transaction."""
    space = pin.space_id
    if retained_context is None:
        selected = _retained_metadata(conn, space, pin.revision_id)
        if selected is None:
            raise PersistenceIntegrityError("extension passage requires record storage")
        _, at, metadata = selected
    else:
        at, metadata = retained_context
        if (metadata.space_id, metadata.revision_id) != (space, pin.revision_id):
            raise PersistenceIntegrityError("retained context differs from extension selection")
    if (
        type(pin.source_epoch) is not int
        or pin.source_epoch > metadata.source_epoch
        or (withdrawn_receipt is None and pin.source_epoch != metadata.source_epoch)
    ):
        raise PermissionError("extension passage authority changed")
    # The lookup supplies no original admission ID. These joins only locate
    # candidates. Verify both publications independently before returning them.
    row = conn.execute(
        """SELECT e.*, p.published_revision_id,
                  a.receipt_payload->'bindings'->0->>'evidence_ref_id' AS original_evidence
           FROM dungeonmind.knowledge_native_source_extensions e
           JOIN dungeonmind.knowledge_publication_receipts p
             ON p.space_id=e.space_id AND p.publication_id=e.extension_id
           JOIN dungeonmind.knowledge_native_source_admissions a
             ON a.space_id=e.space_id AND a.admission_id=e.original_admission_id
           WHERE e.space_id=%s AND e.extension_id=%s""",
        (space, pin.extension_id),
    ).fetchone()
    if row is None or not row["original_evidence"]:
        raise PersistenceIntegrityError("missing extension passage introduction")
    child, introduced = _header(conn, space, row["published_revision_id"])
    if introduced > at:
        raise PersistenceIntegrityError("extension outside selected history")
    admission_id = row["original_admission_id"]
    if not isinstance(child, RecordRevision):
        if additional_evidence_ref_ids:
            raise PersistenceIntegrityError(
                "converted extensions require individual passage proofs"
            )
        if withdrawn_receipt is not None:
            raise PersistenceIntegrityError("converted extension requires its original proof")
        legacy = ConvertedExtensionSelection(
            space,
            pin.revision_id,
            pin.source_epoch,
            admission_id,
            pin.evidence_ref_id,
            pin.source_artifact_id,
            pin.source_revision_id,
            pin.body_sha256,
            pin.extension_id,
        )
        return _verified_passage(conn, legacy)

    _reject_cross_format_admission(
        conn, space, admission_id, other_table="knowledge_native_pdf_sources"
    )
    original = pin._root(admission_id, row["original_evidence"])
    # The original admission verifier checks the journal, source bytes and
    # withdrawal independently of the extension. Recovery grants no bindings.
    verified = None
    if isinstance(withdrawn_receipt, NativeSourceAdmissionReceiptV1):
        receipt = _verified_passage(conn, original, withdrawn_receipt=withdrawn_receipt).receipt
    else:
        if (
            verified_root is not None
            and verified_root.selection == original
            and withdrawn_receipt
            == (verified_root.receipt if verified_root.source.receipt is None else None)
        ):
            verified = verified_root
        else:
            verified = _verify_selection(
                conn, original, withdrawn_receipt=withdrawn_receipt, retained_context=(at, metadata)
            )
        if verified is None and withdrawn_receipt is not None:
            raise PersistenceIntegrityError("wrong extension admission journal")
        receipt = (
            _verified_passage(conn, original).receipt if verified is None else verified.receipt
        )
    intent = RecordPublicationIntent.from_plan(pin.extension_id, child)
    transition = _verify_transition(conn, intent, verified_header=(child, introduced))
    if transition is None or transition.revision != child:
        raise PersistenceIntegrityError("inconsistent extension publication")
    extension = _audit_extension(conn, intent, transition, introduced, row, verified_root=verified)
    # The audit binds the stored epoch and all opened evidence even when
    # withdrawal suppresses the companion. Only the transition is usable then.
    keys = additional_evidence_ref_ids | {pin.evidence_ref_id}
    if row["source_authority_epoch"] > pin.source_epoch or any(
        ("evidence", key) not in transition.opened for key in keys
    ):
        raise PersistenceIntegrityError("extension evidence absent at selected revision")
    visible = conn.execute(
        """SELECT record_id FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='evidence' AND record_id=ANY(%s) AND start_at=%s
             AND (end_at IS NULL OR end_at>%s)""",
        (space, sorted(keys), introduced, at),
    )
    if {item["record_id"] for item in visible} != keys:
        raise PersistenceIntegrityError("extension evidence absent at selected revision")
    return _VerifiedExtension(intent, transition, receipt, extension)
