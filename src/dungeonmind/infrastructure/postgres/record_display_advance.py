"""Verify the record side of reusing a previously admitted display."""

from collections.abc import Callable
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.errors import KnowledgeReadContextIntegrityError
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_append import _RECORD_RECEIPT_SELECT, _endpoints, _header, _verify_record_receipt_v2
from .record_head import RecordHead, _record_metadata, _retained_header

_MAX_EVENTS = 24
_MAX_OPENINGS = 1024


def verify_evidence_only_record_advance(
    database: PostgresDatabase,
    *,
    retained_revision_id: str,
    expected_head: RecordHead,
    authorize: Callable[[Connection[Any], str, str, str], bool],
) -> bool:
    """Prove no assertion, entity, alias, or existing evidence changed.

    The caller supplies a revision with a previously admitted complete display.
    Only intervening publications that open evidence records qualify. The
    caller must revalidate source dependencies and live access before reuse.
    """
    space = expected_head.space_id
    target = expected_head.revision_id
    if retained_revision_id == target:
        return False
    with database._retained_record_snapshot() as conn:
        if authorize(conn, space, retained_revision_id, target) is not True:
            raise PermissionError("record display advance denied")
        try:
            retained = _retained_header(conn, space, retained_revision_id)
        except KnowledgeReadContextIntegrityError:
            # The old revision may no longer be retained.
            return False
        if retained is None or retained[2] != target:
            return False

        base, base_event, _ = retained
        events = conn.execute(
            """
            SELECT event_id, event_kind, target_revision_id, previous_revision_id
              FROM dungeonmind.knowledge_head_events
             WHERE space_id=%s AND event_id>%s
             ORDER BY event_id
             LIMIT %s
            """,
            (space, base_event, _MAX_EVENTS + 1),
        ).fetchall()
        if not events or len(events) > _MAX_EVENTS or events[-1]["target_revision_id"] != target:
            return False

        headers = []
        parent_id = base.revision_id
        openings = 0
        for event in events:
            if event["event_kind"] != "publish" or event["previous_revision_id"] != parent_id:
                return False
            child, step = _header(conn, space, event["target_revision_id"])
            if (
                not isinstance(child, RecordRevision)
                or step != event["event_id"]
                or child.parent_revision_id != parent_id
                or child.graph_schema != base.graph_schema
                or child.domain_contract_ref != base.domain_contract_ref
                or child.semantic_profile_ref != base.semantic_profile_ref
                or child.migration_origin_ref != base.migration_origin_ref
                or child.closed != 0
                or child.opened == 0
            ):
                return False
            openings += child.opened
            if openings > _MAX_OPENINGS:
                return False
            headers.append((step, child))
            parent_id = child.revision_id

        if _record_metadata(conn, headers[-1][1]) != expected_head:
            return False

        for step, child in headers:
            opened, closed = _endpoints(conn, space, step, child.opened, child.closed)
            if closed or any(kind != "evidence" for kind, _ in opened):
                return False
            receipts = conn.execute(
                _RECORD_RECEIPT_SELECT + "WHERE space_id=%s AND published_revision_id=%s LIMIT 2",
                (space, child.revision_id),
            ).fetchall()
            if len(receipts) != 1:
                raise PersistenceIntegrityError("expected one record display publication receipt")
            receipt = _verify_record_receipt_v2(receipts[0])
            intent = RecordPublicationIntent.from_plan(receipt.publication_id, child)
            intent.verify_header(receipt=receipt, revision=child)
            child.verify_change(
                expected_id=receipt.published_revision_id, opened=opened, closed=closed,
            )
        return True
