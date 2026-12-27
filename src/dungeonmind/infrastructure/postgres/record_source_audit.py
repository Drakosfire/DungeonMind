"""Verify stored record source introductions without a caller-held operation."""

from __future__ import annotations

from hashlib import sha256
from typing import Any

from psycopg import Connection

from ...application.vnext.record_extension_receipt import (
    RecordExtensionReceipt,
    verify_record_extension,
)
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV2,
    NativeTextEvidenceSpanRequestV1,
    NativeTextSourceAdmissionV1,
    NativeUtf8SpanProofV1,
)
from ...contracts.vnext.source import EvidenceRefV3, SourceArtifactV3
from ...domain.errors import PersistenceIntegrityError
from .record_append import RecordTransition, _header, _verify_transition
from .record_source import _read_source
from .vnext_sources import (
    _check_view_publications,
    _read_native_span_rows,
    _verify_native_record,
    _view_extensions,
)


def _stored_request(
    conn: Connection[Any], revision: RecordRevision, step: int, publication_id: str
) -> NativeTextSourceAdmissionV1:
    row = conn.execute(
        """
        SELECT source_artifact,body_bytes,span_proofs,receipt_payload
        FROM dungeonmind.knowledge_native_source_admissions
        WHERE space_id=%s AND admission_id=%s AND published_revision_id=%s
        """,
        (revision.space_id, publication_id, revision.revision_id),
    ).fetchone()
    if row is None or revision.operation_ids != (publication_id,):
        raise PersistenceIntegrityError("missing or inconsistent record source introduction")
    try:
        artifact = SourceArtifactV3.model_validate(row["source_artifact"])
        receipt = NativeSourceAdmissionReceiptV2.model_validate(row["receipt_payload"])
        evidence = {
            item["record_id"]: EvidenceRefV3.model_validate(item["body"])
            for item in conn.execute(
                """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND start_at=%s AND kind='evidence'""",
                (revision.space_id, step),
            )
        }
        spans = []
        for binding, value in zip(receipt.bindings, row["span_proofs"], strict=True):
            proof = NativeUtf8SpanProofV1.model_validate(value)
            ref = evidence[binding.evidence_ref_id]
            spans.append(
                NativeTextEvidenceSpanRequestV1(
                    client_ref=binding.client_ref,
                    evidence_role=ref.evidence_role,
                    start_byte=proof.start_byte,
                    end_byte=proof.end_byte,
                    expected_slice_sha256=proof.slice_sha256,
                    domain_metadata=ref.domain_metadata,
                )
            )
        body = bytes(row["body_bytes"])
        return NativeTextSourceAdmissionV1(
            space_id=revision.space_id,
            admission_id=publication_id,
            expected_parent_revision_id=revision.parent_revision_id,
            created_at=revision.created_at,
            body_text=body.decode("utf-8"),
            expected_body_sha256=sha256(body).hexdigest(),
            source_classification=artifact.source_classification,
            authority=artifact.authority,
            visibility=artifact.visibility,
            foreign_refs=artifact.foreign_refs,
            domain_metadata=artifact.domain_metadata,
            origin=receipt.origin,
            spans=spans,
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise PersistenceIntegrityError("invalid stored record source request") from exc


def _audit_extension(
    conn: Connection[Any],
    intent: RecordPublicationIntent,
    transition: RecordTransition,
    step: int,
    row: dict[str, Any],
) -> RecordExtensionReceipt | None:
    """The caller must independently verify the original admission."""
    space = intent.space_id
    root_id = row["original_admission_id"]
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
    (companion,) = _view_extensions(conn, space, record, [row])
    withdrawn_at = stored["withdrawn_at"]
    if (
        not isinstance(companion, RecordExtensionReceipt)
        or introduced >= step
        or (
            withdrawn_at is not None
            and not (companion.source_authority_epoch < withdrawn_at <= stored["epoch"])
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
        current_epoch=stored["epoch"],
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
    kinds = {kind for kind, _ in transition.opened}
    if not kinds or transition.closed or not kinds <= {"entities", "assertions", "evidence"}:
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
    request = _stored_request(conn, child, step, publication_id)
    # Recompute the original command, bindings and proofs using the same
    # verifier as readback. Withdrawal removes access, never protection.
    _read_source(conn, intent, request, transition)
    return True
