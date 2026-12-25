"""Exercise reversible conversion only in the disposable append database."""

import re
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from dungeonmind.domain.canonical import canonical_json
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_import import (
    _check_intervals,
    _require_head,
    import_record_history,
    verify_record_import,
)
from dungeonmind.infrastructure.postgres.record_retirement import _graph_at
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from dungeonmind.infrastructure.postgres.relational_history import _lineage, _rehearse
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _export
from tests.integration.test_postgres_record_import import _pin, _retired_history
from tests.integration.test_postgres_relational_history import _publish
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def copy_db(isolated):
    with isolated.transaction() as conn:
        if not re.fullmatch("append_[a-f0-9]{32}", conn.info.dbname):
            raise RuntimeError("expected disposable database")
        conn.execute(TRUNCATE_SQL)
    return isolated


def _lock_history(conn, space, expected, *, restoring):
    if not re.fullmatch("append_[a-f0-9]{32}", conn.info.dbname):
        raise RuntimeError("expected disposable database")
    conn.execute(
        "SELECT 1 FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE", (space,)
    )
    _require_head(conn, space, expected)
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


def _saved(db):
    with db.transaction() as conn:
        return [
            conn.execute(f"SELECT t::text AS row FROM dungeonmind.{table} t ORDER BY 1").fetchall()
            for table in (
                "knowledge_revisions",
                "knowledge_heads",
                "knowledge_head_events",
                "knowledge_publication_receipts",
                "knowledge_deletion_receipts",
                "knowledge_record_versions",
            )
        ]


def test_restore_reconstructs_each_retained_pin_without_touching_other_space(copy_db):
    db = copy_db
    repo = PostgresKnowledgeRevisionRepository(db)
    graph = genesis_command().graph_payload
    graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    graph["assertions"][0]["value"]["value"] = 1
    first = _publish(repo, graph)
    other = repo.publish_revision(genesis_command().model_copy(update={"space_id": "other"}))
    graph["entities"].reverse()
    graph["assertions"][0]["value"]["value"] = 1.0
    second = _publish(repo, graph)
    pin = _pin(repo)
    report = import_record_history(db, **pin)
    before = _saved(db)
    with db.transaction() as conn:
        assert _convert(conn, **pin) == report
    for original in (first, second):
        assert _export(db, original.revision.revision_id) == original._payload_json.encode()
    assert repo.get_revision("other", other.revision.revision_id) == other
    with db.transaction() as conn:
        assert _restore(conn, **pin) == report
    assert _saved(db) == before
    assert verify_record_import(db, **pin) == report


def test_recover_residuals_without_reopening_deleted_history(copy_db):
    db = copy_db
    repo, first, second = _retired_history(SimpleNamespace(database=db))
    pin = _pin(repo)
    report = import_record_history(db, **pin)
    assert report.retired_revisions == 2
    before = _saved(db)
    with db.transaction() as conn:
        assert _convert(conn, **pin) == report
    assert _export(db, first) is _export(db, second) is None
    with db.transaction() as conn:
        assert _restore(conn, **pin) == report
    assert _saved(db) == before
    assert repo.get_revision(SPACE, first) is repo.get_revision(SPACE, second) is None


@pytest.mark.parametrize("restore", [False, True])
def test_interruption_and_corrupt_closed_interval_leave_previous_state(copy_db, restore):
    db = copy_db
    repo, _, _ = _retired_history(SimpleNamespace(database=db))
    pin = _pin(repo)
    import_record_history(db, **pin)
    action = _restore if restore else _convert
    if restore:
        with db.transaction() as conn:
            _convert(conn, **pin)
    before = _saved(db)
    with (
        pytest.raises(PersistenceIntegrityError, match="unexpected record import head"),
        db.transaction() as conn,
    ):
        action(conn, space_id=SPACE, expected_head_revision_id="stale")
    with pytest.raises(RuntimeError, match="interrupted"), db.transaction() as conn:
        action(conn, **pin)
        raise RuntimeError("interrupted")
    assert _saved(db) == before
    with db.transaction() as conn:
        assert (
            conn.execute(
                """DELETE FROM dungeonmind.knowledge_record_versions
               WHERE record_id='ent:historical' AND end_at IS NOT NULL"""
            ).rowcount
            == 1
        )
    damaged = _saved(db)
    with (
        pytest.raises(PersistenceIntegrityError, match=r"intervals differ|residual drift"),
        db.transaction() as conn,
    ):
        action(conn, **pin)
    assert _saved(db) == damaged


def test_first_record_append_requires_forward_recovery(copy_db):
    db = copy_db
    repo = PostgresKnowledgeRevisionRepository(db)
    original = _publish(repo, genesis_command().graph_payload)
    pin = _pin(repo)
    import_record_history(db, **pin)
    with db.transaction() as conn:
        _convert(conn, **pin)
    parent = original.revision.revision_id
    domain, profile = _lab_descriptors()
    request = _request(space_id=SPACE, parent_revision_id=parent)
    source = RecordSourceCommand(request, domain, profile, lambda *_: True)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    saved = source.read(db, intent)
    assert saved is not None
    current = _pin(repo)
    assert current["expected_head_revision_id"] == saved.publication_receipt.published_revision_id
    before = _saved(db)
    with pytest.raises(PersistenceIntegrityError, match="cannot reverse"), db.transaction() as conn:
        _restore(conn, **current)
    assert _saved(db) == before
    assert _export(db, parent) == canonical_json(original.graph_payload).encode()
    assert _export(db, current["expected_head_revision_id"])
    assert source.read(db, intent) == saved


def test_empty_graph_still_requires_complete_snapshot_state(copy_db):
    db = copy_db
    repo = PostgresKnowledgeRevisionRepository(db)
    empty = {k: [] for k in ("entities", "aliases", "assertions", "evidence")}
    first = _publish(repo, empty)
    second = _publish(repo, empty)
    pin = _pin(repo)
    assert import_record_history(db, **pin).record_versions == 0
    before = _saved(db)
    with db.transaction() as conn:
        _convert(conn, **pin)
    for original in (first, second):
        assert _export(db, original.revision.revision_id) == canonical_json(empty).encode()
    with db.transaction() as conn:
        _restore(conn, **pin)
    assert _saved(db) == before
    with db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_revisions SET graph_payload=NULL WHERE revision_id=%s",
            (first.revision.revision_id,),
        )
    partial = _saved(db)
    for action in (_convert, _restore):
        with (
            pytest.raises(PersistenceIntegrityError, match="unexpected snapshot state"),
            db.transaction() as conn,
        ):
            action(conn, **pin)
    assert _saved(db) == partial
