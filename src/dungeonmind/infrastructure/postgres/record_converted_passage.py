"""Verify an original admission against a retained, converted World."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from psycopg import Connection

from ...application.vnext.converted_passage import ConvertedPassageIntent
from ...application.vnext.native_source_admission import allocate_native_source_id
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeSourceEvidenceExtensionReceiptV1,
)
from ...contracts.vnext.source import EvidenceRefV3
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_admission import RecordAdmissionSelection, RecordAdmissionUse
from .record_append import _header
from .record_head import RecordHead, _retained_metadata
from .vnext_knowledge import _read_receipt
from .vnext_sources import (
    _read_native_record,
    _reject_cross_format_admission,
    _verify_extension_row,
)


@dataclass(frozen=True, slots=True)
class ConvertedExtensionSelection(RecordAdmissionSelection):
    """Require both identities. Never search other extensions for a matching span."""

    extension_id: str


@dataclass(frozen=True, slots=True)
class ConvertedPassage:
    intent: ConvertedPassageIntent
    receipt: NativeSourceAdmissionReceiptV1
    extension: NativeSourceEvidenceExtensionReceiptV1 | None = None


def read_converted_passage(
    database: PostgresDatabase,
    *,
    selection: RecordAdmissionSelection,
    authorize: Callable[[Connection[Any], RecordAdmissionSelection], bool],
) -> ConvertedPassage:
    """Verify provenance after independent admission. A mismatch never delegates."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, selection) is not True:
            raise PermissionError("converted passage access denied")
        return _verified_passage(conn, selection)


def _use_converted_passage(
    conn: Connection[Any],
    space: str,
    revision: str,
    source: RecordAdmissionUse,
    intent: ConvertedPassageIntent,
    *,
    withdrawn_receipt: NativeSourceAdmissionReceiptV1 | None = None,
) -> ConvertedPassage:
    pin = source.selection
    check = source.authorize if withdrawn_receipt is None else source.authorize_recovery
    if pin.space_id != space or pin.revision_id != revision:
        raise PersistenceIntegrityError("converted passage differs from dependent edit")
    if check is None or check(conn, pin) is not True:
        raise PermissionError("converted passage use denied")
    verified = _verified_passage(conn, pin, withdrawn_receipt=withdrawn_receipt)
    if type(intent.source_epoch) is not int or verified.intent != intent:
        raise PersistenceIntegrityError("converted passage differs from review")
    return verified


def _extension_at(
    conn: Connection[Any],
    pin: ConvertedExtensionSelection,
    root: NativeSourceAdmissionReceiptV1,
    original_event: int,
    selected_event: int,
) -> tuple[NativeSourceEvidenceExtensionReceiptV1, int]:
    row = conn.execute(
        """SELECT * FROM dungeonmind.knowledge_native_source_extensions
           WHERE space_id=%s AND extension_id=%s AND original_admission_id=%s""",
        (pin.space_id, pin.extension_id, pin.admission_id),
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError("missing converted extension")
    receipt = _verify_extension_row(conn, pin.space_id, row, verified_root=root)
    published = receipt.publication_receipt
    child, introduced = _header(conn, pin.space_id, published.published_revision_id)
    if (
        not isinstance(child, KnowledgeRevision)
        or not original_event < introduced <= selected_event
        or child.operation_ids != [pin.extension_id]
        or child.parent_revision_id != published.expected_parent_revision_id
        or child.graph_payload_sha256 != published.graph_payload_sha256
    ):
        raise PersistenceIntegrityError("converted extension outside selected history")
    return receipt, introduced


def _verified_passage(
    conn: Connection[Any],
    pin: RecordAdmissionSelection,
    *,
    withdrawn_receipt: NativeSourceAdmissionReceiptV1 | None = None,
) -> ConvertedPassage:
    return _verified_passages(conn, pin, withdrawn_receipt=withdrawn_receipt)[pin.evidence_ref_id]


def _continuous_evidence(
    rows: list[dict[str, Any]], introduced: int, event: int
) -> list[dict[str, Any]]:
    """A converted snapshot can re-emit identical evidence at a new position.

    Prove the entire interval. Equal endpoints alone would allow reintroduction
    after withdrawal or an intervening substitution.
    """
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row["record_id"]
        prior = latest.get(key)
        if (
            row["start_at"] != (introduced if prior is None else prior["end_at"])
            or row["start_at"] > event
            or (row["end_at"] is not None and row["end_at"] <= row["start_at"])
            or (
                prior is not None
                and canonical_sha256(prior["body"]) != canonical_sha256(row["body"])
            )
        ):
            raise PersistenceIntegrityError("converted passage continuity lost")
        latest[key] = row
    if any(row["end_at"] is not None and row["end_at"] <= event for row in latest.values()):
        raise PersistenceIntegrityError("converted passage no longer present at selection")
    return list(latest.values())


def _verified_passages(
    conn: Connection[Any],
    pin: RecordAdmissionSelection,
    *,
    withdrawn_receipt: NativeSourceAdmissionReceiptV1 | None = None,
    selected_original_ids: frozenset[str] = frozenset(),
    retained_context: tuple[KnowledgeRevision | RecordRevision, int, RecordHead] | None = None,
) -> dict[str, ConvertedPassage]:
    """Verify already authorized passages within a stable snapshot or publication locks."""
    space = pin.space_id
    selected = retained_context
    if selected is None:
        selected = _retained_metadata(conn, space, pin.revision_id)
    if selected is None:
        raise PersistenceIntegrityError("converted passage requires record storage")
    parent, event, head = selected
    if (parent.space_id, parent.revision_id) != (space, pin.revision_id) or (
        head.space_id,
        head.revision_id,
    ) != (space, pin.revision_id):
        raise PersistenceIntegrityError("retained context differs from converted selection")
    if (
        type(pin.source_epoch) is not int
        or pin.source_epoch > head.source_epoch
        or (withdrawn_receipt is None and pin.source_epoch != head.source_epoch)
    ):
        raise PermissionError("converted passage authority changed")
    _reject_cross_format_admission(
        conn, space, pin.admission_id, other_table="knowledge_native_pdf_sources"
    )
    row = conn.execute(
        """SELECT schema_version FROM dungeonmind.knowledge_native_source_admissions
           WHERE space_id=%s AND admission_id=%s""",
        (space, pin.admission_id),
    ).fetchone()
    if row is None or row["schema_version"] != "dm_native_source_admission_receipt_v1":
        raise PersistenceIntegrityError("expected original text admission")
    stored = _read_native_record(conn, space, pin.admission_id, include_body=True)
    if stored is None:
        raise PersistenceIntegrityError("missing converted admission")
    receipt: NativeSourceAdmissionReceiptV1 = stored["receipt"]
    published = _read_receipt(conn, space, pin.admission_id)
    if (
        not isinstance(receipt, NativeSourceAdmissionReceiptV1)
        or published is None
        or published != receipt.publication_receipt
        or receipt.source_authority_epoch > pin.source_epoch
        or receipt.source_artifact_id != pin.source_artifact_id
        or receipt.source_revision_id != pin.source_revision_id
        or stored["artifact"].current_revision_id != pin.source_revision_id
        or stored["artifact"].status != "active"
        or stored["revision"].body_storage != "dm_native_utf8_body_v1"
        or stored["revision"].content_sha256 != pin.body_sha256
        or sha256(stored["body"]).hexdigest() != pin.body_sha256
    ):
        raise PersistenceIntegrityError("converted admission identity differs")
    child, introduced = _header(conn, space, receipt.published_revision_id)
    if (
        not isinstance(child, KnowledgeRevision)
        or introduced > event
        or child.operation_ids != [pin.admission_id]
        or child.parent_revision_id != published.expected_parent_revision_id
        or child.graph_payload_sha256 != published.graph_payload_sha256
    ):
        raise PersistenceIntegrityError("converted admission outside selected history")
    withdrawal = conn.execute(
        """SELECT source_authority_epoch FROM dungeonmind.knowledge_native_source_withdrawals
           WHERE space_id=%s AND source_artifact_id=%s AND source_revision_id=%s""",
        (space, pin.source_artifact_id, pin.source_revision_id),
    ).fetchone()
    if withdrawn_receipt is None:
        if withdrawal is not None:
            raise PermissionError("converted passage withdrawn")
    else:
        if withdrawn_receipt != receipt:
            raise PersistenceIntegrityError("converted receipt differs from journal")
        if withdrawal is None or not (
            pin.source_epoch < withdrawal["source_authority_epoch"] <= head.source_epoch
        ):
            raise PermissionError("converted passage lacks a later withdrawal")

    extension = None
    if isinstance(pin, ConvertedExtensionSelection):
        if selected_original_ids:
            raise PersistenceIntegrityError("converted extension cannot select original passages")
        extension, introduced = _extension_at(conn, pin, receipt, introduced, event)
    bindings = receipt.bindings if extension is None else extension.bindings
    proofs = stored["proofs"] if extension is None else extension.proofs
    allocation_id = pin.admission_id if extension is None else extension.extension_id
    keys = (selected_original_ids & {binding.evidence_ref_id for binding in bindings}) | {
        pin.evidence_ref_id
    }
    rows = conn.execute(
        """SELECT record_id, start_at, end_at, body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='evidence' AND record_id=ANY(%s)
             AND start_at >= %s AND start_at <= %s ORDER BY record_id, start_at""",
        (space, sorted(keys), introduced, event),
    ).fetchall()
    rows = _continuous_evidence(rows, introduced, event)
    if len(rows) != len(keys) or {row["record_id"] for row in rows} != keys:
        raise PersistenceIntegrityError("converted passage no longer present at selection")

    verified = {}
    raw = stored["body"]
    for row in rows:
        key = row["record_id"]
        try:
            evidence = EvidenceRefV3.model_validate(row["body"])
            (binding,) = [b for b in bindings if b.evidence_ref_id == key]
            (proof,) = [p for p in proofs if p.evidence_ref_id == key]
            passage = raw[proof.start_byte : proof.end_byte]
            passage.decode("utf-8")
            if (
                evidence.evidence_ref_id != key
                or not evidence.can_open_source
                or not evidence.can_highlight_span
                or proof.source_revision_id != pin.source_revision_id
                or proof.span_id != binding.span_id
                or proof.end_byte > len(raw)
                or sha256(passage).hexdigest() != proof.slice_sha256
                or any(
                    allocate_native_source_id(
                        space_id=space,
                        admission_id=allocation_id,
                        identity_kind=kind,
                        client_ref=binding.client_ref,
                    )
                    != value
                    for kind, value in (("span", proof.span_id), ("evidence", key))
                )
            ):
                raise ValueError("converted evidence differs")
            intent = ConvertedPassageIntent.from_selection(
                parent, receipt, evidence, pin.source_epoch, extension=extension
            )
        except (ValueError, TypeError) as exc:
            raise PersistenceIntegrityError("invalid converted passage") from exc
        verified[key] = ConvertedPassage(intent, receipt, extension)
    return verified
