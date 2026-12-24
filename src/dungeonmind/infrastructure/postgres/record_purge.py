"""Apply one locked, confirmed record retirement and verify it before commit."""

from datetime import UTC, datetime
from typing import Any

from psycopg import Connection

from ...application.vnext.record_checkpoint import deletion_checkpoint, verify_latest_residuals
from ...application.vnext.records import KnowledgeHeadEvent, StoredKnowledgeRevision
from ...contracts.vnext.deletion import DeletionReceipt, DeletionRequest
from ...contracts.vnext.knowledge import KnowledgeHead
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .database import jsonb
from .record_import import _read_imported_revision
from .record_retirement import RecordDeletionParent, _graph_at, _matching_versions
from .relational_history import _lineage
from .vnext_knowledge import _advance_head


def _retired(conn: Connection[Any], space: str) -> dict[str, str]:
    return {
        row["revision_id"]: row["retired_payload_sha256"]
        for row in conn.execute(
            """SELECT revision_id,retired_payload_sha256 FROM dungeonmind.knowledge_revisions
               WHERE space_id=%s AND retired_payload_sha256 IS NOT NULL""",
            (space,),
        )
    }


def require_receipt_guards(conn: Connection[Any], *, pdf: bool) -> None:
    guard = "check_record_pdf_receipt" if pdf else "check_checkpoint_receipt"
    kind = "PDF" if pdf else "checkpoint"
    row = conn.execute(
        """
        SELECT count(*) AS enabled FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
        WHERE t.tgrelid='dungeonmind.knowledge_deletion_receipts'::regclass
          AND t.tgtype=5 AND t.tgenabled IN ('O','A') AND t.tgqual IS NOT NULL
          AND current_setting('session_replication_role')<>'replica' AND (
            (t.tgname=%s AND NOT p.prosecdef
             AND t.tgfoid=to_regprocedure(%s)
             AND has_function_privilege(current_user,p.oid,'EXECUTE'))
            OR (t.tgname='discard_record_import' AND p.prosecdef
             AND p.proowner='dungeonmind_deletion_guard'::regrole
             AND t.tgfoid='dungeonmind.discard_record_import()'::regprocedure))
    """,
        (guard, f"dungeonmind.{guard}()"),
    ).fetchone()
    if not row or row["enabled"] != 2:
        raise PersistenceIntegrityError(f"{kind} receipt guards unavailable")


def publish_checkpoint(
    conn: Connection[Any],
    request: DeletionRequest,
    parent: RecordDeletionParent,
    pending: DeletionReceipt,
) -> StoredKnowledgeRevision:
    """The host has authorized and replanned under the epoch and space locks."""
    require_receipt_guards(conn, pdf=False)
    impact = parent.impact
    space = request.space_id
    if (
        impact.space_id != space
        or impact.request_sha256 != pending.request_sha256
        or len(impact.residuals) != pending.counts.revisions
    ):
        raise PersistenceIntegrityError("record purge plan drift")
    retired = _retired(conn, space)
    retired.update(impact.residuals)
    stored = deletion_checkpoint(
        parent=parent.revision,
        graph=parent.graph_payload,
        request=request,
        pending=pending,
        retired=retired,
        created_at=datetime.now(UTC),
    )
    for kind, key, start in impact.versions:
        changed = conn.execute(
            """DELETE FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind=%s AND record_id=%s AND start_at=%s""",
            (space, kind, key, start),
        )
        if changed.rowcount != 1:
            raise PersistenceIntegrityError("record purge interval drift")
    for rid, digest in impact.residuals:
        changed = conn.execute(
            """UPDATE dungeonmind.knowledge_revisions SET retired_payload_sha256=%s
               WHERE space_id=%s AND revision_id=%s AND record_backed""",
            (digest, space, rid),
        )
        if changed.rowcount != 1:
            raise PersistenceIntegrityError("record purge revision drift")

    child = stored.revision
    doc = child.model_dump(mode="json")
    fingerprint = canonical_sha256(dict(revision=doc, graph_payload=stored.graph_payload))
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_revisions
           (space_id,revision_id,parent_revision_id,created_at,graph_schema,
            graph_payload_sha256,schema_version,record_fingerprint,revision_payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            space,
            child.revision_id,
            child.parent_revision_id,
            child.created_at,
            child.graph_schema,
            child.graph_payload_sha256,
            child.schema_version,
            fingerprint,
            jsonb(doc),
        ),
    )
    _advance_head(
        conn,
        KnowledgeHead(
            space_id=space, head_revision_id=child.revision_id, updated_at=child.created_at
        ),
        KnowledgeHeadEvent(
            space, "publish", child.parent_revision_id, child.revision_id, child.created_at
        ),
    )
    return stored


def verify_purge(
    conn: Connection[Any], request: DeletionRequest, stored: StoredKnowledgeRevision
) -> None:
    """After the protected decision exists, reconstruct every remaining graph or residual."""
    space = request.space_id
    positions = _lineage(conn, space)
    child = stored.revision
    if positions[-1][1] != child.revision_id or _matching_versions(conn, request):
        raise PersistenceIntegrityError("incomplete record purge")
    retired = _retired(conn, space)
    verify_latest_residuals(child, retired)
    for step, rid in positions[:-1]:
        _graph_at(conn, space, step, rid, retired)
    saved = _read_imported_revision(conn, space, child.revision_id)
    if saved is None or saved[0] != stored:
        raise PersistenceIntegrityError("record deletion child verification failed")
