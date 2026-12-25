"""Exercise conversion only in the dedicated disposable append database."""

import re

from psycopg.types.json import Jsonb

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_import import (
    _check_intervals,
    _require_head,
    import_record_history,
)
from dungeonmind.infrastructure.postgres.record_retirement import _graph_at
from dungeonmind.infrastructure.postgres.relational_history import _lineage, _rehearse


def convert_fixture(db, revision):
    pin = dict(space_id=revision.space_id, expected_head_revision_id=revision.revision_id)
    report = import_record_history(db, **pin)
    with db.transaction() as conn:
        actual = _convert(conn, **pin)
        assert actual == report


def _switch(conn, space, target):
    changed = conn.execute(
        """UPDATE dungeonmind.knowledge_graph_storage SET record_backed=%s
           WHERE space_id=%s AND record_backed<>%s""",
        (target, space, target),
    )
    if changed.rowcount != 1:
        raise PersistenceIntegrityError("unexpected storage registration")


def _lock_history(conn, space, expected, *, restoring):
    if not re.fullmatch("append_[a-f0-9]{32}", conn.info.dbname):
        raise RuntimeError("expected disposable database")
    conn.execute(
        "SELECT 1 FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE", (space,)
    )
    _require_head(conn, space, expected)
    registration = conn.execute(
        """SELECT record_backed FROM dungeonmind.knowledge_graph_storage
           WHERE space_id=%s FOR UPDATE""",
        (space,),
    ).fetchone()
    if registration is None or registration["record_backed"] != restoring:
        raise PersistenceIntegrityError("unexpected snapshot state")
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
    return positions, retired


def _convert(conn, *, space_id, expected_head_revision_id):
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
    for step, rid in positions:
        _graph_at(conn, space_id, step, rid, retired)
    _require_head(conn, space_id, expected_head_revision_id)
    return report


def _restore(conn, *, space_id, expected_head_revision_id):
    positions, retired = _lock_history(conn, space_id, expected_head_revision_id, restoring=True)
    _switch(conn, space_id, False)
    for step, rid in positions:
        graph, _ = _graph_at(conn, space_id, step, rid, retired)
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
