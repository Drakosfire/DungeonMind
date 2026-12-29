"""Internal interval candidates. Visibility requires subsequent Core admission."""

from typing import Any

from psycopg import Connection

from ._assertion_rows import _AssertionRowCache, _fetch_assertion_rows

_SUBJECT = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE kind='assertions' AND (body->>'subject_entity_id') COLLATE "C"=%(entity)s
"""
_RELATED = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE kind='assertions' AND (body->>'subject_entity_id') COLLATE "C"=ANY(%(ids)s::text[])
"""
_RELATED_INCOMING = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE kind='assertions' AND body#>>'{value,kind}'='entity_ref'
      AND (body#>>'{value,entity_id}') COLLATE "C"=ANY(%(ids)s::text[])
      AND (body->>'subject_entity_id') COLLATE "C"<>ALL(%(ids)s::text[])
"""
_INCOMING = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE kind='assertions' AND body#>>'{value,kind}'='entity_ref'
      AND (body#>>'{value,entity_id}') COLLATE "C"=%(entity)s
      AND (body->>'subject_entity_id') COLLATE "C"<>%(entity)s
"""
_ALIASES = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE kind='aliases' AND (body->>'entity_id') COLLATE "C"=%(entity)s
"""
_INTERVAL = """
    AND space_id=%(space)s AND start_at<=%(event)s AND (end_at IS NULL OR end_at>%(event)s)
"""
_CURRENT = " AND space_id=%(space)s AND end_at IS NULL"


def _current_incident_claims(
    conn: Connection[Any], space: str, entity: str,
) -> list[dict[str, Any]]:
    """Select both directions at the verified tip, with self-loops appearing once."""
    return conn.execute(
        _SUBJECT + _CURRENT + " UNION ALL " + _INCOMING + _CURRENT,
        {"space": space, "entity": entity},
    ).fetchall()


def _entity_candidates(
    conn: Connection[Any], space: str, event: int, entity: str, *, complete: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A self-loop belongs to both directions and is selected once as a subject."""
    params = dict(space=space, event=event, entity=entity)
    claims = conn.execute(_SUBJECT + _INTERVAL, params).fetchall()
    if not complete:
        return claims, []
    claims.extend(conn.execute(_INCOMING + _INTERVAL, params).fetchall())
    return claims, conn.execute(_ALIASES + _INTERVAL, params).fetchall()


def _related_subjects(
    conn: Connection[Any], space: str, event: int, ids: tuple[str, ...]
) -> list[dict[str, Any]]:
    if not ids:
        return []
    return _fetch_assertion_rows(
        conn, _RELATED + _INTERVAL, dict(space=space, event=event, ids=list(ids))
    )


def _related_claims(
    conn: Connection[Any],
    space: str,
    event: int,
    ids: tuple[str, ...],
    assertion_cache: _AssertionRowCache | None,
) -> list[dict[str, Any]]:
    if not ids:
        return []
    # Internal edges (including self loops) are already in the subject set.
    statement = _RELATED + _INTERVAL + " UNION ALL " + _RELATED_INCOMING + _INTERVAL
    params = dict(space=space, event=event, ids=list(ids))
    if assertion_cache is None:
        return _fetch_assertion_rows(conn, statement, params)
    return assertion_cache.select(conn, statement, params)
