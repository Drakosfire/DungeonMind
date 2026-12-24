"""Exercise reversible conversion only in the disposable append database."""

import re
from types import SimpleNamespace

import pytest

from dungeonmind.domain.canonical import canonical_json
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_import import (
    import_record_history,
    verify_record_import,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import _convert, _restore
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


def _saved(db):
    with db.transaction() as conn:
        return [
            conn.execute(f"SELECT t::text AS row FROM dungeonmind.{table} t ORDER BY 1").fetchall()
            for table in (
                "knowledge_graph_storage",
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
