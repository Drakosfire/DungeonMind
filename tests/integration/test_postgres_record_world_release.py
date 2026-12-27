"""A registration release and permanent identity retirement must commit together."""

from uuid import uuid4

import pytest
from psycopg import errors, sql

from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_pdf_receipt import candidate
from tests.integration.test_world_identity_claim import _insert, _state
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["candidate", "copy_db", "isolated"]
pytestmark = pytest.mark.integration
RELEASE = "SELECT dungeonmind.release_record_world(%s)"


@pytest.fixture
def empty(copy_db):
    with copy_db.transaction() as conn:
        _insert(conn, SPACE, False)
        conn.execute("UPDATE dungeonmind.knowledge_graph_storage SET record_backed=true")
    return copy_db


def test_explicit_permission_required_even_for_space_deleter(empty):
    with empty.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute("""ALTER TABLE dungeonmind.knowledge_graph_storage
            ADD CHECK (record_backed)""")
        role = sql.Identifier("release_" + uuid4().hex)
        conn.execute(
            sql.SQL("""
            CREATE ROLE {role} NOLOGIN NOINHERIT;
            GRANT USAGE ON SCHEMA dungeonmind TO {role};
            GRANT DELETE ON dungeonmind.knowledge_spaces TO {role};
            SET LOCAL ROLE {role}
        """).format(role=role)
        )
        with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
            conn.execute(RELEASE, (SPACE,))
        with pytest.raises(errors.RaiseException, match="snapshot storage"), conn.transaction():
            conn.execute("DELETE FROM dungeonmind.knowledge_spaces")
        conn.execute("RESET ROLE")
        conn.execute(
            sql.SQL("""
            GRANT EXECUTE ON FUNCTION dungeonmind.release_record_world(text) TO {role};
            SET LOCAL ROLE {role}
        """).format(role=role)
        )
        with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
            conn.execute("DELETE FROM dungeonmind.knowledge_graph_storage")
        conn.execute("DELETE FROM dungeonmind.knowledge_spaces")
        conn.execute("RESET ROLE")
        _insert(conn, SPACE, True)
        conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        assert _state(conn, SPACE) == {"live": False, "retired": True, "claim": True}


def test_compatible_release_check_keeps_the_registration(empty):
    with empty.transaction() as conn:
        conn.execute(RELEASE, (SPACE,))
    with empty.transaction() as conn:
        assert conn.execute(
            "SELECT record_backed FROM dungeonmind.knowledge_graph_storage"
        ).fetchall() == [{"record_backed": True}]
        assert _state(conn, SPACE) == {"live": True, "retired": False, "claim": False}


def test_commit_without_retirement_rolls_back_the_release(empty):
    with (
        pytest.raises(errors.RaiseException, match="incomplete permanent"),
        empty.connect() as conn,
    ):
        conn.execute("DELETE FROM dungeonmind.knowledge_spaces")
    with empty.transaction() as conn:
        assert conn.execute(
            "SELECT record_backed FROM dungeonmind.knowledge_graph_storage"
        ).fetchall() == [{"record_backed": True}]
        assert _state(conn, SPACE) == {"live": True, "retired": False, "claim": False}


def test_release_does_not_discard_intervals_or_snapshot_registrations(candidate):
    db, _, _ = candidate
    with db.transaction() as conn:
        with pytest.raises(errors.RaiseException, match="still contains"), conn.transaction():
            conn.execute(RELEASE, (SPACE,))
        _insert(conn, "other", False)
        with (
            pytest.raises(errors.RaiseException, match="missing record registration"),
            conn.transaction(),
        ):
            conn.execute(RELEASE, ("other",))


def test_release_refuses_disabled_guard_and_downgrade_preserves_ledger(empty, monkeypatch):
    with empty.transaction() as conn:
        with conn.transaction(force_rollback=True):
            conn.execute("""ALTER TABLE dungeonmind.knowledge_graph_storage
                DISABLE TRIGGER require_world_retirement""")
            with pytest.raises(errors.RaiseException, match="missing World"), conn.transaction():
                conn.execute(RELEASE, (SPACE,))
            with pytest.raises(errors.RaiseException, match="missing World"), conn.transaction():
                conn.execute("DELETE FROM dungeonmind.knowledge_spaces")
        conn.execute(RELEASE, (SPACE,))
        conn.execute("DELETE FROM dungeonmind.knowledge_spaces")
        _insert(conn, SPACE, True)
    with empty.transaction() as conn:
        before = _state(conn, SPACE)
        migration = _migration(conn, monkeypatch, "0053_direct_record_retirement")
        migration["downgrade"]()
        assert _state(conn, SPACE) == before
        migration["upgrade"]()
        assert _state(conn, SPACE) == before
        assert before == {"live": False, "retired": True, "claim": True}
