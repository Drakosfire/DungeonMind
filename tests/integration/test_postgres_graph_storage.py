"""Snapshot registration and release are atomic with native space identity."""

import runpy
from pathlib import Path

import pytest
from psycopg import errors

from dungeonmind.domain.canonical import sha256_text
from tests.integration.test_postgres_deletion_writer_privileges import restricted_role, writer
from tests.integration.test_postgres_vnext_deletion import Host, _graph
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["restricted_role", "writer"]
pytestmark = pytest.mark.integration


def _registrations(conn):
    return conn.execute(
        """SELECT space_id,space_key,record_backed
           FROM dungeonmind.knowledge_graph_storage ORDER BY space_id"""
    ).fetchall()


def _snapshot(space):
    return dict(space_id=space, space_key=sha256_text(space), record_backed=False)


def _migration(conn, monkeypatch, name="0036_graph_storage"):
    path = Path(__file__).parents[2] / "migrations" / "versions" / f"{name}.py"
    migration = runpy.run_path(str(path))
    monkeypatch.setattr(migration["op"], "execute", conn.execute)
    return migration


def test_backfill_and_snapshot_world_removal_preserve_other_spaces(pg, monkeypatch):
    _graph(pg)
    with pg.database.transaction() as conn:
        migration = _migration(conn, monkeypatch)
        binding = _migration(conn, monkeypatch, "0037_revision_storage")
        receipt = _migration(conn, monkeypatch, "0038_receipt_storage")
        checkpoint = _migration(conn, monkeypatch, "0039_checkpoint_receipt")
        pdf = _migration(conn, monkeypatch, "0040_record_pdf_receipt")
        release = _migration(conn, monkeypatch, "0041_record_world_release")
        transition = _migration(conn, monkeypatch, "0051_record_storage")
        genesis = _migration(conn, monkeypatch, "0052_record_genesis")
        retirement = _migration(conn, monkeypatch, "0053_direct_record_retirement")
        retirement["downgrade"]()
        genesis["downgrade"]()
        transition["downgrade"]()
        release["downgrade"]()
        pdf["downgrade"]()
        checkpoint["downgrade"]()
        receipt["downgrade"]()
        binding["downgrade"]()
        migration["downgrade"]()
        conn.execute("INSERT INTO dungeonmind.knowledge_spaces VALUES ('other',now())")
        migration["upgrade"]()
        binding["upgrade"]()
        receipt["upgrade"]()
        checkpoint["upgrade"]()
        pdf["upgrade"]()
        release["upgrade"]()
        transition["upgrade"]()
        genesis["upgrade"]()
        retirement["upgrade"]()
        assert _registrations(conn) == [_snapshot(s) for s in sorted([SPACE, "other"])]
    host = Host(pg)
    preview = host.api.preview(request=host.request())
    fence = host.fence(preview)
    host.api.confirm(
        request=preview["request"],
        preview_sha256=fence["preview_sha256"],
        purge_id=fence["purge_id"],
        confirmed=True,
    )
    with pg.database.transaction() as conn:
        assert _registrations(conn) == [_snapshot("other")]


def test_restricted_writer_can_provision_and_lock_but_cannot_switch_storage(
    restricted_role, writer
):
    conn, _, _ = restricted_role
    conn.execute("INSERT INTO dungeonmind.knowledge_spaces VALUES ('first', now())")
    conn.execute("SELECT 1 FROM dungeonmind.knowledge_spaces FOR UPDATE")
    conn.execute("UPDATE dungeonmind.knowledge_spaces SET space_id='second'")
    conn.execute("UPDATE dungeonmind.knowledge_spaces SET space_id=space_id")
    assert not conn.execute("""
        SELECT has_any_column_privilege(current_user, 'dungeonmind.knowledge_graph_storage',
                     'INSERT,UPDATE,REFERENCES')
            OR has_table_privilege(current_user, 'dungeonmind.knowledge_graph_storage',
                     'DELETE,TRUNCATE,TRIGGER')
            OR has_function_privilege(current_user, 'dungeonmind.register_graph_storage()',
                     'EXECUTE') AS allowed
    """).fetchone()["allowed"]
    with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
        conn.execute("UPDATE dungeonmind.knowledge_graph_storage SET record_backed=true")
    conn.execute("RESET ROLE")
    assert _registrations(conn) == [_snapshot("second")]


def test_active_or_missing_registration_blocks_legacy_removal_and_downgrade(pg, monkeypatch):
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        migration = _migration(conn, monkeypatch)
        transition = _migration(conn, monkeypatch, "0051_record_storage")
        _migration(conn, monkeypatch, "0053_direct_record_retirement")["downgrade"]()
        transition["downgrade"]()
        conn.execute("INSERT INTO dungeonmind.knowledge_spaces VALUES ('test', now())")
        switch = "UPDATE dungeonmind.knowledge_graph_storage SET record_backed=true"
        with pytest.raises(errors.CheckViolation) as blocked, conn.transaction():
            conn.execute(switch)
        assert blocked.value.diag.constraint_name == "graph_storage_activation_pending"
        transition["upgrade"]()
        conn.execute(switch)
        for active in (True, False):
            if not active:
                conn.execute("DELETE FROM dungeonmind.knowledge_graph_storage")
            for statement in (
                "DELETE FROM dungeonmind.knowledge_spaces",
                "UPDATE dungeonmind.knowledge_spaces SET space_id='changed'",
            ):
                with (
                    pytest.raises(errors.RaiseException, match="snapshot storage"),
                    conn.transaction(),
                ):
                    conn.execute(statement)
            with pytest.raises(errors.RaiseException, match="cannot discard"), conn.transaction():
                migration["downgrade"]()


def test_wrong_registrar_owner_rolls_back_space_creation(pg):
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute("ALTER FUNCTION dungeonmind.register_graph_storage() OWNER TO CURRENT_USER")
        with (
            pytest.raises(errors.RaiseException, match="invalid graph storage"),
            conn.transaction(),
        ):
            conn.execute("INSERT INTO dungeonmind.knowledge_spaces VALUES ('test',now())")
        assert not _registrations(conn)
        assert not conn.execute("SELECT 1 FROM dungeonmind.knowledge_spaces").fetchone()
