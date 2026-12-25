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
from .record_append import _header, _verify_transition
from .record_head import _retained_metadata
from .record_source import _read_source
from .record_source_audit import _stored_request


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
    space = pin.space_id
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, pin) is not True:
            raise PermissionError("record source inspection denied")
        selected = _retained_metadata(conn, space, pin.revision_id)
        if selected is None:
            return None
        _, at, metadata = selected
        if type(pin.source_epoch) is not int or pin.source_epoch != metadata.source_epoch:
            raise PermissionError("record source authority changed")
        row = conn.execute(
            """SELECT schema_version,published_revision_id
               FROM dungeonmind.knowledge_native_source_admissions
               WHERE space_id=%s AND admission_id=%s""",
            (space, pin.admission_id),
        ).fetchone()
        if row is None:
            raise PersistenceIntegrityError("missing source admission")
        if row["schema_version"] == "dm_native_source_admission_receipt_v1":
            return None
        child, step = _header(conn, space, row["published_revision_id"])
        if not isinstance(child, RecordRevision) or step > at:
            raise PersistenceIntegrityError("source outside selected record history")
        intent = RecordPublicationIntent.from_plan(pin.admission_id, child)
        transition = _verify_transition(conn, intent)
        if transition is None or transition.revision != child:
            raise PersistenceIntegrityError("missing record source transition")
        request = _stored_request(conn, child, step, pin.admission_id)
        receipt = _read_source(conn, intent, request, transition)
        if receipt is None:
            raise PermissionError("record source unavailable")
        ids = {binding.evidence_ref_id for binding in receipt.bindings}
        if (
            receipt.source_artifact_id != pin.source_artifact_id
            or receipt.source_revision_id != pin.source_revision_id
            or request.expected_body_sha256 != pin.body_sha256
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
        return receipt
