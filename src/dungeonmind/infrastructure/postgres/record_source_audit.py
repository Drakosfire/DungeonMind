"""Verify stored record source introductions without a caller-held operation."""

from __future__ import annotations

from hashlib import sha256
from typing import Any

from psycopg import Connection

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
from .record_append import _header, _verify_transition
from .record_source import _read_source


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


def audit_record_publication(
    conn: Connection[Any], space: str, publication_id: str, revision_id: str
) -> bool:
    """Return whether the authenticated transition introduced protected evidence.

    No prepared intent or access claim is inferred from the stored data.
    Only the command owner may reconcile a save or return usable bindings.
    """
    child, step = _header(conn, space, revision_id)
    if not isinstance(child, RecordRevision):
        raise PersistenceIntegrityError("record source audit requires a record child")
    intent = RecordPublicationIntent.from_plan(publication_id, child)
    transition = _verify_transition(conn, intent)
    if transition is None or transition.revision != child:
        raise PersistenceIntegrityError("inconsistent record source transition")
    kinds = {kind for kind, _ in transition.opened}
    if not kinds or transition.closed or not kinds <= {"entities", "assertions", "evidence"}:
        raise PersistenceIntegrityError("unsupported record source transition")
    if "evidence" not in kinds:
        return False
    request = _stored_request(conn, child, step, publication_id)
    # Recompute the original command, bindings and proofs using the same
    # verifier as readback. Withdrawal removes access, never protection.
    _read_source(conn, intent, request, transition)
    return True
