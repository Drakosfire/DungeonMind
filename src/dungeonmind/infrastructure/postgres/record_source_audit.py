"""Verify stored record source introductions without a caller-held operation."""

from __future__ import annotations

from typing import Any

from psycopg import Connection

from ...application.vnext.record_extension_receipt import (
    RecordExtensionReceipt,
    verify_record_extension,
)
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.native_source import NativeSourceAdmissionReceiptV1
from ...contracts.vnext.source import EvidenceRefV3
from ...domain.errors import PersistenceIntegrityError
from .record_admission import _VerifiedAdmission
from .record_append import RecordTransition, _header, _verify_transition
from .record_source import _load_source_companion, _verify_source_companion
from .vnext_sources import (
    _check_view_publications,
    _read_native_span_rows,
    _verify_native_record,
    _verify_record_extension_row,
)


def _load_extension_root(
    conn: Connection[Any], space: str, root_id: str
) -> tuple[dict[str, Any], int, int, int | None]:
    stored = conn.execute(
        """SELECT a.*, a.schema_version AS view_schema, s.epoch,
                  w.source_authority_epoch AS withdrawn_at
           FROM dungeonmind.knowledge_native_source_admissions a
           CROSS JOIN dungeonmind.knowledge_native_source_authority s
           LEFT JOIN dungeonmind.knowledge_native_source_withdrawals w
             ON w.space_id=a.space_id AND w.source_artifact_id=a.source_artifact_id
             AND w.source_revision_id=a.source_revision_id
           WHERE a.space_id=%s AND a.admission_id=%s AND s.singleton_id=1""",
        (space, root_id),
    ).fetchone()
    if stored is None:
        raise PersistenceIntegrityError("missing record extension root")
    record = _verify_native_record(
        stored, _read_native_span_rows(conn, space, root_id), space, root_id, include_body=True
    )
    _check_view_publications(conn, space, (record,))
    root = record["receipt"]
    _, introduced = _header(conn, space, root.publication_receipt.published_revision_id)
    return record, introduced, stored["epoch"], stored["withdrawn_at"]


def _audit_extension(
    conn: Connection[Any],
    intent: RecordPublicationIntent,
    transition: RecordTransition,
    step: int,
    row: dict[str, Any],
    *,
    verified_root: _VerifiedAdmission | None = None,
) -> RecordExtensionReceipt | None:
    """Check the extension against its authenticated original admission."""
    space = intent.space_id
    root_id = row["original_admission_id"]
    if verified_root is None:
        record, introduced, epoch, withdrawn_at = _load_extension_root(conn, space, root_id)
    else:
        root = verified_root.receipt
        if (root.publication_receipt.space_id, root.publication_receipt.publication_id) != (
            space, root_id
        ):
            raise PersistenceIntegrityError("verified extension root differs from the admission")
        source = verified_root.source
        record = {"receipt": root, "revision": source.revision, "body": source.body}
        introduced = verified_root.transition.event_id
        epoch, withdrawn_at = source.epoch, source.withdrawn_at
    root = record["receipt"]
    payload = row["receipt_payload"]
    if not isinstance(payload, dict):
        raise PersistenceIntegrityError("invalid extension payload")
    if payload.get("schema_version") != "dm_native_source_evidence_extension_receipt_v2":
        if not isinstance(root, NativeSourceAdmissionReceiptV1):
            raise PersistenceIntegrityError("snapshot extension requires an original admission")
        raise PersistenceIntegrityError("record extension outside source lifetime")
    # The transition already authenticated the publication row on this connection.
    companion = _verify_record_extension_row(space, record, row, payload)
    if (
        introduced >= step
        or (
            withdrawn_at is not None
            and not (companion.source_authority_epoch < withdrawn_at <= epoch)
        )
    ):
        raise PersistenceIntegrityError("record extension outside source lifetime")
    try:
        evidence = [
            EvidenceRefV3.model_validate(item["body"])
            for item in conn.execute(
                """SELECT body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind='evidence' AND start_at=%s""",
                (space, step),
            )
        ]
    except ValueError as exc:
        raise PersistenceIntegrityError("invalid extension evidence") from exc
    # A withdrawn result has no readable bindings but the introduction remains protected.
    return verify_record_extension(
        intent=intent,
        revision=transition.revision,
        publication=transition.receipt,
        companion=companion,
        root=root,
        body=record["body"],
        evidence=evidence,
        current_epoch=epoch,
        withdrawn=withdrawn_at is not None,
        graph_rows={k: v for k, v in transition.opened.items() if k[0] != "evidence"},
    )


def audit_record_publication(
    conn: Connection[Any],
    space: str,
    publication_id: str,
    revision_id: str,
    *,
    extension: dict[str, Any] | None = None,
) -> bool:
    """Return whether the authenticated transition introduced protected evidence.

    No prepared intent or access claim is inferred from the stored data.
    Only the command owner may reconcile a save or return usable bindings.
    """
    child, step = _header(conn, space, revision_id)
    if not isinstance(child, RecordRevision):
        raise PersistenceIntegrityError("record source audit requires a record child")
    intent = RecordPublicationIntent.from_plan(publication_id, child)
    transition = _verify_transition(conn, intent, verified_header=(child, step))
    if transition is None or transition.revision != child:
        raise PersistenceIntegrityError("inconsistent record source transition")
    from .record_world_copy import _audit_copy_transition

    if _audit_copy_transition(conn, child, publication_id, transition.opened, transition.closed):
        # Copy binding and completion do not introduce evidence. Their source
        # publications still have their own independently authenticated companions.
        return False
    if transition.closed:
        from .record_vocabulary import _audit_vocabulary

        _audit_vocabulary(conn, transition)
        return False
    kinds = {kind for kind, _ in transition.opened}
    if not kinds or not kinds <= {"entities", "assertions", "evidence"}:
        raise PersistenceIntegrityError("unsupported record source transition")
    if "evidence" not in kinds:
        return False
    if extension is not None:
        _audit_extension(conn, intent, transition, step, extension)
        return True
    if len(transition.opened) == 1 and next(iter(transition.opened))[1].startswith("pdf-region:"):
        from .record_pdf_region import _audit_pdf_region

        # The retained upload and the registration itself supply the proof.
        # PDF deletion checks all historical references independently.
        _audit_pdf_region(conn, child, publication_id, step)
        return False
    # Recompute the original command, bindings and proofs using the same
    # verifier as readback. Withdrawal removes access, never protection.
    row = _load_source_companion(conn, space, publication_id)
    if row is None:
        raise PersistenceIntegrityError("missing or inconsistent record source introduction")
    _verify_source_companion(conn, intent, transition, row)
    return True
