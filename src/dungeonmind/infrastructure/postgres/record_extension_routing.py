"""Resolve a native evidence extension across conversion without a caller-provided seed."""

from collections.abc import Callable
from typing import Any

from psycopg import Connection

from ...application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from ...application.vnext.record_extension import RecordExtensionPlan
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...contracts.vnext.native_source import (
    GovernedNativeSourceEvidenceExtensionReceiptV1,
    GovernedNativeSourceEvidenceExtensionV1,
    GovernedNativeSourceEvidenceExtensionV2,
    NativeSourceEvidenceExtensionReceiptV1,
    NativeSourceEvidenceExtensionV1,
)
from ...contracts.vnext.source import EvidenceRefV3
from ...domain.canonical import canonical_json
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import _header
from .record_assertion import RecordAssertionProjection
from .record_extension import RecordExtensionCommand
from .record_head import RecordHead, _retained_metadata
from .vnext_sources import NativeSourceReadProjection, _verify_extension_row


def resolve_record_extension_if_active(
    database: PostgresDatabase,
    *,
    request: NativeSourceEvidenceExtensionV1,
    authorize: Callable[[Connection[Any], NativeSourceEvidenceExtensionV1], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> RecordExtensionCommand | NativeSourceEvidenceExtensionReceiptV1 | None:
    """Read only. Delegate snapshots, return an exact old save, or bind a record command.

    An admission ID locates the original seed. The host must authorize the
    request. Core verifies independent passage access before returning anything.
    A returned command still requires prepare, dispatch and verified readback.
    """
    if type(request) not in (
        NativeSourceEvidenceExtensionV1,
        GovernedNativeSourceEvidenceExtensionV1,
        GovernedNativeSourceEvidenceExtensionV2,
    ):
        raise ValueError("expected a native source extension")
    request = type(request).model_validate(request.model_dump(mode="json"))
    space = request.space_id
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, request.model_copy(deep=True)) is not True:
            raise PermissionError("extension request denied")
        selected = _retained_metadata(conn, space, request.expected_parent_revision_id)
        if selected is None:
            return None
        row = conn.execute(
            """SELECT receipt_payload->'bindings'->0->>'evidence_ref_id' AS seed
               FROM dungeonmind.knowledge_native_source_admissions
               WHERE space_id=%s AND admission_id=%s
                 AND source_artifact_id=%s AND source_revision_id=%s""",
            (
                space,
                request.original_admission_id,
                request.source_artifact_id,
                request.source_revision_id,
            ),
        ).fetchone()
        if row is None or not row["seed"]:
            raise PersistenceIntegrityError("missing extension seed")
        seed = row["seed"]
        command = RecordExtensionCommand(
            request=request,
            evidence_ref_id=seed,
            project=project,
            source_projection=source_projection,
            authorize=lambda c, req, key: key == seed and authorize(c, req),
        )
        plan, _, epoch = command._resolve(conn, request)
        prior = conn.execute(
            """SELECT e.* FROM dungeonmind.knowledge_native_source_extensions e
               JOIN dungeonmind.knowledge_publication_receipts p
                 ON p.space_id=e.space_id AND p.publication_id=e.extension_id
               WHERE e.space_id=%s AND e.extension_id=%s
                 AND p.schema_version='dm_knowledge_publication_receipt_v1'""",
            (space, request.extension_id),
        ).fetchone()
        if prior is None:
            return command
        return _converted_save(conn, plan, epoch, prior)


def _converted_save(
    conn: Connection[Any], plan: RecordExtensionPlan, epoch: int, row: dict[str, Any]
) -> NativeSourceEvidenceExtensionReceiptV1:
    request, proof = plan.request, plan.proof
    space = request.space_id
    if row["original_admission_id"] != request.original_admission_id:
        raise KnowledgePublicationIdempotencyConflictError(
            space_id=space, publication_id=request.extension_id
        )
    old = _verify_extension_row(conn, space, row)
    if (
        isinstance(old, GovernedNativeSourceEvidenceExtensionReceiptV1) != bool(plan.graph_rows)
        or old.intent_sha256 != proof.intent_sha256
    ):
        raise KnowledgePublicationIdempotencyConflictError(
            space_id=space, publication_id=request.extension_id
        )
    publication = old.publication_receipt
    child, introduced = _header(conn, space, publication.published_revision_id)
    if (
        not isinstance(child, KnowledgeRevision)
        or child.operation_ids != [request.extension_id]
        or child.parent_revision_id != request.expected_parent_revision_id
        or publication.expected_parent_revision_id != child.parent_revision_id
        or publication.graph_payload_sha256 != child.graph_payload_sha256
        or child.created_at != request.created_at
        or old.original_admission_sha256 != proof.original_admission_sha256
        or old.source_authority_epoch != proof.source_authority_epoch
        or old.source_authority_epoch > epoch
        or old.bindings != proof.bindings
        or old.proofs != proof.proofs
    ):
        raise PersistenceIntegrityError("converted extension differs from request")
    # Verify the actual introduction, including roles and annotations. A
    # snapshot digest cannot be substituted for a record command or vice versa.
    try:
        observed = {
            r["record_id"]: EvidenceRefV3.model_validate(r["body"])
            for r in conn.execute(
                """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind='evidence' AND start_at=%s""",
                (space, introduced),
            )
        }
    except ValueError as exc:
        raise PersistenceIntegrityError("invalid converted extension evidence") from exc
    if observed != {e.evidence_ref_id: e for e in plan.parts.evidence}:
        raise PersistenceIntegrityError("converted extension evidence differs")
    if isinstance(old, GovernedNativeSourceEvidenceExtensionReceiptV1):
        from ...application.vnext.record_extension_receipt import GovernedExtensionProof

        rows = {
            (r["kind"], r["record_id"], canonical_json(r["body"]))
            for r in conn.execute(
                """SELECT kind,record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind IN ('entities','assertions') AND start_at=%s""",
                (space, introduced),
            )
        }
        if (
            not isinstance(proof, GovernedExtensionProof)
            or old.result_bindings != proof.result_bindings
            or rows != set(plan.graph_rows)
        ):
            raise PersistenceIntegrityError("converted extension allocations differ")
    return old
