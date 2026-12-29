"""Offline imports and fresh-transaction audits of immutable history."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from psycopg import errors, sql

from dungeonmind.domain.canonical import canonical_json
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_import as records
from dungeonmind.infrastructure.postgres.record_export import export_record_graph
from dungeonmind.infrastructure.postgres.relational_history import HistoryRehearsal, _lineage
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_relational_history import _publish
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

pytestmark = pytest.mark.integration


def _pin(repo, space=SPACE):
    return dict(space_id=space, expected_head_revision_id=repo.get_head(space).head_revision_id)


def _rows(db):
    with db.transaction() as conn:
        return conn.execute(
            """SELECT space_id, kind, record_id, start_at, end_at, xmin::text AS written
               FROM dungeonmind.knowledge_record_versions
               ORDER BY space_id, kind, record_id, start_at"""
        ).fetchall()


def test_concurrent_imports_reuse_history_across_gaps_and_preserve_each_space(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    graph = genesis_command().graph_payload
    graph["assertions"][0]["value"]["value"] = 1
    original = _publish(repo, graph)
    other = "space:other"
    repo.publish_revision(genesis_command().model_copy(update={"space_id": other}))
    graph["entities"].insert(0, {"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    _publish(repo, graph)
    graph["assertions"][0]["value"]["value"] = 1.0
    _publish(repo, graph)
    graph["entities"].reverse()
    _publish(repo, graph)
    before = repo.head_events(SPACE)
    db = pg.database
    pin = _pin(repo)
    expected = HistoryRehearsal(4, 0, 15, 7)
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(records.import_record_history, db, **pin) for _ in range(2)]
        assert [f.result() for f in futures] == [expected, expected]
    assert records.verify_record_import(db, **pin) == expected
    rows = _rows(db)
    assert len(rows) == 7 and len({r["written"] for r in rows}) == 1
    assert records.import_record_history(db, **pin) == expected
    assert _rows(db) == rows
    other_report = records.import_record_history(db, **_pin(repo, other))
    assert other_report == records.verify_record_import(db, **_pin(repo, other))
    assert other_report == HistoryRehearsal(1, 0, 3, 3)
    assert repo.head_events(SPACE) == before
    assert repo.get_revision(SPACE, original.revision.revision_id) == original


def test_interval_deltas_preserve_exact_imported_order_in_both_directions(pg):
    db = pg.database
    repo = PostgresKnowledgeRevisionRepository(db)
    graph = genesis_command().graph_payload

    def entity(key):
        return {"schema_version": "dm_entity_v1", "entity_id": key}

    graph["entities"].extend(entity(key) for key in ("ent:é", "ent:B", "ent:Z"))
    graph["entities"].sort(key=lambda row: row["entity_id"])
    _publish(repo, graph)
    graph["entities"].insert(0, entity("ent:Ω"))
    graph["entities"].remove(entity("ent:B"))
    _publish(repo, graph)
    graph["entities"].append(entity("ent:B"))
    graph["entities"].sort(key=lambda row: row["entity_id"])
    _publish(repo, graph)
    records.import_record_history(db, **_pin(repo))

    with db.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        (first, _), (middle, _), (latest, _) = _lineage(conn, SPACE)
        rows = records._SnapshotGraphRows(conn, SPACE)
        for step in (latest, first, first, middle, latest, middle, first):
            expected = records._export_import(conn, SPACE, step)
            incremental = records._export_import(conn, SPACE, step, rows=rows)
            assert canonical_json(incremental) == canonical_json(expected)


def test_error_after_insert_rolls_back_all_intervals_and_retry_succeeds(pg, monkeypatch):
    db = pg.database
    repo = PostgresKnowledgeRevisionRepository(db)
    repo.publish_revision(genesis_command())
    pin = _pin(repo)
    check = records._check_intervals

    def damage(conn, space_id):
        assert conn.execute(
            "DELETE FROM dungeonmind.knowledge_record_versions WHERE kind='entities'"
        ).rowcount == 1
        check(conn, space_id)

    with monkeypatch.context() as patch:
        patch.setattr(records, "_check_intervals", damage)
        with pytest.raises(PersistenceIntegrityError, match="differ from rehearsal"):
            records.import_record_history(db, **pin)
    assert not _rows(db)
    assert records.import_record_history(db, **pin) == records.verify_record_import(db, **pin)


def test_stale_and_partial_imports_fail_without_overwriting_durable_rows(pg):
    db = pg.database
    repo = PostgresKnowledgeRevisionRepository(db)
    graph = genesis_command().graph_payload
    _publish(repo, graph)
    old = _pin(repo)
    graph["assertions"][0]["value"]["value"] = "changed"
    _publish(repo, graph)
    pin = _pin(repo)
    for action in (records.import_record_history, records.verify_record_import):
        with pytest.raises(PersistenceIntegrityError, match="unexpected record import head"):
            action(db, **old)
    assert not _rows(db)
    records.import_record_history(db, **pin)
    with db.transaction() as conn:
        assert conn.execute(
            "DELETE FROM dungeonmind.knowledge_record_versions WHERE end_at IS NOT NULL"
        ).rowcount == 1
    damaged = _rows(db)
    with pytest.raises(PersistenceIntegrityError, match="record_fingerprint drift"):
        records.verify_record_import(db, **pin)
    with pytest.raises(PersistenceIntegrityError, match="differ from rehearsal"):
        records.import_record_history(db, **pin)
    assert _rows(db) == damaged


def test_reimport_after_permanent_deletion_verifies_residual_without_resurrection(pg):
    db = pg.database
    repo = PostgresKnowledgeRevisionRepository(db)
    graph = genesis_command().graph_payload
    _publish(repo, graph)
    graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:bob"})
    retired = _publish(repo, graph)
    records.import_record_history(db, **_pin(repo))
    host = Host(pg)
    preview = host.api.preview(request=host.request("entity", "ent:bob"))
    host.api.confirm(**host.fence(preview), confirmed=True)
    assert not _rows(db)
    pin = _pin(repo)
    report = records.import_record_history(db, **pin)
    assert report == records.verify_record_import(db, **pin)
    assert report == HistoryRehearsal(2, 1, 6, 3, residual_records=3)
    assert all(row["record_id"] != "ent:bob" for row in _rows(db))
    assert repo.get_revision(SPACE, retired.revision.revision_id) is None
    assert export_record_graph(db, space_id=SPACE, revision_id=retired.revision.revision_id) is None
    assert (
        records.read_imported_revision(db, space_id=SPACE, revision_id=retired.revision.revision_id)
        is None
    )


def test_original_revision_verified_with_snapshot_column_denied(pg):
    db = pg.database
    repo = PostgresKnowledgeRevisionRepository(db)
    graph = genesis_command().graph_payload
    graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    original = _publish(repo, graph)
    graph["entities"].reverse()
    graph["assertions"][0]["value"]["value"] = "changed"
    latest = _publish(repo, graph)
    records.import_record_history(db, **_pin(repo))
    other = "space:other"
    repo.publish_revision(genesis_command().model_copy(update={"space_id": other}))
    assert (
        records.read_imported_revision(
            db, space_id=other, revision_id=original.revision.revision_id
        )
        is None
    )
    with db.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        role = sql.Identifier(f"export_{uuid4().hex}")
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role))
        conn.execute(
            sql.SQL("""
            GRANT USAGE ON SCHEMA dungeonmind TO {role};
            GRANT SELECT (space_id, revision_id, parent_revision_id, created_at, graph_schema,
                graph_payload_sha256, schema_version, record_fingerprint, revision_payload,
                retired_payload_sha256) ON dungeonmind.knowledge_revisions TO {role};
            GRANT SELECT ON dungeonmind.knowledge_head_events,
                dungeonmind.knowledge_record_versions TO {role};
            SET LOCAL ROLE {role}
        """).format(role=role)
        )
        with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
            conn.execute("SELECT graph_payload FROM dungeonmind.knowledge_revisions LIMIT 0")
        for stored in (original, latest):
            result = records._read_imported_revision(conn, SPACE, stored.revision.revision_id)
            assert result[0] == stored
            assert result[0]._payload_json == stored._payload_json
            assert result[1] == 4


@pytest.mark.parametrize(
    ("statement", "error"),
    [
        ("UPDATE dungeonmind.knowledge_head_events SET event_kind='rollback'", "event"),
        ("UPDATE dungeonmind.knowledge_revisions SET record_fingerprint='bad'", "fingerprint"),
        ("DELETE FROM dungeonmind.knowledge_record_versions WHERE kind='evidence'", "fingerprint"),
        ("UPDATE dungeonmind.knowledge_revisions SET graph_payload_sha256='bad'", "payload hash"),
    ],
)
def test_exact_imported_read_rejects_corruption_without_snapshot_fallback(pg, statement, error):
    db = pg.database
    repo = PostgresKnowledgeRevisionRepository(db)
    original = repo.publish_revision(genesis_command())
    records.import_record_history(db, **_pin(repo))
    rid = original.revision.revision_id
    assert records.read_imported_revision(db, space_id=SPACE, revision_id=rid) == original
    with db.transaction() as conn:
        conn.execute(statement)
    with pytest.raises(PersistenceIntegrityError, match=error):
        records.read_imported_revision(db, space_id=SPACE, revision_id=rid)


def _retired_history(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    graph = genesis_command().graph_payload
    for key in ("ent:bob", "ent:historical"):
        graph["entities"].insert(0, {"schema_version": "dm_entity_v1", "entity_id": key})
    first = _publish(repo, graph)
    graph["entities"].pop(0)
    second = _publish(repo, graph)
    host = Host(pg)
    host.api.confirm(
        **host.fence(host.api.preview(request=host.request("entity", "ent:alice"))),
        confirmed=True,
    )
    return repo, first.revision.revision_id, second.revision.revision_id


def test_historical_only_record_survives_two_purges_without_a_readable_retired_pin(pg):
    db = pg.database
    repo, first, second = _retired_history(pg)
    pin = _pin(repo)
    report = records.import_record_history(db, **pin)
    assert report == records.verify_record_import(db, **pin)
    assert report == records.import_record_history(db, **pin)
    assert report.retired_revisions == 2 and report.residual_records == 5
    assert {r["record_id"] for r in _rows(db)} == {"ent:historical", "ent:bob", "ev:lab"}
    previous = pin["expected_head_revision_id"]
    host = Host(pg)
    host.api.confirm(
        **host.fence(host.api.preview(request=host.request("entity", "ent:bob"))),
        confirmed=True,
    )
    assert not _rows(db)
    pin = _pin(repo)
    report = records.import_record_history(db, **pin)
    assert report == records.verify_record_import(db, **pin)
    assert report.retired_revisions == 3 and report.residual_records == 4
    assert {r["record_id"] for r in _rows(db)} == {"ent:historical", "ev:lab"}
    for rid in (first, second, previous):
        assert records.read_imported_revision(db, space_id=SPACE, revision_id=rid) is None
        assert export_record_graph(db, space_id=SPACE, revision_id=rid) is None
    current = records.read_imported_revision(
        db, space_id=SPACE, revision_id=pin["expected_head_revision_id"]
    )
    assert current.graph_payload["entities"] == []


def test_damaged_closed_residual_detected_even_when_all_retained_exports_match(pg):
    db = pg.database
    repo, _, _ = _retired_history(pg)
    pin = _pin(repo)
    records.import_record_history(db, **pin)
    with db.transaction() as conn:
        assert conn.execute(
            """DELETE FROM dungeonmind.knowledge_record_versions
               WHERE record_id='ent:historical' AND end_at IS NOT NULL"""
        ).rowcount == 1
    head = pin["expected_head_revision_id"]
    restored = records.read_imported_revision(db, space_id=SPACE, revision_id=head)
    assert restored == repo.get_revision(SPACE, head)
    with pytest.raises(PersistenceIntegrityError, match="stored historical residual mismatch"):
        records.verify_record_import(db, **pin)
    with pytest.raises(PersistenceIntegrityError, match="stored record intervals differ"):
        records.import_record_history(db, **pin)
