"""Offline rehearsal of native history conversion on an isolated PostgreSQL copy.

One repeatable snapshot, one space, no persistent DDL or data writes. The temporary
tables are private to a fresh connection. Neither is a publication or read authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.builder import build_parsed_knowledge_revision
from ...application.vnext.materialization import decode_native_graph_payload
from ...domain.canonical import canonical_json
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .vnext_deletion import _load_graph
from .vnext_knowledge import _read_head, _read_revision, _read_revision_header

_KEYS = {
    "entities": "entity_id",
    "assertions": "assertion_id",
    "aliases": "alias_id",
    "evidence": "evidence_ref_id",
}


@dataclass(frozen=True)
class HistoryRehearsal:
    retained_revisions: int
    retired_revisions: int
    snapshot_records: int
    record_versions: int


def _lineage(conn: Connection[Any], space_id: str) -> list[str]:
    head = _read_head(conn, space_id)
    if head is None:
        raise PersistenceIntegrityError("no published head for history conversion")
    events = conn.execute(
        """
        SELECT e.event_kind, e.previous_revision_id, e.target_revision_id, r.parent_revision_id
        FROM dungeonmind.knowledge_head_events e
        JOIN dungeonmind.knowledge_revisions r
          ON r.space_id=e.space_id AND r.revision_id=e.target_revision_id
        WHERE e.space_id=%s ORDER BY e.event_id
        """,
        (space_id,),
    )
    previous = None
    ids: list[str] = []
    for event in events:
        if (
            event["event_kind"] != "publish"
            or event["previous_revision_id"] != previous
            or event["parent_revision_id"] != previous
        ):
            raise PersistenceIntegrityError("nonlinear publication history")
        previous = event["target_revision_id"]
        ids.append(previous)
    count = conn.execute(
        "SELECT count(*) AS n FROM dungeonmind.knowledge_revisions WHERE space_id=%s",
        (space_id,),
    ).fetchone()
    if (
        count is None
        or len(ids) != count["n"]
        or len(set(ids)) != len(ids)
        or previous != head.head_revision_id
    ):
        raise PersistenceIntegrityError("publication history coverage or head mismatch")
    return ids


def _create_tables(conn: Connection[Any]) -> None:
    conn.execute("""
        CREATE TEMP TABLE dm_versions (
            kind text COLLATE "C" NOT NULL,
            record_id text COLLATE "C" NOT NULL,
            start_at bigint NOT NULL,
            end_at bigint CHECK (end_at > start_at),
            position_override bigint,
            body jsonb NOT NULL,
            PRIMARY KEY (kind, record_id, start_at)
        ) ON COMMIT DROP
    """)
    conn.execute("""
        CREATE UNIQUE INDEX dm_current ON dm_versions (kind, record_id) WHERE end_at IS NULL
    """)
    conn.execute("""
        CREATE TEMP TABLE dm_incoming (
            kind text COLLATE "C" NOT NULL,
            record_id text COLLATE "C" NOT NULL,
            position_override bigint,
            body jsonb NOT NULL,
            PRIMARY KEY (kind, record_id)
        ) ON COMMIT DROP
    """)


def _stage(conn: Connection[Any], step: int, payload: dict[str, Any]) -> int:
    if payload.keys() != _KEYS.keys():
        raise PersistenceIntegrityError("unrecognized native graph fields")
    conn.execute("TRUNCATE pg_temp.dm_incoming")
    total = 0
    with conn.cursor().copy("COPY pg_temp.dm_incoming FROM STDIN") as stream:
        for kind, key in _KEYS.items():
            records = payload[kind]
            # Native encoders sort by ID. Preserve other historical array order
            # exactly without renumbering sorted records after an insertion.
            ids = [r[key] for r in records]
            ordered = ids == sorted(ids)
            for i, record in enumerate(records):
                stream.write_row((kind, ids[i], None if ordered else i, canonical_json(record)))
            total += len(ids)
    # jsonb equality merges 1 with 1.0, but their canonical fingerprints differ.
    conn.execute(
        """
        UPDATE pg_temp.dm_versions v SET end_at = %s
        WHERE end_at IS NULL AND NOT EXISTS (
            SELECT 1 FROM pg_temp.dm_incoming i
            WHERE i.kind=v.kind AND i.record_id=v.record_id
              AND i.position_override IS NOT DISTINCT FROM v.position_override
              AND i.body::text COLLATE "C" = v.body::text
        )
        """,
        (step,),
    )
    conn.execute(
        """
        INSERT INTO pg_temp.dm_versions (kind, record_id, start_at, position_override, body)
        SELECT i.kind, i.record_id, %s, i.position_override, i.body
        FROM pg_temp.dm_incoming i
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_temp.dm_versions v
            WHERE v.kind=i.kind AND v.record_id=i.record_id AND v.end_at IS NULL
        )
        """,
        (step,),
    )
    return total


def _export(conn: Connection[Any], step: int) -> dict[str, list[Any]]:
    graph: dict[str, list[Any]] = {kind: [] for kind in _KEYS}
    for row in conn.execute(
        """
        SELECT kind, record_id, body FROM pg_temp.dm_versions
        WHERE start_at <= %s AND (end_at IS NULL OR end_at > %s)
        ORDER BY kind, position_override, record_id
        """,
        (step, step),
    ):
        kind, body = row["kind"], row["body"]
        if body[_KEYS[kind]] != row["record_id"]:
            raise PersistenceIntegrityError("versioned record identity mismatch")
        graph[kind].append(body)
    return graph


def rehearse_history(database: PostgresDatabase, *, space_id: str) -> HistoryRehearsal:
    """Verify every retained export after all version intervals have been closed."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        ids = _lineage(conn, space_id)
        _create_tables(conn)
        retired: set[int] = set()
        total = 0
        for step, rid in enumerate(ids):
            stored = _read_revision(conn, space_id, rid)
            if stored is None:
                if step == len(ids) - 1 or not _read_revision_header(
                    conn, space_id, rid, retired_only=True
                ):
                    raise PersistenceIntegrityError("unavailable revision or retired head")
                _load_graph(conn, space_id, rid)  # Verify the residual digest only.
                retired.add(step)
                conn.execute(
                    "UPDATE pg_temp.dm_versions SET end_at=%s WHERE end_at IS NULL", (step,)
                )
                continue
            payload = stored.graph_payload
            build_parsed_knowledge_revision(
                stored.revision,
                decoded_content=decode_native_graph_payload(
                    payload, graph_schema=stored.revision.graph_schema
                ),
            )
            total += _stage(conn, step, payload)

        # Revisit earlier revisions after later edits. Checking only each current
        # head as we import would miss damage to closed intervals.
        for step, rid in enumerate(ids):
            exported = _export(conn, step)
            if step in retired:
                if any(exported.values()):
                    raise PersistenceIntegrityError("record interval spans retired history")
                continue
            original = _read_revision(conn, space_id, rid)
            if original is None or canonical_json(exported) != original._payload_json:
                raise PersistenceIntegrityError("historical canonical export mismatch")
        counts = conn.execute("SELECT count(*) AS n FROM pg_temp.dm_versions").fetchone()
        if counts is None:
            raise PersistenceIntegrityError("missing history version count")
        return HistoryRehearsal(len(ids) - len(retired), len(retired), total, counts["n"])
