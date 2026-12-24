"""The interval writer never needs access to deletion receipts."""

import runpy
from pathlib import Path

import pytest
from psycopg import errors, sql

from tests.integration.test_postgres_deletion_writer_privileges import restricted_role, writer
from tests.integration.test_postgres_record_versions import _count, _insert, _position
from tests.integration.test_postgres_vnext_deletion import Host, _graph

__all__ = ["restricted_role", "writer"]
pytestmark = pytest.mark.integration


def _as_writer(conn, role):
    conn.execute("RESET ROLE")
    conn.execute(
        sql.SQL("GRANT INSERT, SELECT ON dungeonmind.knowledge_record_versions TO {}").format(role)
    )
    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
    assert not conn.execute("""
        SELECT has_any_column_privilege(current_user, 'dungeonmind.knowledge_deletion_receipts',
                       'SELECT,INSERT,UPDATE,REFERENCES')
            OR has_function_privilege(current_user,'dungeonmind.guard_record_identity()','EXECUTE')
            OR has_function_privilege(current_user,'dungeonmind.check_record_import()','EXECUTE')
            OR has_table_privilege(current_user,'dungeonmind.knowledge_record_versions',
                                   'DELETE,TRUNCATE,UPDATE,TRIGGER')
            AS allowed
    """).fetchone()["allowed"]


def test_restricted_record_writer_cannot_revive_deleted_entity_or_reference(
    pg, restricted_role, writer
):
    _graph(pg)
    host = Host(pg)
    preview = host.api.preview(request=host.request("entity", "ent:alice"))
    fence = host.fence(preview)
    host.api.confirm(
        request=preview["request"],
        preview_sha256=fence["preview_sha256"],
        purge_id=fence["purge_id"],
        confirmed=True,
    )
    conn, role, _ = restricted_role
    _as_writer(conn, role)
    pos = _position(conn)
    with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
        conn.execute("SELECT receipt FROM dungeonmind.knowledge_deletion_receipts")
    with pytest.raises(errors.RaiseException, match="deleted native"), conn.transaction():
        _insert(conn, pos)
    with pytest.raises(errors.RaiseException, match="deleted native"), conn.transaction():
        _insert(
            conn,
            pos,
            kind="assertions",
            key="a",
            body=dict(assertion_id="a", value=dict(kind="entity_ref", entity_id="ent:alice")),
        )
    _insert(conn, pos, key="ent:bob", body={"entity_id": "ent:bob"})
    assert _count(conn) == 1


def _migration(conn, monkeypatch):
    path = Path(__file__).parents[2] / "migrations" / "versions" / "0035_record_guard.py"
    migration = runpy.run_path(str(path))
    monkeypatch.setattr(migration["op"], "execute", conn.execute)
    return migration


def test_populated_downgrade_reinstates_invoker_and_reupgrade_keeps_rows(
    pg, restricted_role, writer, monkeypatch
):
    _graph(pg)
    conn, role, _ = restricted_role
    migration = _migration(conn, monkeypatch)
    _as_writer(conn, role)
    conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
    pos = _position(conn)
    _insert(conn, pos)
    conn.execute("RESET ROLE")
    migration["downgrade"]()
    assert _count(conn) == 1
    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
    with (
        pytest.raises(errors.InsufficientPrivilege, match="knowledge_deletion_receipts"),
        conn.transaction(),
    ):
        _insert(conn, pos, key="ent:bob", body={"entity_id": "ent:bob"})
    conn.execute("RESET ROLE")
    migration["upgrade"]()
    _as_writer(conn, role)
    _insert(conn, pos, key="ent:bob", body={"entity_id": "ent:bob"})
    assert _count(conn) == 2


def test_invalid_definer_cannot_silently_accept_new_rows(pg):
    _graph(pg)
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute("ALTER FUNCTION dungeonmind.guard_record_identity() OWNER TO CURRENT_USER")
        with (
            pytest.raises(errors.RaiseException, match="invalid record identity"),
            conn.transaction(),
        ):
            _insert(conn, _position(conn))
        assert _count(conn) == 0


@pytest.mark.parametrize("damage", ["privileges", "trigger"])
def test_upgrade_refuses_missing_lock_or_ledger_access(pg, monkeypatch, damage):
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        migration = _migration(conn, monkeypatch)
        migration["downgrade"]()
        if damage == "trigger":
            conn.execute(
                """ALTER TABLE dungeonmind.knowledge_record_versions
                   DISABLE TRIGGER check_record_import"""
            )
        else:
            conn.execute(
                """REVOKE SELECT(receipt) ON dungeonmind.knowledge_deletion_receipts
                   FROM dungeonmind_deletion_guard"""
            )
        with pytest.raises(
            errors.RaiseException, match=r"unsafe record guard|missing record import"
        ):
            migration["upgrade"]()
