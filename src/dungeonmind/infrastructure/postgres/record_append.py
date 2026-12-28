"""Internal record append transaction. The 0032 activation fence remains in force."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from psycopg import Connection

from dungeonmind.application.vnext.errors import (
    KnowledgePublicationIdempotencyConflictError,
    KnowledgeStaleParentRevisionError,
)
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_revision import RecordRevision, RecordVersions
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceiptV2
from dungeonmind.domain.canonical import canonical_sha256, sha256_text
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, jsonb
from .vnext_knowledge import _read_head, _verify_publication_receipt_row, _verify_revision_header
from .vnext_sources import _lock_native_epoch

_Result = TypeVar("_Result")
_RECORD_RECEIPT_SELECT = """
    SELECT schema_version,space_id,publication_id,command_sha256,expected_parent_revision_id,
           published_revision_id,graph_payload_sha256,header_sha256,change_sha256,status,
           record_fingerprint
    FROM dungeonmind.knowledge_publication_receipts
"""


@dataclass(frozen=True)
class RecordAppend:
    """Prepared again under the source and space locks by the owning command."""

    revision: RecordRevision
    rows: tuple[tuple[str, str, str], ...]
    store_companion: Callable[[Connection[Any], KnowledgePublicationReceiptV2], None]


def _header(
    conn: Connection[Any], space: str, rid: str
) -> tuple[KnowledgeRevision | RecordRevision, int]:
    return _publication_header(conn, space, rid, retired=False)


_PUBLICATION_HEADER_SELECT = """
    SELECT r.revision_id, r.parent_revision_id, r.created_at, r.graph_schema, r.schema_version,
           r.graph_payload_sha256, r.record_fingerprint, r.revision_payload,
           e.event_id, e.previous_revision_id,
           e.occurred_at
    FROM dungeonmind.knowledge_revisions r
    JOIN dungeonmind.knowledge_head_events e
      ON e.space_id=r.space_id AND e.target_revision_id=r.revision_id
    JOIN dungeonmind.knowledge_heads h ON h.space_id=r.space_id
    JOIN dungeonmind.knowledge_head_events tip
      ON tip.space_id=h.space_id AND tip.target_revision_id=h.head_revision_id
    WHERE tip.event_kind='publish' AND tip.event_id >= e.event_id
      AND r.space_id=%s
"""
_PUBLICATION_HEADER_VISIBILITY = """
      AND (r.retired_payload_sha256 IS NOT NULL)=%s AND e.event_kind='publish'
"""


def _publication_header(
    conn: Connection[Any], space: str, rid: str, *, retired: bool
) -> tuple[KnowledgeRevision | RecordRevision, int]:
    """Select exactly one visibility state. Only retirement audits request retired links."""
    row = conn.execute(
        _PUBLICATION_HEADER_SELECT + "AND r.revision_id=%s" + _PUBLICATION_HEADER_VISIBILITY,
        (space, rid, retired),
    ).fetchone()
    return _decode_publication_header(row, space, rid)


def _decode_publication_header(
    row: dict[str, Any] | None, space: str, rid: str,
) -> tuple[KnowledgeRevision | RecordRevision, int]:
    if row is None or row["parent_revision_id"] != row["previous_revision_id"]:
        raise PersistenceIntegrityError("missing or inconsistent record publication event")
    if row["schema_version"] == "dm_knowledge_revision_v1":
        return _verify_revision_header(row, space, rid), row["event_id"]
    return _verify_record_header(row, space, rid), row["event_id"]


def _verify_record_header(row: dict[str, Any], space: str, rid: str) -> RecordRevision:
    try:
        child = RecordRevision.model_validate(row["revision_payload"])
    except ValueError as exc:
        raise PersistenceIntegrityError("invalid stored record header") from exc
    if (
        child.space_id != space
        or child.revision_id != rid
        or child.schema_version != row["schema_version"]
        or child.parent_revision_id != row["parent_revision_id"]
        or child.created_at != row["created_at"]
        or child.created_at != row["occurred_at"]
        or child.graph_schema != row["graph_schema"]
        or canonical_sha256(row["revision_payload"]) != row["record_fingerprint"]
        or canonical_sha256(child.model_dump(mode="json")) != row["record_fingerprint"]
    ):
        raise PersistenceIntegrityError("record header or event drift")
    return child


def _endpoints(
    conn: Connection[Any],
    space: str,
    step: int,
    opening: int,
    closing: int,
    *,
    current: dict[tuple[str, str], Any] | None = None,
) -> tuple[RecordVersions, RecordVersions]:
    rows = conn.execute(
        """
        (SELECT true AS opening, kind, record_id, position_override, body, end_at
         FROM dungeonmind.knowledge_record_versions
         WHERE space_id=%s AND start_at=%s LIMIT %s)
        UNION ALL
        (SELECT false, kind, record_id, position_override, body, end_at
         FROM dungeonmind.knowledge_record_versions
         WHERE space_id=%s AND end_at=%s LIMIT %s)
        """,
        (space, step, opening + 1, space, step, closing + 1),
    )
    return _decode_endpoints(rows, current=current)


def _decode_endpoints(
    rows: Iterable[dict[str, Any]], *, current: dict[tuple[str, str], Any] | None = None,
) -> tuple[RecordVersions, RecordVersions]:
    opened: RecordVersions = {}
    closed: RecordVersions = {}
    for row in rows:
        side = opened if row["opening"] else closed
        key = (row["kind"], row["record_id"])
        if key in side:
            raise PersistenceIntegrityError("duplicate record endpoint")
        side[key] = (row["position_override"], canonical_sha256(row["body"]))
        if current is not None and row["opening"]:
            if row["end_at"] is not None:
                raise PersistenceIntegrityError("original record interval is no longer current")
            current[key] = row["body"]
    return opened, closed


@dataclass(frozen=True)
class RecordTransition:
    """Historical publication proof only. Companion and access checks are separate."""

    receipt: KnowledgePublicationReceiptV2
    revision: RecordRevision
    opened: RecordVersions
    closed: RecordVersions
    event_id: int
    # Only for a scoped current read. Historical recovery must accept closed intervals.
    current: dict[tuple[str, str], Any] | None = field(default=None, repr=False, compare=False)


def _append_receipt(
    intent: RecordPublicationIntent, child: RecordRevision
) -> KnowledgePublicationReceiptV2:
    return KnowledgePublicationReceiptV2(
        schema_version="dm_knowledge_publication_receipt_v2",
        space_id=intent.space_id,
        publication_id=intent.publication_id,
        command_sha256=intent.command_sha256,
        expected_parent_revision_id=child.parent_revision_id,
        published_revision_id=child.revision_id,
        header_sha256=intent.header_sha256,
        change_sha256=child.change_sha256,
        status="published",
    )


def _read_record_receipt(
    conn: Connection[Any],
    space_id: str,
    publication_id: str,
) -> KnowledgePublicationReceiptV2 | None:
    row = conn.execute(
        _RECORD_RECEIPT_SELECT + "WHERE space_id=%s AND publication_id=%s",
        (space_id, publication_id),
    ).fetchone()
    if row is None:
        return None
    if row["schema_version"] == "dm_knowledge_publication_receipt_v1":
        del row["header_sha256"], row["change_sha256"]
        _verify_publication_receipt_row(row)
        raise KnowledgePublicationIdempotencyConflictError(
            space_id=space_id,
            publication_id=publication_id,
        )
    return _verify_record_receipt_v2(row)


def _verify_record_receipt_v2(row: dict[str, Any]) -> KnowledgePublicationReceiptV2:
    fingerprint = row.pop("record_fingerprint")
    graph_digest = row.pop("graph_payload_sha256")
    if graph_digest is not None or fingerprint != canonical_sha256(row):
        raise PersistenceIntegrityError("record publication receipt drift")
    try:
        return KnowledgePublicationReceiptV2.model_validate(row)
    except ValueError as exc:
        raise PersistenceIntegrityError("invalid record publication receipt") from exc


def _verify_transition(
    conn: Connection[Any],
    intent: RecordPublicationIntent,
    *,
    require_open: bool = False,
    verified_header: tuple[RecordRevision, int] | None = None,
) -> RecordTransition | None:
    """Verify the stored transition, reusing a header verified on this connection."""
    receipt = _read_record_receipt(conn, intent.space_id, intent.publication_id)
    if receipt is None:
        return None
    if (
        verified_header is not None
        and verified_header[0].space_id == intent.space_id
        and verified_header[0].revision_id == receipt.published_revision_id
    ):
        revision, step = verified_header
    else:
        revision, step = _header(conn, intent.space_id, receipt.published_revision_id)
    if not isinstance(revision, RecordRevision):
        raise PersistenceIntegrityError("record publication requires a record child")

    opened: RecordVersions = {}
    closed: RecordVersions = {}

    current: dict[tuple[str, str], Any] | None = {} if require_open else None

    def read_change(opening: int, closing: int) -> tuple[RecordVersions, RecordVersions]:
        nonlocal opened, closed
        opened, closed = _endpoints(conn, intent.space_id, step, opening, closing, current=current)
        return opened, closed

    intent.verify(receipt=receipt, revision=revision, read_change=read_change)
    return RecordTransition(receipt, revision, opened, closed, step, current)


def read_record_append(
    database: PostgresDatabase,
    *,
    intent: RecordPublicationIntent,
    check_access: Callable[[Connection[Any]], None],
    verify_companion: Callable[[Connection[Any], RecordTransition], _Result],
) -> _Result | None:
    """Reconcile one exact operation with its companion on an independent connection."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        check_access(conn)
        stored = _verify_transition(conn, intent)
        return None if stored is None else verify_companion(conn, stored)


def commit_record_append(
    database: PostgresDatabase,
    *,
    intent: RecordPublicationIntent,
    check_access: Callable[[Connection[Any]], None],
    expected_parent_revision_id: str,
    plan_locked: Callable[[Connection[Any], KnowledgeRevision | RecordRevision], RecordAppend],
    allow_empty: bool = False,
    verify_locked_transition: Callable[[Connection[Any], RecordTransition], None] | None = None,
) -> None:
    """Publish strictly insert-only changes."""
    _commit_record_change(
        database, intent=intent, check_access=check_access,
        expected_parent_revision_id=expected_parent_revision_id, plan_locked=plan_locked,
        allow_empty=allow_empty, verify_locked_transition=verify_locked_transition,
    )


def _commit_record_change(
    database: PostgresDatabase,
    *,
    intent: RecordPublicationIntent,
    check_access: Callable[[Connection[Any]], None],
    expected_parent_revision_id: str,
    plan_locked: Callable[[Connection[Any], KnowledgeRevision | RecordRevision], RecordAppend],
    allow_empty: bool = False,
    verify_locked_transition: Callable[[Connection[Any], RecordTransition], None] | None = None,
    replace_assertions: Callable[[Connection[Any], RecordAppend, int], None] | None = None,
) -> None:
    """Dispatch only. Reconcile on a fresh connection before reporting success.

    The command owner checks authority and live dependencies in plan_locked.
    A prior receipt takes precedence over today's head, even after a descendant.
    A command may audit the already-read transition before releasing the lock.
    """
    space = intent.space_id
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        _lock_native_epoch(conn)
        if not conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE", (space,)
        ).fetchone():
            raise PersistenceIntegrityError("missing record space")
        check_access(conn)
        previous = _verify_transition(conn, intent)
        if previous is not None:
            if previous.revision.parent_revision_id != expected_parent_revision_id:
                raise PersistenceIntegrityError("replay parent differs from prepared intent")
            if verify_locked_transition is not None:
                verify_locked_transition(conn, previous)
            return
        head = _read_head(conn, space)
        if head is None or head.head_revision_id != expected_parent_revision_id:
            raise KnowledgeStaleParentRevisionError(
                space_id=space,
                expected_parent_revision_id=expected_parent_revision_id,
                actual_head_revision_id=head.head_revision_id if head else None,
            )
        parent, _ = _header(conn, space, expected_parent_revision_id)
        append = plan_locked(conn, parent)
        child = append.revision
        if (
            child.parent_revision_id != expected_parent_revision_id
            or RecordPublicationIntent.from_plan(intent.publication_id, child) != intent
            or child.closed != (0 if replace_assertions is None else len(append.rows))
            or child.opened != len(append.rows)
            or (not append.rows and not allow_empty)
        ):
            raise PersistenceIntegrityError("locked append differs from prepared intent")
        rid = child.revision_id
        conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_revisions
                (space_id,revision_id,parent_revision_id,created_at,graph_schema,schema_version,
                 record_fingerprint,revision_payload)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                space,
                rid,
                expected_parent_revision_id,
                child.created_at,
                child.graph_schema,
                child.schema_version,
                intent.header_sha256,
                jsonb(child.model_dump(mode="json")),
            ),
        )
        event = conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_head_events
                (space_id,event_kind,previous_revision_id,target_revision_id,occurred_at)
            VALUES (%s,'publish',%s,%s,%s) RETURNING event_id
            """,
            (space, expected_parent_revision_id, rid, child.created_at),
        ).fetchone()
        if event is None:
            raise PersistenceIntegrityError("missing record event position")
        if replace_assertions is not None:
            replace_assertions(conn, append, event["event_id"])
        else:
            key = sha256_text(space)
            with conn.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO dungeonmind.knowledge_record_versions
                        (space_id,space_key,kind,record_id,start_at,body)
                    VALUES (%s,%s,%s,%s,%s,%s::jsonb)
                    """,
                    [
                        (space, key, kind, identity, event["event_id"], body)
                        for kind, identity, body in append.rows
                    ],
                )
        receipt = _append_receipt(intent, child)
        conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_publication_receipts
                (schema_version,space_id,publication_id,command_sha256,expected_parent_revision_id,
                 published_revision_id,header_sha256,change_sha256,status,revision_schema,
                 record_fingerprint)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                receipt.schema_version,
                space,
                receipt.publication_id,
                receipt.command_sha256,
                expected_parent_revision_id,
                rid,
                receipt.header_sha256,
                receipt.change_sha256,
                receipt.status,
                child.schema_version,
                canonical_sha256(receipt.model_dump(mode="json")),
            ),
        )
        append.store_companion(conn, receipt)
        if (
            conn.execute(
                """UPDATE dungeonmind.knowledge_heads SET head_revision_id=%s,updated_at=%s
               WHERE space_id=%s AND head_revision_id=%s""",
                (rid, child.created_at, space, expected_parent_revision_id),
            ).rowcount
            != 1
        ):
            raise PersistenceIntegrityError("record head advance failed")
        stored = _verify_transition(conn, intent)
        if stored is None or stored.receipt != receipt:
            raise PersistenceIntegrityError("record transition missing before commit")
        if verify_locked_transition is not None:
            verify_locked_transition(conn, stored)
