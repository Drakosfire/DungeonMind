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
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...domain.canonical import canonical_json, canonical_sha256, sha256_text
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


def _lineage(conn: Connection[Any], space_id: str) -> list[tuple[int, str]]:
    head = _read_head(conn, space_id)
    if head is None:
        raise PersistenceIntegrityError("no published head for history conversion")
    events = conn.execute(
        """
        SELECT e.event_id, e.event_kind, e.previous_revision_id, e.target_revision_id,
               r.parent_revision_id
        FROM dungeonmind.knowledge_head_events e
        JOIN dungeonmind.knowledge_revisions r
          ON r.space_id=e.space_id AND r.revision_id=e.target_revision_id
        WHERE e.space_id=%s ORDER BY e.event_id
        """,
        (space_id,),
    )
    previous = None
    positions: list[tuple[int, str]] = []
    for event in events:
        if (
            event["event_kind"] != "publish"
            or event["previous_revision_id"] != previous
            or event["parent_revision_id"] != previous
        ):
            raise PersistenceIntegrityError("nonlinear publication history")
        previous = event["target_revision_id"]
        positions.append((event["event_id"], previous))
    count = conn.execute(
        "SELECT count(*) AS n FROM dungeonmind.knowledge_revisions WHERE space_id=%s",
        (space_id,),
    ).fetchone()
    if (
        count is None
        or len(positions) != count["n"]
        or len({rid for _, rid in positions}) != len(positions)
        or previous != head.head_revision_id
    ):
        raise PersistenceIntegrityError("publication history coverage or head mismatch")
    return positions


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
    conn.execute("CREATE INDEX dm_opened ON dm_versions (start_at)")
    conn.execute("CREATE INDEX dm_closed ON dm_versions (end_at) WHERE end_at IS NOT NULL")
    conn.execute("""
        CREATE TEMP TABLE dm_incoming (
            kind text COLLATE "C" NOT NULL,
            record_id text COLLATE "C" NOT NULL,
            position_override bigint,
            body jsonb NOT NULL,
            PRIMARY KEY (kind, record_id)
        ) ON COMMIT DROP
    """)


# An interval endpoint is identified by collection, ID, optional historical
# position and canonical content. Never compare jsonb numbers by value alone.
_Versions = dict[tuple[str, str], tuple[int | None, str]]


@dataclass(frozen=True)
class _ChangeProof:
    opened: int
    closed: int
    digest: str


def _proof(revision: KnowledgeRevision, *, opened: _Versions, closed: _Versions) -> _ChangeProof:
    """Bind the exact set of endpoints to a verified historical publication."""
    digest = canonical_sha256(
        {
            "schema": "dm_record_change_proof_v1",
            "space_id": revision.space_id,
            "parent_revision_id": revision.parent_revision_id,
            "revision_id": revision.revision_id,
            "operation_ids": revision.operation_ids,
            "opened": sorted(opened.items()),
            "closed": sorted(closed.items()),
        }
    )
    return _ChangeProof(len(opened), len(closed), digest)


def _expected(revision: KnowledgeRevision, before: _Versions, after: _Versions) -> _ChangeProof:
    # Only the offline importer sees both snapshots. A writer already knows
    # which records it intends to open and close.
    return _proof(
        revision,
        opened={k: v for k, v in after.items() if before.get(k) != v},
        closed={k: v for k, v in before.items() if after.get(k) != v},
    )


_ENDPOINTS = """
    (SELECT true AS opened, kind, record_id, position_override, body
     FROM pg_temp.dm_versions WHERE start_at=%s LIMIT %s)
    UNION ALL
    (SELECT false, kind, record_id, position_override, body
     FROM pg_temp.dm_versions WHERE end_at=%s LIMIT %s)
"""


def _read_change(
    conn: Connection[Any], step: int, *, opening: int, closing: int
) -> tuple[_Versions, _Versions]:
    """Read at most the pinned counts plus one sentinel per direction."""
    opened: _Versions = {}
    closed: _Versions = {}
    for row in conn.execute(_ENDPOINTS, (step, opening + 1, step, closing + 1)):
        versions = opened if row["opened"] else closed
        key = (row["kind"], row["record_id"])
        if key in versions:
            raise PersistenceIntegrityError("duplicate record endpoint")
        versions[key] = (row["position_override"], canonical_sha256(row["body"]))
    return opened, closed


def _verify_record_revision(
    conn: Connection[Any], step: int, revision: RecordRevision, *, expected_id: str
) -> None:
    if revision.revision_id != expected_id:
        raise PersistenceIntegrityError("record revision identity mismatch")
    opened, closed = _read_change(conn, step, opening=revision.opened, closing=revision.closed)
    revision.verify_change(expected_id=expected_id, opened=opened, closed=closed)


def _verify_change(
    conn: Connection[Any], step: int, revision: KnowledgeRevision, expected: _ChangeProof
) -> None:
    """Check both indexed endpoint sets, including one sentinel for unexpected rows."""
    opened, closed = _read_change(conn, step, opening=expected.opened, closing=expected.closed)
    if _proof(revision, opened=opened, closed=closed) != expected:
        raise PersistenceIntegrityError("record change proof mismatch")


def _stage(conn: Connection[Any], step: int, payload: dict[str, Any]) -> _Versions:
    if payload.keys() != _KEYS.keys():
        raise PersistenceIntegrityError("unrecognized native graph fields")
    conn.execute("TRUNCATE pg_temp.dm_incoming")
    versions: _Versions = {}
    with conn.cursor().copy("COPY pg_temp.dm_incoming FROM STDIN") as stream:
        for kind, key in _KEYS.items():
            records = payload[kind]
            # Native encoders sort by ID. Preserve other historical array order
            # exactly without renumbering sorted records after an insertion.
            ids = [r[key] for r in records]
            ordered = ids == sorted(ids)
            for i, record in enumerate(records):
                position = None if ordered else i
                body = canonical_json(record)
                stream.write_row((kind, ids[i], position, body))
                versions[kind, ids[i]] = (position, sha256_text(body))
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
    return versions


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
        positions = _lineage(conn, space_id)
        _create_tables(conn)
        retired: set[int] = set()
        total = 0
        previous: _Versions | None = {}
        proofs: dict[int, _ChangeProof] = {}
        for step, rid in positions:
            stored = _read_revision(conn, space_id, rid)
            if stored is None:
                if step == positions[-1][0] or not _read_revision_header(
                    conn, space_id, rid, retired_only=True
                ):
                    raise PersistenceIntegrityError("unavailable revision or retired head")
                _load_graph(conn, space_id, rid)  # Verify the residual digest only.
                retired.add(step)
                previous = None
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
            current = _stage(conn, step, payload)
            total += len(current)
            # The first survivor after a gap is a fresh import. Never claim
            # to verify a change against unavailable parent content.
            if previous is not None:
                proofs[step] = _expected(stored.revision, previous, current)
            previous = current

        # Autovacuum cannot collect statistics for session-local tables.
        conn.execute("ANALYZE pg_temp.dm_versions")
        # Revisit earlier revisions after later edits. Checking only each current
        # head as we import would miss damage to closed intervals.
        for step, rid in positions:
            if step in retired:
                if any(_export(conn, step).values()):
                    raise PersistenceIntegrityError("record interval spans retired history")
                continue
            original = _read_revision(conn, space_id, rid)
            if original is None:
                raise PersistenceIntegrityError("missing retained revision")
            if step in proofs:
                _verify_change(conn, step, original.revision, proofs[step])
            if canonical_json(_export(conn, step)) != original._payload_json:
                raise PersistenceIntegrityError("historical canonical export mismatch")
        counts = conn.execute("SELECT count(*) AS n FROM pg_temp.dm_versions").fetchone()
        if counts is None:
            raise PersistenceIntegrityError("missing history version count")
        return HistoryRehearsal(len(positions) - len(retired), len(retired), total, counts["n"])
