"""Read scoped display facts in an authorized, detached record copy."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.materialization import (
    NATIVE_AUDIENCE_GRAPH_SCHEMA,
    NATIVE_VNEXT_GRAPH_SCHEMA,
)
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.domain import Assertion, AssertionV2, EntityRefValue
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import RecordTransition, _header, _verify_transition
from .record_entity_history import _current_incident_claims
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


@dataclass(frozen=True, slots=True)
class CopiedRecordNodeSelection:
    allocation_id: str
    space_id: str
    revision_id: str
    node_id: str
    name_predicate: str


@dataclass(frozen=True, slots=True)
class CopiedRecordNode:
    names: dict[str, str]
    claims: tuple[Assertion | AssertionV2, ...]


@dataclass(frozen=True, slots=True)
class CopiedRecordAppendSelection:
    allocation_id: str
    space_id: str
    base_revision_id: str
    source: RecordPublicationIntent
    change: RecordPublicationIntent


def read_current_copied_record_appends(
    database: PostgresDatabase,
    *,
    selection: CopiedRecordAppendSelection,
    authorize: Callable[[Connection[Any], CopiedRecordAppendSelection], bool],
) -> tuple[RecordTransition, RecordTransition] | None:
    """Prove two consecutive insert-only publications in a completed detached copy."""
    pin = selection
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if (authorize(conn, pin) is not True
                or pin.source.space_id != pin.space_id or pin.change.space_id != pin.space_id):
            raise PermissionError("copied record append access denied")
        _require_allocation(conn, pin.allocation_id, pin.space_id)
        if not _native_copy_pin(conn, pin.space_id, pin.base_revision_id):
            return None
        head, head_step = _registered_header(conn, pin.space_id, None)
        if (not isinstance(head, RecordRevision)
                or head.revision_id != pin.change.expected_published_revision_id
                or head.parent_revision_id != pin.source.expected_published_revision_id
                or head.closed):
            return None
        source_header, source_step = _header(conn, pin.space_id, head.parent_revision_id)
        if (not isinstance(source_header, RecordRevision)
                or source_header.parent_revision_id != pin.base_revision_id
                or source_header.closed):
            return None
        base, base_step = _header(conn, pin.space_id, pin.base_revision_id)
        if not isinstance(base, RecordRevision):
            return None
        _require_copy_completion(conn, pin.space_id, base_step)
        events = conn.execute(
            """SELECT event_id FROM dungeonmind.knowledge_head_events
               WHERE space_id=%s AND event_id>%s AND event_id<=%s
               ORDER BY event_id LIMIT 3""",
            (pin.space_id, base_step, head_step),
        ).fetchall()
        # IDs are global, but row intervals move with the events in this copy.
        if [event["event_id"] for event in events] != [source_step, head_step]:
            return None

        source = _verify_transition(conn, pin.source, require_open=True)
        change = _verify_transition(conn, pin.change, require_open=True)
        if source is None or change is None:
            return None
        for revision in (source.revision, change.revision):
            if (revision.graph_schema != base.graph_schema
                    or revision.domain_contract_ref != base.domain_contract_ref
                    or revision.semantic_profile_ref != base.semantic_profile_ref
                    or revision.migration_origin_ref != base.migration_origin_ref):
                return None
        return source, change


def read_current_copied_record_node(
    database: PostgresDatabase,
    *,
    selection: CopiedRecordNodeSelection,
    authorize: Callable[[Connection[Any], CopiedRecordNodeSelection], bool],
) -> CopiedRecordNode | None:
    """Read a node and its exact incident claims at the native copy's current tip.

    This reads the detached copy's display rows. The caller must authorize
    source excerpts separately. A moved or legacy pin delegates to the caller.
    """
    pin = selection
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, pin) is not True:
            raise PermissionError("copied record node access denied")
        _require_allocation(conn, pin.allocation_id, pin.space_id)
        if not _native_copy_pin(conn, pin.space_id, pin.revision_id):
            return None
        revision, step = _registered_header(conn, pin.space_id, None)
        if revision.revision_id != pin.revision_id or not isinstance(revision, RecordRevision):
            return None
        _require_copy_completion(conn, pin.space_id, step)
        model: type[Assertion] | type[AssertionV2]
        if revision.graph_schema == NATIVE_AUDIENCE_GRAPH_SCHEMA:
            model = AssertionV2
        elif revision.graph_schema == NATIVE_VNEXT_GRAPH_SCHEMA:
            model = Assertion
        else:
            raise PersistenceIntegrityError("unexpected copied record node schema")

        claims: dict[str, Assertion | AssertionV2] = {}
        endpoints = {pin.node_id}
        for row in _current_incident_claims(conn, pin.space_id, pin.node_id):
            claim = model.model_validate(row["body"])
            target = claim.value.entity_id if isinstance(claim.value, EntityRefValue) else None
            if (
                row["record_id"] != claim.assertion_id
                or claim.assertion_id in claims
                or pin.node_id not in (claim.subject_entity_id, target)
            ):
                raise PersistenceIntegrityError("copied record incident claim differs")
            claims[claim.assertion_id] = claim
            endpoints.add(claim.subject_entity_id)
            if target is not None:
                endpoints.add(target)
        names = _names(conn, pin.space_id, step, frozenset(endpoints), pin.name_predicate)
        if claims and names.keys() != endpoints:
            raise PersistenceIntegrityError("copied record incident endpoint missing")
        return CopiedRecordNode(names, tuple(claims[key] for key in sorted(claims)))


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
        _require_allocation(conn, pin.allocation_id, space)
        if not _native_copy_pin(conn, space, pin.revision_id):
            return None
        head, step = _registered_header(conn, space, None)
        current = head.revision_id == pin.revision_id
        revision = head
        if not current:
            revision, step = _header(conn, space, pin.revision_id)
        if not isinstance(revision, RecordRevision):
            raise PersistenceIntegrityError("invalid copied record link revision")
        _require_copy_completion(conn, space, step)

        endpoints = frozenset((pin.source_id, pin.target_id))
        names = _names(conn, space, step, endpoints, pin.name_predicate)
        predicates = _predicates(conn, pin, step) if endpoints <= names.keys() else frozenset()
        return CopiedRecordLink(
            current, names.get(pin.source_id), names.get(pin.target_id), predicates,
        )


def _require_allocation(conn: Connection[Any], allocation_id: str, space: str) -> None:
    allocation = _read_space_provisioning_receipt(conn, f"native-world-copy:{allocation_id}")
    if allocation is None or allocation.space_id != space:
        raise PermissionError("copied record allocation differs")


def _native_copy_pin(conn: Connection[Any], space: str, revision_id: str) -> bool:
    row = conn.execute(
        """SELECT schema_version, retired_payload_sha256 IS NOT NULL AS retired
           FROM dungeonmind.knowledge_revisions WHERE space_id=%s AND revision_id=%s""",
        (space, revision_id),
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError("missing copied record revision")
    return row["schema_version"] != "dm_knowledge_revision_v1" and not row["retired"]


def _require_copy_completion(conn: Connection[Any], space: str, step: int) -> None:
    if not conn.execute(
        """SELECT 1 FROM dungeonmind.knowledge_publication_receipts p
           JOIN dungeonmind.knowledge_head_events e
             ON e.space_id=p.space_id AND e.target_revision_id=p.published_revision_id
           WHERE p.space_id=%s AND p.publication_id=%s
             AND e.event_kind='publish' AND e.event_id<=%s""",
        (space, _COMPLETE, step),
    ).fetchone():
        raise PersistenceIntegrityError("record revision precedes copy completion")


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
