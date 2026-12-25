"""Legacy receipts may invalidate staged imports only."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest
from psycopg import errors, sql

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_import import import_record_history
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.record_conversion import _convert
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import _saved, copy_db
from tests.integration.test_postgres_record_versions import _count, _receipt
from tests.integration.test_postgres_relational_history import _publish
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def staged(copy_db):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    first = _publish(repo, genesis_command().graph_payload)
    pin = dict(space_id=SPACE, expected_head_revision_id=first.revision.revision_id)
    report = import_record_history(copy_db, **pin)
    assert report.record_versions > 0
    return copy_db, pin, report.record_versions


def _receipt_only(conn):
    role = sql.Identifier("legacy_" + uuid4().hex)
    conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role))
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA dungeonmind TO {}").format(role))
    conn.execute(
        sql.SQL("GRANT INSERT ON dungeonmind.knowledge_deletion_receipts TO {}").format(role)
    )
    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))


def _waiting(observer, first, second, future):
    deadline = monotonic() + 4
    while not observer.execute(
        "SELECT %s=ANY(pg_blocking_pids(%s)) AS waiting",
        (first.info.backend_pid, second.info.backend_pid),
    ).fetchone()["waiting"]:
        if future.done():
            future.result()
            pytest.fail("receipt and conversion did not serialize")
        assert monotonic() < deadline
        sleep(0.01)


def test_conversion_rechecks_intervals_after_receipt_commits(staged):
    db, pin, _ = staged
    with (
        db.connect() as legacy,
        db.connect() as switch,
        db.connect() as observer,
        ThreadPoolExecutor(1) as pool,
    ):
        _receipt(legacy)
        switch.execute("SET LOCAL statement_timeout='8s'")
        future = pool.submit(_convert, switch, **pin)
        _waiting(observer, legacy, switch, future)
        legacy.commit()
        with pytest.raises(PersistenceIntegrityError, match="intervals differ"):
            future.result()
        switch.rollback()
        assert _count(observer) == 0
        assert observer.execute(
            "SELECT record_backed FROM dungeonmind.knowledge_graph_storage"
        ).fetchone() == {"record_backed": False}
        assert observer.execute(
            "SELECT graph_payload IS NOT NULL AS kept FROM dungeonmind.knowledge_revisions"
        ).fetchone() == {"kept": True}


@pytest.mark.parametrize("commit", [False, True])
def test_waiting_receipt_respects_conversion_outcome(staged, commit):
    db, pin, size = staged
    with (
        db.connect() as switch,
        db.connect() as legacy,
        db.connect() as observer,
        ThreadPoolExecutor(1) as pool,
    ):
        _convert(switch, **pin)
        legacy.execute("SET LOCAL statement_timeout='8s'")
        _receipt_only(legacy)
        future = pool.submit(_receipt, legacy)
        _waiting(observer, switch, legacy, future)
        if commit:
            switch.commit()
            with pytest.raises(errors.RaiseException, match="legacy receipt"):
                future.result()
            legacy.rollback()
            assert _count(observer) == size
            assert not observer.execute("SELECT FROM dungeonmind.deletion_decision").fetchall()
            assert not observer.execute(
                "SELECT FROM dungeonmind.knowledge_deletion_receipts"
            ).fetchall()
        else:
            switch.rollback()
            future.result()
            legacy.execute("RESET ROLE")
            assert _count(legacy) == 0
            # Roll back the temporary role and the simulated receipt together.
            legacy.rollback()


def test_stale_receipt_and_downgrade_preserve_converted_rows(staged, monkeypatch):
    db, pin, _ = staged
    with db.connect() as old:
        old.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert _count(old)
        with db.transaction() as conn:
            _convert(conn, **pin)
        before = _saved(db)
        with pytest.raises(errors.SerializationFailure):
            _receipt(old)
        old.rollback()
    with db.connect() as conn, pytest.raises(errors.RaiseException, match="record-backed"):
        _migration(conn, monkeypatch, "0040_record_pdf_receipt")["downgrade"]()
        _migration(conn, monkeypatch, "0039_checkpoint_receipt")["downgrade"]()
        _migration(conn, monkeypatch, "0038_receipt_storage")["downgrade"]()
    assert _saved(db) == before


@pytest.mark.parametrize("damage", ["owner", "trigger", "grant"])
def test_reinstall_rejects_unsafe_guard(staged, monkeypatch, damage):
    db, _, size = staged
    with db.connect() as conn, conn.transaction(force_rollback=True):
        migration = _migration(conn, monkeypatch, "0038_receipt_storage")
        _migration(conn, monkeypatch, "0040_record_pdf_receipt")["downgrade"]()
        _migration(conn, monkeypatch, "0039_checkpoint_receipt")["downgrade"]()
        migration["downgrade"]()
        if damage == "owner":
            conn.execute("ALTER FUNCTION dungeonmind.discard_record_import() OWNER TO CURRENT_USER")
        elif damage == "trigger":
            conn.execute(
                """ALTER TABLE dungeonmind.knowledge_deletion_receipts
                   DISABLE TRIGGER discard_record_import"""
            )
        else:
            conn.execute(
                """GRANT UPDATE(record_backed) ON dungeonmind.knowledge_graph_storage
                   TO dungeonmind_deletion_guard"""
            )
        with pytest.raises(errors.RaiseException, match="unsafe"), conn.transaction():
            migration["upgrade"]()
        assert _count(conn) == size


def test_empty_record_space_still_blocks_legacy_receipts(copy_db):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    empty = {k: [] for k in ("entities", "aliases", "assertions", "evidence")}
    first = _publish(repo, empty)
    pin = dict(space_id=SPACE, expected_head_revision_id=first.revision.revision_id)
    assert import_record_history(copy_db, **pin).record_versions == 0
    with copy_db.transaction() as conn:
        _convert(conn, **pin)
    before = _saved(copy_db)
    with copy_db.connect() as conn, pytest.raises(errors.RaiseException, match="legacy receipt"):
        _receipt(conn)
    assert _saved(copy_db) == before


def test_old_snapshot_missing_new_registration_cannot_add_entity_receipt(copy_db):
    with copy_db.connect() as old:
        old.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert _count(old) == 0
        repo = PostgresKnowledgeRevisionRepository(copy_db)
        first = _publish(repo, genesis_command().graph_payload)
        pin = dict(space_id=SPACE, expected_head_revision_id=first.revision.revision_id)
        import_record_history(copy_db, **pin)
        with copy_db.transaction() as conn:
            _convert(conn, **pin)
        before = _saved(copy_db)
        with pytest.raises(errors.RaiseException, match="missing storage"):
            _receipt(old)
        old.rollback()
    assert _saved(copy_db) == before
