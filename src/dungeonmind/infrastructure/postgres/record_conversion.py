"""Offline storage transition for one pinned World. No DDL or runtime grants."""

from __future__ import annotations

from typing import Any, Literal

from psycopg import Connection
from psycopg.types.json import Jsonb

from ...application.vnext.materialization import decode_native_graph_payload
from ...domain.canonical import canonical_sha256, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_import import (
    _check_intervals,
    _export_import,
    _read_imported_revision,
    _require_head,
)
from .record_result_proof import _check_results, _Mode, _result_index
from .relational_history import HistoryRehearsal, _lineage, _rehearse
from .vnext_knowledge import _read_revision_header


def _lock_storage(conn: Connection[Any], space: str, expected: str) -> bool:
    # Wait for publication, deletion, import or a previous transition first.
    # READ COMMITTED then observes the winner in the following statements.
    if (
        conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE", (space,)
        ).fetchone()
        is None
    ):
        raise PersistenceIntegrityError("missing conversion space")
    _require_head(conn, space, expected)
    registration = conn.execute(
        """SELECT record_backed FROM dungeonmind.knowledge_graph_storage
           WHERE space_id=%s FOR UPDATE""",
        (space,),
    ).fetchone()
    if registration is None:
        raise PersistenceIntegrityError("missing storage registration")
    return registration["record_backed"]


def history_storage(
    database: PostgresDatabase, *, space_id: str, expected_head_revision_id: str
) -> Literal["records", "snapshots"]:
    """Reconcile a lost reply after waiting for the transition. No payload access."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        return (
            "records" if _lock_storage(conn, space_id, expected_head_revision_id) else "snapshots"
        )


def _switch(conn: Connection[Any], space: str, target: bool) -> None:
    changed = conn.execute(
        """UPDATE dungeonmind.knowledge_graph_storage SET record_backed=%s
           WHERE space_id=%s AND record_backed<>%s""",
        (target, space, target),
    )
    if changed.rowcount != 1:
        raise PersistenceIntegrityError("unexpected storage registration")


def _lock_history(
    conn: Connection[Any], space: str, expected: str, *, restoring: bool
) -> tuple[list[tuple[int, str]], dict[str, str]]:
    conn.execute("SET LOCAL row_security = off")
    if _lock_storage(conn, space, expected) != restoring:
        raise PersistenceIntegrityError("unexpected snapshot state")
    # A checkpoint may be the first edit (a v1 header). A PDF erasure
    # may keep the same head. Both commit record-only deletion proofs.
    deletion = conn.execute(
        """SELECT 1 FROM dungeonmind.knowledge_deletion_receipts
           WHERE space_key=%s AND (checkpoint_parent_revision_id IS NOT NULL
                                   OR pdf_head_revision_id IS NOT NULL) LIMIT 1""",
        (sha256_text(space),),
    ).fetchone()
    if deletion is not None:
        raise PersistenceIntegrityError("cannot reverse a record deletion")
    positions = _lineage(conn, space)
    rows = conn.execute(
        """SELECT revision_id, schema_version, graph_payload IS NULL AS missing,
                  retired_payload_sha256 AS residual
           FROM dungeonmind.knowledge_revisions WHERE space_id=%s FOR UPDATE""",
        (space,),
    ).fetchall()
    if any(r["schema_version"] != "dm_knowledge_revision_v1" for r in rows):
        raise PersistenceIntegrityError("cannot reverse a record append")
    if any(r["missing"] != restoring for r in rows):
        raise PersistenceIntegrityError("unexpected snapshot state")
    retired = {r["revision_id"]: r["residual"] for r in rows if r["residual"] is not None}
    if expected in retired:
        raise PersistenceIntegrityError("retired head")
    # New intervals take the space lock. Also hold the exact rows we audit
    # against concurrent removal until the deferred storage FK is checked.
    conn.execute(
        """SELECT count(*) FROM (SELECT 1 FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s FOR SHARE) AS locked""",
        (space,),
    )
    return positions, retired


def _verified_graph(
    conn: Connection[Any],
    space: str,
    step: int,
    rid: str,
    retired: dict[str, str],
    publications: dict[str, str | None],
    mode: _Mode,
) -> dict[str, Any]:
    # Migration preserves original provenance. Deletion has separate authority
    # rules and cannot be used as a general-purpose export operation.
    if rid in retired:
        header = _read_revision_header(conn, space, rid, retired_only=True)
        graph = _export_import(conn, space, step)
        if header is None or canonical_sha256(graph) != retired[rid]:
            raise PersistenceIntegrityError("retired record residual drift")
        decode_native_graph_payload(graph, graph_schema=header.graph_schema)
        return graph
    stored = _read_imported_revision(conn, space, rid)
    if stored is None:
        raise PersistenceIntegrityError("missing retained record history")
    graph = stored[0].graph_payload
    _check_results(conn, stored[0], graph, publications, mode)
    return graph


def _convert(
    conn: Connection[Any], *, space_id: str, expected_head_revision_id: str
) -> HistoryRehearsal:
    positions, retired = _lock_history(conn, space_id, expected_head_revision_id, restoring=False)
    # Recreate intervals independently from the locked originals before removal.
    report = _rehearse(conn, space_id)
    _check_intervals(conn, space_id)
    _switch(conn, space_id, True)
    changed = conn.execute(
        """UPDATE dungeonmind.knowledge_revisions SET graph_payload=NULL
           WHERE space_id=%s AND graph_payload IS NOT NULL""",
        (space_id,),
    )
    if changed.rowcount != len(positions):
        raise PersistenceIntegrityError("incomplete conversion")
    index = _result_index(conn, space_id, retired, "convert")
    for step, rid in positions:
        _verified_graph(conn, space_id, step, rid, retired, index.get(rid, {}), "convert")
    _require_head(conn, space_id, expected_head_revision_id)
    return report


def _restore(
    conn: Connection[Any], *, space_id: str, expected_head_revision_id: str
) -> HistoryRehearsal:
    positions, retired = _lock_history(conn, space_id, expected_head_revision_id, restoring=True)
    _switch(conn, space_id, False)
    index = _result_index(conn, space_id, retired, "restore")
    for step, rid in positions:
        graph = _verified_graph(conn, space_id, step, rid, retired, index.get(rid, {}), "restore")
        changed = conn.execute(
            """UPDATE dungeonmind.knowledge_revisions SET graph_payload=%s
               WHERE space_id=%s AND revision_id=%s AND graph_payload IS NULL""",
            (Jsonb(graph), space_id, rid),
        )
        if changed.rowcount != 1:
            raise PersistenceIntegrityError("incomplete recovery")
    report = _rehearse(conn, space_id)
    _check_intervals(conn, space_id)
    _require_head(conn, space_id, expected_head_revision_id)
    return report


def convert_record_history(
    database: PostgresDatabase, *, space_id: str, expected_head_revision_id: str
) -> HistoryRehearsal:
    """Switch a staged, verified v1 history where the schema permits conversion."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        return _convert(
            conn, space_id=space_id, expected_head_revision_id=expected_head_revision_id
        )


def restore_snapshot_history(
    database: PostgresDatabase, *, space_id: str, expected_head_revision_id: str
) -> HistoryRehearsal:
    """Reverse a conversion before record publication or deletion. Leave intervals staged."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        return _restore(
            conn, space_id=space_id, expected_head_revision_id=expected_head_revision_id
        )
