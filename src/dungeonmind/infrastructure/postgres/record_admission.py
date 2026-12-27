"""Verify an already admitted text source at one retained record revision."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.native_source import NativeSourceAdmissionReceiptV2
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import RecordTransition, _header, _verify_transition
from .record_head import RecordHead, _retained_metadata
from .record_source import (
    _load_source_companion,
    _VerifiedSourceCompanion,
    _verify_source_companion,
)
from .vnext_sources import _reject_cross_format_admission


@dataclass(frozen=True, slots=True)
class RecordAdmissionSelection:
    """Host-approved source identity and seed evidence, independent of stored receipts."""

    space_id: str
    revision_id: str
    source_epoch: int
    admission_id: str
    evidence_ref_id: str
    source_artifact_id: str
    source_revision_id: str
    body_sha256: str


def read_record_admission_if_active(
    database: PostgresDatabase,
    *,
    selection: RecordAdmissionSelection,
    authorize: Callable[[Connection[Any], RecordAdmissionSelection], bool],
) -> NativeSourceAdmissionReceiptV2 | None:
    """Reopen provenance only. The caller must admit the source and each span it uses.

    None delegates a snapshot or converted v1 admission to its original verifier.
    Missing, stale, withdrawn or invalid record admissions never delegate.
    """
    pin = selection
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, pin) is not True:
            raise PermissionError("record source inspection denied")
        verified = _verify_selection(conn, pin)
        return None if verified is None else verified.receipt


@dataclass(frozen=True, slots=True)
class RecordAdmissionUse:
    """Reference one existing passage. No text, admission command or dispatch authority."""

    selection: RecordAdmissionSelection
    authorize: Callable[[Connection[Any], RecordAdmissionSelection], bool]
    authorize_recovery: Callable[[Connection[Any], RecordAdmissionSelection], bool] | None = None

    def _transition(
        self,
        conn: Connection[Any],
        space_id: str,
        parent_revision_id: str,
        intent: RecordPublicationIntent,
        *,
        withdrawn_receipt: NativeSourceAdmissionReceiptV2 | None = None,
    ) -> RecordTransition:
        pin = self.selection
        if (
            pin.space_id != space_id
            or pin.revision_id != parent_revision_id
            or intent.space_id != space_id
            or intent.publication_id != pin.admission_id
        ):
            raise PersistenceIntegrityError("passage differs from dependent edit")
        check = self.authorize if withdrawn_receipt is None else self.authorize_recovery
        if check is None or check(conn, pin) is not True:
            raise PermissionError("record passage use denied")
        _reject_cross_format_admission(
            conn, space_id, pin.admission_id, other_table="knowledge_native_pdf_sources"
        )
        verified = _verify_selection(conn, pin, withdrawn_receipt=withdrawn_receipt)
        if verified is None:
            raise PersistenceIntegrityError("dependent edit requires a record admission")
        transition = verified.transition
        if RecordPublicationIntent.from_plan(pin.admission_id, transition.revision) != intent:
            raise PersistenceIntegrityError("passage differs from reviewed source intent")
        return transition


@dataclass(frozen=True, slots=True)
class _VerifiedAdmission:
    selection: RecordAdmissionSelection
    transition: RecordTransition
    receipt: NativeSourceAdmissionReceiptV2
    source: _VerifiedSourceCompanion


def _verify_selection(
    conn: Connection[Any],
    pin: RecordAdmissionSelection,
    *,
    withdrawn_receipt: NativeSourceAdmissionReceiptV2 | None = None,
    retained_context: tuple[int, RecordHead] | None = None,
) -> _VerifiedAdmission | None:
    """Verify after authorization, reusing context only within the same transaction."""
    space = pin.space_id
    if retained_context is None:
        selected = _retained_metadata(conn, space, pin.revision_id)
        if selected is None:
            return None
        _, at, metadata = selected
    else:
        at, metadata = retained_context
        if (metadata.space_id, metadata.revision_id) != (space, pin.revision_id):
            raise PersistenceIntegrityError("retained context differs from admission selection")
    if (
        type(pin.source_epoch) is not int
        or pin.source_epoch > metadata.source_epoch
        or (withdrawn_receipt is None and pin.source_epoch != metadata.source_epoch)
    ):
        raise PermissionError("record source authority changed")
    row = _load_source_companion(conn, space, pin.admission_id)
    if row is None:
        raise PersistenceIntegrityError("missing source admission")
    if row["schema_version"] == "dm_native_source_admission_receipt_v1":
        return None
    child, step = _header(conn, space, row["published_revision_id"])
    if not isinstance(child, RecordRevision) or step > at:
        raise PersistenceIntegrityError("source outside selected record history")
    intent = RecordPublicationIntent.from_plan(pin.admission_id, child)
    transition = _verify_transition(conn, intent, verified_header=(child, step))
    if transition is None or transition.revision != child:
        raise PersistenceIntegrityError("missing record source transition")
    source = _verify_source_companion(
        conn, intent, transition, row, expected_receipt=withdrawn_receipt
    )
    receipt = source.receipt
    if withdrawn_receipt is not None:
        if receipt is not None:
            raise PermissionError("source is still active")
        # _read_source checked the journal against the stored companion before
        # reporting withdrawal. Only use its identity for historical verification.
        receipt = withdrawn_receipt
    elif receipt is None:
        raise PermissionError("record source unavailable")
    ids = {binding.evidence_ref_id for binding in receipt.bindings}
    if (
        receipt.source_authority_epoch > pin.source_epoch
        or receipt.source_artifact_id != pin.source_artifact_id
        or receipt.source_revision_id != pin.source_revision_id
        or source.revision.content_sha256 != pin.body_sha256
        or pin.evidence_ref_id not in ids
    ):
        raise PersistenceIntegrityError("admitted source identity differs")
    # Opening an interval at the introduction does not prove it is still
    # present at the selected revision. Never substitute today's head.
    visible = conn.execute(
        """SELECT record_id FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND start_at=%s AND kind='evidence'
             AND (end_at IS NULL OR end_at>%s)""",
        (space, step, at),
    )
    if {item["record_id"] for item in visible} != ids:
        raise PersistenceIntegrityError("source evidence no longer present at selection")
    return _VerifiedAdmission(pin, transition, receipt, source)
