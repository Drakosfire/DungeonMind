"""Exercise reversible conversion only in the disposable append database."""

import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.application.vnext.native_source_access import (
    _parse_revision,
    _parse_verified_revision,
)
from dungeonmind.domain.canonical import canonical_json
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_conversion as transition
from dungeonmind.infrastructure.postgres.database import PostgresDatabase
from dungeonmind.infrastructure.postgres.record_conversion_audit import audit_record_conversion
from dungeonmind.infrastructure.postgres.record_import import (
    import_record_history,
    verify_record_import,
)
from dungeonmind.infrastructure.postgres.record_retirement import _graph_at
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from dungeonmind.infrastructure.postgres.relational_history import _lineage
from dungeonmind.infrastructure.postgres.vnext_knowledge import (
    PostgresKnowledgeRevisionRepository,
    VerifiedKnowledgeRevisionCache,
)
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import _convert, _restore
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _export
from tests.integration.test_postgres_record_import import _pin, _retired_history
from tests.integration.test_postgres_relational_history import _publish
from tests.unit.test_vnext_cas_publication import SPACE, _origin, genesis_command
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
    assert transition.convert_record_history(db, **pin) == report
    for original in (first, second):
        assert _export(db, original.revision.revision_id) == original._payload_json.encode()
    assert repo.get_revision("other", other.revision.revision_id) == other
    assert transition.restore_snapshot_history(db, **pin) == report
    assert _saved(db) == before
    assert verify_record_import(db, **pin) == report


def test_recover_residuals_without_reopening_deleted_history(copy_db):
    db = copy_db
    repo, first, second = _retired_history(SimpleNamespace(database=db))
    pin = _pin(repo)
    report = import_record_history(db, **pin)
    assert report.retired_revisions == 2
    before = _saved(db)
    assert transition.convert_record_history(db, **pin) == report
    assert _export(db, first) is _export(db, second) is None
    for retired in (first, second):
        assert repo.get_revision(SPACE, retired) is None
        assert repo.get_revision_for_native_read(SPACE, retired) == (None, None)
    assert transition.restore_snapshot_history(db, **pin) == report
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
    assert repo.get_revision(SPACE, parent) == original
    with pytest.raises(PersistenceIntegrityError, match="record revision"):
        repo.get_head_revision_for_native_read(SPACE)
    current = _pin(repo)
    assert current["expected_head_revision_id"] == saved.publication_receipt.published_revision_id
    before = _saved(db)
    with pytest.raises(PersistenceIntegrityError, match="uniform v1"):
        audit_record_conversion(db, **current)
    with pytest.raises(PersistenceIntegrityError, match="cannot reverse"):
        transition.restore_snapshot_history(db, **current)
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
    for action in (_convert, _restore):
        with (
            pytest.raises(PersistenceIntegrityError, match="unexpected snapshot state"),
            db.transaction() as conn,
        ):
            conn.execute(
                """UPDATE dungeonmind.knowledge_revisions SET graph_payload=NULL
                   WHERE revision_id=%s""",
                (first.revision.revision_id,),
            )
            action(conn, **pin)
        assert _saved(db) == before


def test_transition_requires_snapshot_storage_before_schema_rollback(copy_db, monkeypatch):
    from tests.integration.test_postgres_graph_storage import _migration

    db = copy_db
    repo = PostgresKnowledgeRevisionRepository(db)
    repo.publish_revision(genesis_command())
    pin = _pin(repo)
    import_record_history(db, **pin)
    before = _saved(db)
    with db.transaction() as conn:
        _migration(conn, monkeypatch, "0051_record_storage")["downgrade"]()
    with pytest.raises(PersistenceIntegrityError, match="graph_storage_activation_pending"):
        transition.convert_record_history(db, **pin)
    assert transition.history_storage(db, **pin) == "snapshots"
    assert _saved(db) == before
    with db.transaction() as conn:
        _migration(conn, monkeypatch, "0051_record_storage")["upgrade"]()
    assert _saved(db) == before
    transition.convert_record_history(db, **pin)
    converted = _saved(db)
    with (
        pytest.raises(PersistenceIntegrityError, match="graph_storage_activation_pending"),
        db.transaction() as conn,
    ):
        _migration(conn, monkeypatch, "0051_record_storage")["downgrade"]()
    assert transition.history_storage(db, **pin) == "records"
    assert _saved(db) == converted
    transition.restore_snapshot_history(db, **pin)
    with db.transaction() as conn:
        migration = _migration(conn, monkeypatch, "0051_record_storage")
        migration["downgrade"]()
        migration["upgrade"]()
    assert _saved(db) == before


def test_migration_origin_survives_without_changing_deletion_authority(copy_db):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    original = repo.publish_revision(genesis_command(origin=_origin()))
    pin = _pin(repo)
    report = import_record_history(copy_db, **pin)
    before = _saved(copy_db)
    assert transition.convert_record_history(copy_db, **pin) == report
    assert transition.history_storage(copy_db, **pin) == "records"
    assert _export(copy_db, original.revision.revision_id) == original._payload_json.encode()
    with copy_db.transaction() as conn:
        (position,) = _lineage(conn, SPACE)
        with pytest.raises(DeletionRefused, match="external_authority"):
            _graph_at(conn, SPACE, *position, {})
    assert transition.restore_snapshot_history(copy_db, **pin) == report
    assert transition.history_storage(copy_db, **pin) == "snapshots"
    assert _saved(copy_db) == before


@pytest.mark.parametrize("restoring", [False, True])
def test_command_rolls_back_if_verification_fails_after_switch(copy_db, monkeypatch, restoring):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    repo.publish_revision(genesis_command())
    pin = _pin(repo)
    import_record_history(copy_db, **pin)
    if restoring:
        transition.convert_record_history(copy_db, **pin)
    before = _saved(copy_db)

    def fail_after_switch(conn, *args):
        state = conn.execute(
            "SELECT record_backed FROM dungeonmind.knowledge_graph_storage WHERE space_id=%s",
            (SPACE,),
        ).fetchone()
        assert state["record_backed"] is not restoring
        raise RuntimeError("interrupted")

    monkeypatch.setattr(transition, "_verified_graph", fail_after_switch)
    command = (
        transition.restore_snapshot_history if restoring else transition.convert_record_history
    )
    with pytest.raises(RuntimeError, match="interrupted"):
        command(copy_db, **pin)
    assert _saved(copy_db) == before


@pytest.mark.parametrize("commit", [False, True])
def test_reconciliation_waits_for_outcome_then_reads_committed_mode(copy_db, monkeypatch, commit):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    repo.publish_revision(genesis_command())
    pin = _pin(repo)
    import_record_history(copy_db, **pin)
    with ThreadPoolExecutor(1) as pool, copy_db.connect() as switch, copy_db.connect() as observer:
        _convert(switch, **pin)
        probe = copy_db.connect()
        probe.execute("SET statement_timeout='8s'")
        probe.commit()
        monkeypatch.setattr(copy_db, "connect", lambda: probe)
        pending = pool.submit(transition.history_storage, copy_db, **pin)
        deadline = monotonic() + 4
        while not observer.execute(
            "SELECT %s=ANY(pg_blocking_pids(%s)) AS waiting",
            (switch.info.backend_pid, probe.info.backend_pid),
        ).fetchone()["waiting"]:
            assert not pending.done() and monotonic() < deadline
            sleep(0.01)
        if commit:
            switch.commit()
        else:
            switch.rollback()
        assert pending.result() == ("records" if commit else "snapshots")


@pytest.mark.parametrize("cached", [False, True])
def test_original_read_api_across_storage_change(copy_db, cached):
    cache = VerifiedKnowledgeRevisionCache(max_bytes=1_000_000) if cached else None
    repo = PostgresKnowledgeRevisionRepository(copy_db, verification_cache=cache)
    graph = genesis_command().graph_payload
    graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    graph["assertions"][0]["value"]["value"] = 1
    first = _publish(repo, graph)
    graph["entities"].reverse()
    graph["assertions"][0]["value"]["value"] = 1.0
    second = _publish(repo, graph)
    pin = _pin(repo)

    def check():
        for stored in (first, second):
            rid = stored.revision.revision_id
            assert repo.get_revision(SPACE, rid) == stored
            actual, load = repo.get_revision_for_native_read(SPACE, rid)
            assert actual == stored
            if load:
                assert canonical_json(load()) == stored._payload_json
            assert _parse_verified_revision(repo, actual) == _parse_revision(stored)
        assert repo.get_head_revision_for_native_read(SPACE)[0] == second
        assert repo.get_revision("missing", second.revision.revision_id) is None

    check()
    import_record_history(copy_db, **pin)
    check()
    transition.convert_record_history(copy_db, **pin)
    before = _saved(copy_db)
    check()
    assert _saved(copy_db) == before
    transition.restore_snapshot_history(copy_db, **pin)
    check()


def test_cached_snapshot_cannot_mask_missing_version(copy_db):
    repo = PostgresKnowledgeRevisionRepository(
        copy_db, verification_cache=VerifiedKnowledgeRevisionCache(max_bytes=1_000_000)
    )
    graph = genesis_command().graph_payload
    graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    original = _publish(repo, graph)
    rid = original.revision.revision_id
    assert repo.get_revision(SPACE, rid) == original
    pin = _pin(repo)
    import_record_history(copy_db, **pin)
    transition.convert_record_history(copy_db, **pin)
    assert repo.get_revision(SPACE, rid) == original
    with copy_db.transaction() as conn:
        assert (
            conn.execute(
                "DELETE FROM dungeonmind.knowledge_record_versions "
                "WHERE space_id=%s AND record_id='ent:00'",
                (SPACE,),
            ).rowcount
            == 1
        )
    with pytest.raises(PersistenceIntegrityError):
        repo.get_revision(SPACE, rid)
    with pytest.raises(PersistenceIntegrityError):
        repo.get_head_revision_for_native_read(SPACE)


def test_restoring_during_a_read_keeps_one_consistent_view(copy_db, monkeypatch):
    from dungeonmind.infrastructure.postgres import record_import

    repo = PostgresKnowledgeRevisionRepository(copy_db)
    original = repo.publish_revision(genesis_command())
    pin = _pin(repo)
    import_record_history(copy_db, **pin)
    transition.convert_record_history(copy_db, **pin)
    load = record_import._read_imported_revision

    def restore_after_header(conn, space, rid, *, keep_rows=None):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        transition.restore_snapshot_history(copy_db, **pin)
        assert conn.execute(
            "SELECT record_backed FROM dungeonmind.knowledge_graph_storage WHERE space_id=%s",
            (space,),
        ).fetchone()["record_backed"]
        return load(conn, space, rid, keep_rows=keep_rows)

    monkeypatch.setattr(record_import, "_read_imported_revision", restore_after_header)
    stored, load_rows = repo.get_head_revision_for_native_read(SPACE)
    assert stored == original
    assert load_rows is not None and load_rows() == original.graph_payload
    assert transition.history_storage(copy_db, **pin) == "snapshots"


def test_borrowed_transaction_keeps_its_role_and_needs_stable_record_reads(copy_db):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    original = repo.publish_revision(genesis_command())
    rid = original.revision.revision_id
    borrowed = PostgresKnowledgeRevisionRepository(SimpleNamespace(transaction=copy_db.transaction))
    assert borrowed.get_revision(SPACE, rid) == original
    pin = _pin(repo)
    import_record_history(copy_db, **pin)
    transition.convert_record_history(copy_db, **pin)
    with pytest.raises(PersistenceIntegrityError, match="stable snapshot"):
        borrowed.get_revision(SPACE, rid)


def test_owned_read_cannot_bypass_a_host_transaction_guard(copy_db):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    rid = repo.publish_revision(genesis_command()).revision.revision_id

    class Guarded(PostgresDatabase):
        @contextmanager
        def transaction(self):
            with super().transaction() as conn:
                assert conn.execute("SELECT current_user AS actor").fetchone()["actor"]
                yield conn
                raise PermissionError("host denied read")

    guarded = PostgresKnowledgeRevisionRepository(Guarded(copy_db._database_url))

    def denied():
        with pytest.raises(PermissionError, match="host denied read"):
            guarded.get_revision(SPACE, rid)
        with pytest.raises(PermissionError, match="host denied read"):
            guarded.get_revision_for_native_read(SPACE, rid)
        with pytest.raises(PermissionError, match="host denied read"):
            guarded.get_head_revision_for_native_read(SPACE)

    denied()
    pin = _pin(repo)
    import_record_history(copy_db, **pin)
    transition.convert_record_history(copy_db, **pin)
    denied()
