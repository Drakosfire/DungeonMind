"""Internal exclusivity check. The caller must authorize and verify the original records."""

from collections.abc import Callable
from typing import Any

from psycopg import Connection

from ...contracts.vnext.knowledge import KnowledgeRevision
from .database import PostgresDatabase
from .record_append import _header
from .record_head import _registered_header
from .record_neighborhood import _read_snapshot

_SPANS = """
    SELECT record_id FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind='evidence' AND {visible}
      AND (body->'source_artifact_id') @> to_jsonb(%(artifact)s::text)
      AND (body->'source_revision_id') @> to_jsonb(%(revision)s::text)
    LIMIT 2
"""

_USERS = """
    SELECT kind,record_id FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind IN ('entities','aliases','assertions') AND {visible}
      AND (coalesce(body->'evidence_ref_ids','[]'::jsonb) ||
           coalesce(body#>'{{metadata,evidence_ref_ids}}','[]'::jsonb))
          @> jsonb_build_array(%(reference)s::text)
    LIMIT 2
"""


def _exclusive_record_support(
    conn: Connection[Any],
    *,
    space_id: str,
    source_artifact_id: str,
    source_revision_id: str,
    evidence_ref_id: str,
    assertion_id: str,
    event: int | None = None,
) -> bool:
    """Require exactly one visible evidence record and one visible user of that record.

    Only use under a stable World head. Check all users, including hidden ones.
    This does not prove the edge's identity, admission or unchanged contents.
    """
    visible = (
        "end_at IS NULL"
        if event is None
        else ("start_at <= %(event)s AND (end_at IS NULL OR end_at > %(event)s)")
    )
    params = dict(
        space=space_id,
        artifact=source_artifact_id,
        revision=source_revision_id,
        reference=evidence_ref_id,
        event=event,
    )
    spans = conn.execute(_SPANS.format(visible=visible), params).fetchall()
    if spans != [{"record_id": evidence_ref_id}]:
        return False
    users = conn.execute(_USERS.format(visible=visible), params).fetchall()
    return users == [{"kind": "assertions", "record_id": assertion_id}]


def converted_support_is_exclusive(
    database: PostgresDatabase,
    *,
    space_id: str,
    expected_head: str,
    original_revision_id: str,
    original_graph_sha256: str,
    source_artifact_id: str,
    source_revision_id: str,
    evidence_ref_id: str,
    assertion_id: str,
    authorize: Callable[[Connection[Any], str, str, str], bool],
) -> bool:
    """Check one conversion-era Undo. The caller verifies the receipt, admission
    and source bytes separately and fences withdrawal on the same head.
    """
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, original_revision_id, expected_head) is not True:
            raise PermissionError("converted support access denied")
        _registered_header(conn, space_id, expected_head)
        original, event = _header(conn, space_id, original_revision_id)
        if (
            not isinstance(original, KnowledgeRevision)
            or original.graph_payload_sha256 != original_graph_sha256
        ):
            return False
        # Require the same uninterrupted versions. A later reuse of an identifier
        # must not allow withdrawal of a replacement relationship or span.
        rows = conn.execute(
            """SELECT kind,record_id FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND start_at<=%s AND end_at IS NULL
                 AND ((kind='assertions' AND record_id=%s)
                      OR (kind='evidence' AND record_id=%s))""",
            (space_id, event, assertion_id, evidence_ref_id),
        ).fetchall()
        if len(rows) != 2 or {(row["kind"], row["record_id"]) for row in rows} != {
            ("assertions", assertion_id),
            ("evidence", evidence_ref_id),
        }:
            return False
        return all(
            _exclusive_record_support(
                conn,
                space_id=space_id,
                source_artifact_id=source_artifact_id,
                source_revision_id=source_revision_id,
                evidence_ref_id=evidence_ref_id,
                assertion_id=assertion_id,
                event=position,
            )
            for position in (event, None)
        )
