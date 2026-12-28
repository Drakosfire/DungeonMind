"""Current and retained metadata for a registered record-backed World."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.errors import (
    KnowledgeReadContextIntegrityError,
    KnowledgeStaleParentRevisionError,
)
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.application.vnext.records import ParsedDomainContractRef, ParsedSemanticProfileRef
from dungeonmind.contracts.vnext.knowledge import KnowledgeHead, KnowledgeRevision
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_append import _header
from .vnext_knowledge import _read_head


@dataclass(frozen=True, slots=True)
class RecordHead:
    space_id: str
    revision_id: str
    graph_schema: str
    domain_contract_ref: ParsedDomainContractRef
    semantic_profile_ref: ParsedSemanticProfileRef
    source_epoch: int


@dataclass(frozen=True, slots=True)
class RecordGraphCounts:
    """Counts for one authorized current revision."""

    space_id: str
    revision_id: str
    entities: int
    assertions: int
    aliases: int
    evidence: int
    relationships: int


def _registered_header(
    conn: Connection[Any],
    space_id: str,
    expected_parent_revision_id: str | None,
    *,
    verified_header: tuple[RecordRevision, int] | None = None,
) -> tuple[KnowledgeRevision | RecordRevision, int]:
    head = _read_head(conn, space_id)
    if expected_parent_revision_id is not None and (
        head is None or head.head_revision_id != expected_parent_revision_id
    ):
        raise KnowledgeStaleParentRevisionError(
            space_id=space_id,
            expected_parent_revision_id=expected_parent_revision_id,
            actual_head_revision_id=head.head_revision_id if head else None,
        )
    if head is None:
        raise PersistenceIntegrityError("missing record head")
    return _verify_registered_header(conn, head, verified_header=verified_header)


def _verify_registered_header(
    conn: Connection[Any],
    head: KnowledgeHead,
    *,
    verified_header: tuple[RecordRevision, int] | None = None,
) -> tuple[KnowledgeRevision | RecordRevision, int]:
    """Check the live tip, reusing its header when verified on this connection."""
    parent: KnowledgeRevision | RecordRevision
    if (
        verified_header is not None
        and verified_header[0].space_id == head.space_id
        and verified_header[0].revision_id == head.head_revision_id
    ):
        parent, step = verified_header
    else:
        parent, step = _header(conn, head.space_id, head.head_revision_id)
    if (
        parent.created_at != head.updated_at
        or not conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_graph_storage g
               JOIN dungeonmind.knowledge_head_events tip ON tip.space_id=g.space_id
               WHERE g.space_id=%s AND g.record_backed
                 AND tip.event_id=%s AND tip.occurred_at=%s AND NOT EXISTS (
                   SELECT FROM dungeonmind.knowledge_head_events e
                   WHERE e.space_id=g.space_id AND e.event_id>%s
               )""",
            (head.space_id, step, parent.created_at, step),
        ).fetchone()
    ):
        raise PersistenceIntegrityError("invalid current record parent")
    return parent, step


def _current_record_parent(
    conn: Connection[Any], space_id: str, expected_parent_revision_id: str | None
) -> RecordRevision:
    """After source admission the parent must carry a record proof."""
    parent, _ = _registered_header(conn, space_id, expected_parent_revision_id)
    if not isinstance(parent, RecordRevision):
        raise PersistenceIntegrityError("invalid current record parent")
    return parent


def read_record_head_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    expected_revision_id: str | None,
    authorize: Callable[[Connection[Any], str, str | None], bool],
) -> RecordHead | None:
    """Select a current read path. Only a retained v1 snapshot can return None.

    Migration 0037 ties the payload null bit to the registered storage
    format. Checking it on the pinned row also works on older snapshot
    schemas. No graph bytes cross the connection. Conversion can preserve
    a revision ID, so callers must not cache this decision by revision.
    """
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, space_id, expected_revision_id) is not True:
            raise PermissionError("record head access denied")
        parent = _record_header_if_active(conn, space_id, expected_revision_id)
        return None if parent is None else _record_metadata(conn, parent)


def _record_header_if_active(
    conn: Connection[Any], space_id: str, expected_revision_id: str | None
) -> KnowledgeRevision | RecordRevision | None:
    """The caller authorizes the selection before checking storage and recency."""
    row = conn.execute(
        """SELECT h.head_revision_id, h.updated_at, r.schema_version,
                  r.graph_payload IS NOT NULL AS has_snapshot
           FROM dungeonmind.knowledge_heads h
           JOIN dungeonmind.knowledge_revisions r
             ON r.space_id=h.space_id AND r.revision_id=h.head_revision_id
           WHERE h.space_id=%s AND h.schema_version='dm_knowledge_head_v1'
             AND r.retired_payload_sha256 IS NULL""",
        (space_id,),
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError("missing graph head or current revision")
    current = row["head_revision_id"]
    if expected_revision_id is not None and current != expected_revision_id:
        raise KnowledgeStaleParentRevisionError(
            space_id=space_id,
            expected_parent_revision_id=expected_revision_id,
            actual_head_revision_id=current,
        )
    if row["has_snapshot"]:
        if row["schema_version"] != "dm_knowledge_revision_v1":
            raise PersistenceIntegrityError("unexpected snapshot revision")
        return None
    head = KnowledgeHead(space_id=space_id, head_revision_id=current, updated_at=row["updated_at"])
    parent, _ = _verify_registered_header(conn, head)
    return parent


def read_record_head(
    database: PostgresDatabase,
    *,
    space_id: str,
    expected_revision_id: str | None,
    authorize: Callable[[Connection[Any], str, str | None], bool],
) -> RecordHead:
    """Select metadata only. An explicit None asks for the current head without a pin."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, space_id, expected_revision_id) is not True:
            raise PermissionError("record head access denied")
        return _read_record_head(conn, space_id, expected_revision_id)


def read_current_record_graph_counts_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    expected_revision_id: str | None,
    authorize: Callable[[Connection[Any], str, str | None], bool],
) -> RecordGraphCounts | None:
    """Read capacity facts from the same snapshot as the checked record head."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, space_id, expected_revision_id) is not True:
            raise PermissionError("record graph counts access denied")
        revision = _record_header_if_active(conn, space_id, expected_revision_id)
        if revision is None:
            return None
        row = conn.execute(
            """SELECT count(*) FILTER (WHERE kind='entities') AS entities,
                      count(*) FILTER (WHERE kind='assertions') AS assertions,
                      count(*) FILTER (WHERE kind='aliases') AS aliases,
                      count(*) FILTER (WHERE kind='evidence') AS evidence,
                      count(*) FILTER (WHERE kind='assertions'
                        AND body#>>'{value,kind}'='entity_ref') AS relationships
               FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND end_at IS NULL""",
            (space_id,),
        ).fetchone()
        assert row is not None
        return RecordGraphCounts(space_id=space_id, revision_id=revision.revision_id, **row)


def _read_record_head(
    conn: Connection[Any], space_id: str, expected_revision_id: str | None
) -> RecordHead:
    """The caller must first authorize the selection in this transaction."""
    parent, _ = _registered_header(conn, space_id, expected_revision_id)
    return _record_metadata(conn, parent)


def _record_metadata(
    conn: Connection[Any], parent: KnowledgeRevision | RecordRevision
) -> RecordHead:
    """Read current source authority even when the graph revision is historical."""
    row = conn.execute(
        "SELECT epoch FROM dungeonmind.knowledge_native_source_authority WHERE singleton_id=1"
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError("native source epoch missing")
    return RecordHead(
        parent.space_id,
        parent.revision_id,
        parent.graph_schema,
        ParsedDomainContractRef(
            **parent.domain_contract_ref.model_dump(exclude={"schema_version"})
        ),
        ParsedSemanticProfileRef(
            **parent.semantic_profile_ref.model_dump(exclude={"schema_version"})
        ),
        row["epoch"],
    )


def read_retained_record_metadata_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    authorize: Callable[[Connection[Any], str, str], bool],
) -> RecordHead | None:
    """Resolve one authorized revision, even after a later publication.

    Only a retained snapshot delegates to the snapshot reader. The source
    epoch is current. This grants neither fact access nor permission to write.
    """
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, space_id, revision_id) is not True:
            raise PermissionError("retained record metadata access denied")
        selected = _retained_metadata(conn, space_id, revision_id)
        return None if selected is None else selected[2]


def _retained_metadata(
    conn: Connection[Any], space_id: str, revision_id: str
) -> tuple[KnowledgeRevision | RecordRevision, int, RecordHead] | None:
    """The caller must authorize this exact pin on the same read snapshot."""
    selected = _retained_header(conn, space_id, revision_id)
    if selected is None:
        return None
    revision, event, _ = selected
    return revision, event, _record_metadata(conn, revision)


def _retained_header(
    conn: Connection[Any], space_id: str, revision_id: str
) -> tuple[KnowledgeRevision | RecordRevision, int, str] | None:
    """Return the selected header, its event, and the verified current revision ID."""
    row = conn.execute(
        """SELECT schema_version, graph_payload IS NOT NULL AS has_snapshot
           FROM dungeonmind.knowledge_revisions
           WHERE space_id=%s AND revision_id=%s AND retired_payload_sha256 IS NULL""",
        (space_id, revision_id),
    ).fetchone()
    if row is None:
        raise KnowledgeReadContextIntegrityError("missing retained graph revision")
    if row["has_snapshot"]:
        if row["schema_version"] != "dm_knowledge_revision_v1":
            raise PersistenceIntegrityError("unexpected snapshot revision")
        return None
    revision, event = _registered_header(conn, space_id, None)
    current_id = revision.revision_id
    if current_id != revision_id:
        revision, event = _header(conn, space_id, revision_id)
    return revision, event, current_id
