"""Offline imports and fresh-transaction audits of immutable history."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_import as records
from dungeonmind.infrastructure.postgres.relational_history import HistoryRehearsal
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
    with pytest.raises(PersistenceIntegrityError, match="stored historical canonical export"):
        records.verify_record_import(db, **pin)
    with pytest.raises(PersistenceIntegrityError, match="differ from rehearsal"):
        records.import_record_history(db, **pin)
    assert _rows(db) == damaged


def test_reimport_after_permanent_deletion_verifies_gap_without_resurrection(pg):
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
    assert report == records.verify_record_import(db, **pin) == HistoryRehearsal(2, 1, 6, 6)
    assert all(row["record_id"] != "ent:bob" for row in _rows(db))
    assert repo.get_revision(SPACE, retired.revision.revision_id) is None
