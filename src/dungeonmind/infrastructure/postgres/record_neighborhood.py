"""Internal candidate selection. Neither row presence nor a match confers visibility."""

from typing import Any

from psycopg import Connection

# Separate probes let PostgreSQL use the two partial indexes even for a generic
# prepared plan. Omit incoming hits already selected by subject, including loops.
_INCIDENT_ASSERTIONS = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind='assertions' AND end_at IS NULL
      AND (body->>'subject_entity_id') COLLATE "C" = ANY(%(ids)s::text[])
    UNION ALL
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind='assertions' AND end_at IS NULL
      AND body#>>'{value,kind}'='entity_ref'
      AND (body#>>'{value,entity_id}') COLLATE "C" = ANY(%(ids)s::text[])
      AND ((body->>'subject_entity_id') COLLATE "C" = ANY(%(ids)s::text[])) IS NOT TRUE
"""


def _incident_assertions(
    conn: Connection[Any], space_id: str, entity_ids: frozenset[str]
) -> list[dict[str, Any]]:
    """Caller owns the authorized, pinned current read and must validate and admit these rows."""
    if not entity_ids:
        return []
    return conn.execute(
        _INCIDENT_ASSERTIONS, {"space": space_id, "ids": sorted(entity_ids)}
    ).fetchall()
