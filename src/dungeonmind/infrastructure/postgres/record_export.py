"""Offline canonical graph export from a pinned snapshot or record revision."""

from __future__ import annotations

from functools import partial
from typing import Any

from psycopg import Connection

from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordGraphRead, RecordRevision
from ...domain.canonical import canonical_json, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import _RECORD_RECEIPT_SELECT, _endpoints, _header, _verify_record_receipt_v2
from .record_import import _read_imported_revision, _record_graph
from .relational_history import _lineage


def _verify_suffix(conn: Connection[Any], space: str, target: RecordRevision, step: int) -> None:
    # A consistent but unrelated event inserted between two pinned parents would
    # change range membership. Check that the event order is the actual chain.
    _lineage(conn, space)
    publications: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute(
        _RECORD_RECEIPT_SELECT
        + "WHERE space_id=%s AND schema_version='dm_knowledge_publication_receipt_v2'",
        (space,),
    ):
        publications.setdefault(row["published_revision_id"], []).append(row)

    child = target
    while True:
        receipts = publications.get(child.revision_id, [])
        if len(receipts) != 1:
            raise PersistenceIntegrityError("expected one publication for record revision")
        receipt = _verify_record_receipt_v2(receipts[0])
        intent = RecordPublicationIntent.from_plan(receipt.publication_id, child)
        intent.verify(
            receipt=receipt, revision=child, read_change=partial(_endpoints, conn, space, step),
        )
        parent, parent_step = _header(conn, space, child.parent_revision_id)
        if (
            child.graph_schema != parent.graph_schema
            or child.domain_contract_ref != parent.domain_contract_ref
            or child.semantic_profile_ref != parent.semantic_profile_ref
            or child.migration_origin_ref != parent.migration_origin_ref
        ):
            raise PersistenceIntegrityError("record append changed parent descriptors")
        if not isinstance(parent, RecordRevision):
            # Authenticate all inherited rows together once, using original v1 order.
            if _read_imported_revision(conn, space, parent.revision_id) is None:
                raise PersistenceIntegrityError("missing imported record ancestor")
            return
        child, step = parent, parent_step


def _full_record_read(
    conn: Connection[Any], space: str, rid: str,
) -> RecordGraphRead:
    """Reopen the exact requested pin. A changed head cannot redirect this read."""
    if not conn.execute(
        """SELECT 1 FROM dungeonmind.knowledge_graph_storage g
           JOIN dungeonmind.knowledge_revisions r USING (space_id,record_backed)
           WHERE g.space_id=%s AND g.record_backed AND r.revision_id=%s
             AND r.retired_payload_sha256 IS NULL
             AND current_setting('transaction_isolation') IN ('repeatable read','serializable')
        """, (space, rid),
    ).fetchone():
        raise PersistenceIntegrityError("missing registered record revision")
    target, step = _header(conn, space, rid)
    if not isinstance(target, RecordRevision):
        raise PersistenceIntegrityError("expected record revision for full read")
    _verify_suffix(conn, space, target, step)
    payload = canonical_json(_record_graph(conn, target, step))
    return RecordGraphRead(target, sha256_text(payload), payload)


def export_record_graph(
    database: PostgresDatabase, *, space_id: str, revision_id: str
) -> bytes | None:
    """Audit one graph on an isolated copy. Never use for access or commit verification."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if not conn.execute(
            """
            SELECT 1 FROM dungeonmind.knowledge_revisions
            WHERE space_id=%s AND revision_id=%s AND retired_payload_sha256 IS NULL
            """,
            (space_id, revision_id),
        ).fetchone():
            return None
        target, step = _header(conn, space_id, revision_id)
        if not isinstance(target, RecordRevision):
            original = _read_imported_revision(conn, space_id, revision_id)
            if original is None:
                raise PersistenceIntegrityError("missing pinned imported revision")
            return canonical_json(original[0].graph_payload).encode("utf-8")
        _verify_suffix(conn, space_id, target, step)
        return canonical_json(_record_graph(conn, target, step)).encode("utf-8")
