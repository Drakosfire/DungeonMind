"""Read an exact directed pair in an authorized, detached record copy."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.record_revision import RecordRevision
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import _header
from .record_head import _registered_header
from .record_literal import _subject_strings_at
from .record_world_copy import _COMPLETE
from .vnext_knowledge import _read_space_provisioning_receipt


@dataclass(frozen=True, slots=True)
class CopiedRecordLinkSelection:
    allocation_id: str
    space_id: str
    revision_id: str
    source_id: str
    target_id: str
    name_predicate: str


@dataclass(frozen=True, slots=True)
class CopiedRecordLink:
    current: bool
    source_name: str | None
    target_name: str | None
    predicates: frozenset[str]


def read_copied_record_link(
    database: PostgresDatabase,
    *,
    selection: CopiedRecordLinkSelection,
    authorize: Callable[[Connection[Any], CopiedRecordLinkSelection], bool],
) -> CopiedRecordLink | None:
    """Look up the two display names and existing predicates for one direction.

    The host authorizes access to the completed copy, whose copied rows already
    passed audience selection. This reader grants no access to the source World
    or source documents. Legacy and retired pins delegate to existing recovery.
    """
    pin = selection
    space = pin.space_id
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, pin) is not True:
            raise PermissionError("copied record link access denied")
        allocation_key = f"native-world-copy:{pin.allocation_id}"
        allocation = _read_space_provisioning_receipt(conn, allocation_key)
        if allocation is None or allocation.space_id != space:
            raise PermissionError("copied record link allocation differs")
        row = conn.execute(
            """SELECT schema_version, retired_payload_sha256 IS NOT NULL AS retired
               FROM dungeonmind.knowledge_revisions WHERE space_id=%s AND revision_id=%s""",
            (space, pin.revision_id),
        ).fetchone()
        if row is None:
            raise PersistenceIntegrityError("missing copied record link revision")
        if row["schema_version"] == "dm_knowledge_revision_v1" or row["retired"]:
            return None
        head, step = _registered_header(conn, space, None)
        current = head.revision_id == pin.revision_id
        revision = head
        if not current:
            revision, step = _header(conn, space, pin.revision_id)
        if not isinstance(revision, RecordRevision):
            raise PersistenceIntegrityError("invalid copied record link revision")
        if not conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_publication_receipts p
               JOIN dungeonmind.knowledge_head_events e
                 ON e.space_id=p.space_id AND e.target_revision_id=p.published_revision_id
               WHERE p.space_id=%s AND p.publication_id=%s
                 AND e.event_kind='publish' AND e.event_id<=%s""",
            (space, _COMPLETE, step),
        ).fetchone():
            raise PersistenceIntegrityError("copied record link precedes copy completion")

        endpoints = frozenset((pin.source_id, pin.target_id))
        names = _names(conn, space, step, endpoints, pin.name_predicate)
        predicates = _predicates(conn, pin, step) if endpoints <= names.keys() else frozenset()
        return CopiedRecordLink(
            current, names.get(pin.source_id), names.get(pin.target_id), predicates,
        )


def _names(
    conn: Connection[Any], space: str, step: int, endpoints: frozenset[str], predicate: str,
) -> dict[str, str]:
    entities = {
        row["record_id"] for row in conn.execute(
            """SELECT record_id FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='entities' AND record_id=ANY(%s)
                 AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
            (space, sorted(endpoints), step, step),
        )
    }
    names: dict[str, str] = {}
    rows = _subject_strings_at(conn, space, step, frozenset(entities), predicate)
    # The v2 export orders assertions by ID. The guest display uses the last
    # matching name from that order.
    for row in sorted(rows, key=lambda candidate: candidate["record_id"]):
        body = row["body"]
        if row["record_id"] != body.get("assertion_id"):
            raise PersistenceIntegrityError("copied record name identity differs")
        names[body["subject_entity_id"]] = body["value"]["value"]
    if names.keys() != entities:
        raise PersistenceIntegrityError("copied record endpoint has no name")
    return names


def _predicates(
    conn: Connection[Any], pin: CopiedRecordLinkSelection, step: int,
) -> frozenset[str]:
    rows = conn.execute(
        """SELECT DISTINCT body->>'predicate' AS predicate
           FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='assertions'
             AND (body->>'subject_entity_id') COLLATE "C"=%s
             AND body#>>'{value,kind}'='entity_ref'
             AND (body#>>'{value,entity_id}') COLLATE "C"=%s
             AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
        (pin.space_id, pin.source_id, pin.target_id, step, step),
    )
    predicates = frozenset(row["predicate"] for row in rows)
    if None in predicates:
        raise PersistenceIntegrityError("copied record link has no predicate")
    return predicates
