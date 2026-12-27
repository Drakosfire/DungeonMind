"""Check the exact publication behind a selected, admitted search witness."""

from collections.abc import Callable
from typing import Any

from psycopg import Connection

from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...application.vnext.search import SearchHit
from ...contracts.vnext.prospective import KnowledgeProspectivePublicationResult
from ...contracts.vnext.publication import KnowledgePublicationReceiptV2
from ...domain.errors import PersistenceIntegrityError
from .database import _ScopedReadTransactions
from .record_append import _header, _verify_transition
from .record_result_proof import _bound_result, _legacy_proof


def _result_bodies(
    conn: Connection[Any], result: KnowledgeProspectivePublicationResult, event: int
) -> dict[tuple[str, str], Any]:
    bodies = {}
    for kind, collection in (("entity", "entities"), ("assertion", "assertions")):
        ids = [row.durable_id for row in result.results if row.result_kind == kind]
        if ids:
            for row in conn.execute(
                """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind=%s AND record_id=ANY(%s::text[])
                     AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
                (result.space_id, collection, ids, event, event),
            ):
                bodies[kind, row["record_id"]] = row["body"]
    return bodies


def _publication(
    conn: Connection[Any],
    space: str,
    event: int,
    publication: str,
) -> KnowledgeProspectivePublicationResult | None:
    checked = _checked_allocation(conn, space, event, publication)
    return None if checked is None else checked[0]


def _checked_allocation(
    conn: Connection[Any],
    space: str,
    event: int,
    publication: str,
) -> tuple[KnowledgeProspectivePublicationResult, KnowledgePublicationReceiptV2 | None] | None:
    """Retain the verified native receipt alongside the result, if record-authored."""
    row = conn.execute(
        """SELECT p.published_revision_id,r.conversion_sha256,r.publication_id AS companion
           FROM dungeonmind.knowledge_publication_receipts p
           LEFT JOIN dungeonmind.knowledge_prospective_publication_results r
             USING(space_id,publication_id)
           WHERE p.space_id=%s AND p.publication_id=%s""",
        (space, publication),
    ).fetchone()
    if row is None:
        return None
    if row["companion"] is None:
        raise PersistenceIntegrityError("missing search publication companion")
    result = _bound_result(conn, space, publication)
    if result.published_revision_id != row["published_revision_id"]:
        raise PersistenceIntegrityError("search publication child mismatch")
    child, step = _header(conn, space, result.published_revision_id)
    if step > event:
        raise PersistenceIntegrityError("search publication after selected revision")
    if isinstance(child, RecordRevision):
        stored = _verify_transition(
            conn,
            RecordPublicationIntent.from_plan(publication, child),
            verified_header=(child, step),
        )
        expected = {
            ("entities" if item.result_kind == "entity" else "assertions", item.durable_id)
            for item in result.results
        }
        if (
            stored is None
            or stored.revision != child
            or stored.closed
            or stored.opened.keys() != expected
            or row["conversion_sha256"] is not None
            or result.prospective_request_sha256 != child.command_sha256
        ):
            raise PersistenceIntegrityError("search publication bindings differ from append")
        return result, stored.receipt
    if row["conversion_sha256"] != _legacy_proof(
        conn, child, result, _result_bodies(conn, result, step)
    ):
        raise PersistenceIntegrityError("search publication conversion proof mismatch")
    return result, None


def _publication_reader(
    conn: Connection[Any],
    space: str,
    event: int,
    hits: tuple[SearchHit, ...],
    display: tuple[str, ...],
) -> Callable[[str, str], str | None]:
    scope = _ScopedReadTransactions(conn)
    allowed = {
        row.assertion_id
        for hit in hits
        if hit.entity.entity_id in display
        for row in hit.admitted_match_assertions
    }
    cache: dict[str, KnowledgeProspectivePublicationResult | None] = {}

    def verify(publication_id: str, assertion_id: str) -> str | None:
        if assertion_id not in allowed:
            raise PermissionError("search publication witness outside selection")
        with scope.transaction() as current:
            if publication_id not in cache:
                cache[publication_id] = _publication(current, space, event, publication_id)
            result = cache[publication_id]
            if result is None or not any(
                item.result_kind == "assertion" and item.durable_id == assertion_id
                for item in result.results
            ):
                return None
            return result.published_revision_id

    return verify
