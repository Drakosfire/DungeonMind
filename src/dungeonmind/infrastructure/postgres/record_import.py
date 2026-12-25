"""Convert one locked snapshot history on an isolated copy. Never serve staged rows."""

from __future__ import annotations

from typing import Any

from psycopg import Connection

from ...domain.canonical import canonical_json, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .relational_history import _KEYS, HistoryRehearsal, _lineage, _rehearse
from .vnext_deletion import _load_graph
from .vnext_knowledge import _read_head, _read_revision, _read_revision_header


def _require_head(conn: Connection[Any], space_id: str, expected: str) -> None:
    head = _read_head(conn, space_id)
    if head is None or head.head_revision_id != expected:
        raise PersistenceIntegrityError("unexpected record import head")


def _check_intervals(conn: Connection[Any], space_id: str) -> None:
    # jsonb equality treats 1 and 1.0 as equal. Compare the textual representation
    # of both jsonb columns from this server, including closed historical versions.
    if conn.execute(
        """
        WITH imported AS (
            SELECT kind, record_id, start_at, end_at, position_override, body::text AS payload
            FROM dungeonmind.knowledge_record_versions WHERE space_id=%s
        ), staged AS (
            SELECT kind, record_id, start_at, end_at, position_override, body::text AS payload
            FROM pg_temp.dm_versions
        )
        SELECT 1 FROM staged s FULL JOIN imported i USING (kind, record_id, start_at)
        WHERE s.payload IS DISTINCT FROM i.payload OR s.end_at IS DISTINCT FROM i.end_at
           OR s.position_override IS DISTINCT FROM i.position_override
        LIMIT 1
        """,
        (space_id,),
    ).fetchone():
        raise PersistenceIntegrityError("stored record intervals differ from rehearsal")


def import_record_history(
    database: PostgresDatabase, *, space_id: str, expected_head_revision_id: str
) -> HistoryRehearsal:
    """Stage one verified history atomically. Repeating the same import checks it in place."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        # No implicit space creation. Deletion and publication take this lock
        # before changing any revisions. The importer never takes the source epoch.
        if not conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE",
            (space_id,),
        ).fetchone():
            raise PersistenceIntegrityError("missing record import space")
        _require_head(conn, space_id, expected_head_revision_id)
        report = _rehearse(conn, space_id)
        if not conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_record_versions WHERE space_id=%s LIMIT 1",
            (space_id,),
        ).fetchone():
            conn.execute(
                """
                INSERT INTO dungeonmind.knowledge_record_versions
                    (space_id, space_key, kind, record_id, start_at, end_at,
                     position_override, body)
                SELECT %s, %s, kind, record_id, start_at, end_at, position_override, body
                FROM pg_temp.dm_versions
                """,
                (space_id, sha256_text(space_id)),
            )
        _check_intervals(conn, space_id)
        _require_head(conn, space_id, expected_head_revision_id)
        return report


def _export_import(conn: Connection[Any], space_id: str, step: int) -> dict[str, list[Any]]:
    graph: dict[str, list[Any]] = {kind: [] for kind in _KEYS}
    for row in conn.execute(
        """
        SELECT kind, record_id, body FROM dungeonmind.knowledge_record_versions
        WHERE space_id=%s AND start_at <= %s AND (end_at IS NULL OR end_at > %s)
        ORDER BY kind, position_override, record_id
        """,
        (space_id, step, step),
    ):
        kind, body = row["kind"], row["body"]
        if body[_KEYS[kind]] != row["record_id"]:
            raise PersistenceIntegrityError("stored record identity mismatch")
        graph[kind].append(body)
    return graph


def verify_record_import(
    database: PostgresDatabase, *, space_id: str, expected_head_revision_id: str
) -> HistoryRehearsal:
    """Reopen the persisted intervals and verify all exports against the pinned original."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        _require_head(conn, space_id, expected_head_revision_id)
        positions = _lineage(conn, space_id)
        total = retired = 0
        for step, rid in positions:
            graph = _export_import(conn, space_id, step)
            original = _read_revision(conn, space_id, rid)
            if original is None:
                if step == positions[-1][0] or not _read_revision_header(
                    conn, space_id, rid, retired_only=True
                ):
                    raise PersistenceIntegrityError("unavailable revision or retired head")
                _load_graph(conn, space_id, rid)
                if any(graph.values()):
                    raise PersistenceIntegrityError("stored record spans retired history")
                retired += 1
            else:
                if canonical_json(graph) != original._payload_json:
                    raise PersistenceIntegrityError("stored historical canonical export mismatch")
                total += sum(map(len, graph.values()))
        count = conn.execute(
            "SELECT count(*) AS n FROM dungeonmind.knowledge_record_versions WHERE space_id=%s",
            (space_id,),
        ).fetchone()
        if count is None:
            raise PersistenceIntegrityError("missing stored record count")
        return HistoryRehearsal(len(positions) - retired, retired, total, count["n"])
