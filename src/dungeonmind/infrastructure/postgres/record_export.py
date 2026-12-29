"""Offline canonical graph export from a pinned snapshot or record revision."""

from __future__ import annotations

from collections import defaultdict
from itertools import chain, islice
from typing import Any

from psycopg import Connection

from ...application.vnext.builder import DecodedKnowledgeContent, _decode_graph_records
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordGraphRead, RecordRevision, _ParsedRecordRows
from ...domain.canonical import canonical_json, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import (
    _PUBLICATION_HEADER_SELECT,
    _PUBLICATION_HEADER_VISIBILITY,
    _RECORD_RECEIPT_SELECT,
    _decode_endpoints,
    _decode_publication_header,
    _header,
    _verify_record_receipt_v2,
)
from .record_import import _read_imported_revision, _record_graph, _SnapshotGraphRows
from .relational_history import _lineage

_HISTORY_BATCH_SIZE = 64


def _verify_batch_endpoints(
    conn: Connection[Any], space: str, revisions: list[tuple[int, RecordRevision, str]],
    *, reuse_openings: _SnapshotGraphRows | None = None,
    anchor: tuple[_SnapshotGraphRows, int] | None = None,
) -> None:
    # Keep the original per-publication bounds. One extra row is enough to detect drift.
    rows_by_step: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(
        """
        SELECT batch.step, endpoint.*
        FROM unnest(%s::bigint[], %s::bigint[], %s::bigint[])
             AS batch(step, opening_limit, closing_limit)
        CROSS JOIN LATERAL (
            (SELECT true AS opening, kind, record_id, position_override, body, end_at, start_at
             FROM dungeonmind.knowledge_record_versions
             WHERE space_id=%s AND start_at=batch.step LIMIT batch.opening_limit)
            UNION ALL
            (SELECT false, kind, record_id, position_override, body, end_at, start_at
             FROM dungeonmind.knowledge_record_versions
             WHERE space_id=%s AND end_at=batch.step LIMIT batch.closing_limit)
        ) AS endpoint
        """,
        (
            [step for step, _, _ in revisions],
            [revision.opened + 1 for _, revision, _ in revisions],
            [revision.closed + 1 for _, revision, _ in revisions],
            space, space,
        ),
    ):
        rows_by_step[row["step"]].append(row)
    for step, revision, receipt_revision_id in revisions:
        endpoints = rows_by_step[step]
        opened, closed = _decode_endpoints(endpoints)
        revision.verify_change(expected_id=receipt_revision_id, opened=opened, closed=closed)
        if reuse_openings is not None:
            reuse_openings.remember_openings(step, endpoints)
    if anchor is not None:
        rows, anchor_step = anchor
        rows.remember_anchor_closings(anchor_step, chain.from_iterable(rows_by_step.values()))


def _history_receipts(
    conn: Connection[Any], space: str, through_step: int | None,
) -> dict[str, list[dict[str, Any]]]:
    receipt_query = (
        _RECORD_RECEIPT_SELECT
        + "WHERE space_id=%s AND schema_version='dm_knowledge_publication_receipt_v2'"
    )
    receipt_params: tuple[str | int, ...] = (space,)
    if through_step is not None:
        receipt_query += """
          AND published_revision_id IN (
              SELECT target_revision_id FROM dungeonmind.knowledge_head_events
              WHERE space_id=%s AND event_id<=%s AND event_kind='publish'
          )
        """
        receipt_params += (space, through_step)

    publications: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(receipt_query, receipt_params):
        publications[row["published_revision_id"]].append(row)
    return publications


def _verify_suffix(
    conn: Connection[Any], space: str, target: RecordRevision, step: int,
    *, rows: _SnapshotGraphRows | None = None,
) -> None:
    # Range membership and the actual publication chain must agree.
    lineage = _lineage(conn, space) if rows is None else rows.publication_lineage()
    try:
        target_index = lineage.index((step, target.revision_id))
    except ValueError as exc:
        raise PersistenceIntegrityError("record target is outside publication history") from exc
    parents = islice(reversed(lineage), len(lineage) - target_index, None)
    through_step = step if target_index < len(lineage) - 1 else None
    publications = (
        _history_receipts(conn, space, through_step)
        if rows is None
        else rows.publication_receipts(step, lambda: _history_receipts(conn, space, through_step))
    )

    reuse_openings = rows if rows is not None and rows.target_step == step else None
    child = target
    while parent_batch := list(islice(parents, _HISTORY_BATCH_SIZE)):
        headers = {
            row["revision_id"]: row
            for row in conn.execute(
                _PUBLICATION_HEADER_SELECT + "AND r.revision_id=ANY(%s)"
                + _PUBLICATION_HEADER_VISIBILITY,
                (space, [revision_id for _, revision_id in parent_batch], False),
            )
        }
        revisions = []
        for parent_step, parent_id in parent_batch:
            if child.parent_revision_id != parent_id:
                raise PersistenceIntegrityError("record parent differs from publication history")
            receipts = publications.get(child.revision_id, ())
            if len(receipts) != 1:
                raise PersistenceIntegrityError("expected one publication for record revision")
            receipt = _verify_record_receipt_v2(receipts[0])
            intent = RecordPublicationIntent.from_plan(receipt.publication_id, child)
            intent.verify_header(receipt=receipt, revision=child)
            revisions.append((step, child, receipt.published_revision_id))

            parent, event = _decode_publication_header(headers.get(parent_id), space, parent_id)
            if event != parent_step or (
                child.graph_schema != parent.graph_schema
                or child.domain_contract_ref != parent.domain_contract_ref
                or child.semantic_profile_ref != parent.semantic_profile_ref
                or child.migration_origin_ref != parent.migration_origin_ref
            ):
                raise PersistenceIntegrityError("record append changed parent descriptors or event")
            if not isinstance(parent, RecordRevision):
                _verify_batch_endpoints(
                    conn, space, revisions, reuse_openings=reuse_openings,
                    anchor=(rows, parent_step) if rows is not None else None,
                )
                # Authenticate inherited rows once, using their original v1 order.
                if _read_imported_revision(conn, space, parent.revision_id, rows=rows) is None:
                    raise PersistenceIntegrityError("missing imported record ancestor")
                return
            child, step = parent, parent_step
        _verify_batch_endpoints(conn, space, revisions, reuse_openings=reuse_openings)
    raise PersistenceIntegrityError("missing imported record ancestor")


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
    rows = _SnapshotGraphRows(conn, space, target_step=step)
    _verify_suffix(conn, space, target, step, rows=rows)
    models: list[DecodedKnowledgeContent] = []
    payload = canonical_json(
        _record_graph(conn, target, step, keep_models=models.append, rows=rows)
    )
    (content,) = models
    digest = sha256_text(payload)

    def load_parsed_rows(read: RecordGraphRead) -> _ParsedRecordRows:
        if (
            read.revision.space_id != space
            or read.revision.revision_id != rid
            or read.graph_payload_sha256 != digest
            or read._payload_json != payload
        ):
            raise PersistenceIntegrityError("record graph export differs from verified models")
        # Match the canonical export's ID order. Build parsed facts only on a cache miss.
        return _decode_graph_records(
            read.revision.graph_schema,
            sorted(content.entities, key=lambda row: row.entity_id),
            sorted(content.assertions, key=lambda row: row.assertion_id),
            sorted(content.aliases, key=lambda row: row.alias_id),
            sorted(content.evidence, key=lambda row: row.evidence_ref_id),
        )

    return RecordGraphRead(target, digest, payload, _load_parsed_rows=load_parsed_rows)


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
            return original[0]._payload_json.encode("utf-8")
        rows = _SnapshotGraphRows(conn, space_id, target_step=step)
        _verify_suffix(conn, space_id, target, step, rows=rows)
        return canonical_json(_record_graph(conn, target, step, rows=rows)).encode("utf-8")
