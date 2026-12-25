"""Storage fences for logged intervals in a disposable, migrated database."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest
from psycopg import errors, sql
from psycopg.types.json import Jsonb

from dungeonmind.domain.canonical import sha256_text
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_vnext_deletion import Host, _graph
from tests.integration.test_postgres_vnext_pdf_deletion import _intent, _pdf
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

pytestmark = pytest.mark.integration
OTHER = "space:other"
ALICE = {"entity_id": "ent:alice", "schema_version": "dm_entity_v1"}


def _position(conn, space=SPACE):
    return conn.execute(
        "SELECT max(event_id) AS pos FROM dungeonmind.knowledge_head_events WHERE space_id=%s",
        (space,),
    ).fetchone()["pos"]


def _insert(conn, start, end=None, *, space=SPACE, kind="entities", key="ent:alice", body=ALICE):
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_record_versions
            (space_id, space_key, kind, record_id, start_at, end_at, body)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (space, sha256_text(space), kind, key, start, end, Jsonb(body)),
    )


def _count(conn, space=SPACE):
    return conn.execute(
        "SELECT count(*) AS n FROM dungeonmind.knowledge_record_versions WHERE space_id=%s",
        (space,),
    ).fetchone()["n"]


def test_intervals_are_half_open_nonoverlapping_and_bound_to_exact_space(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    first = repo.publish_revision(genesis_command())
    repo.publish_revision(genesis_command().model_copy(update={"space_id": OTHER}))
    with pg.database.transaction() as conn:
        a, foreign = _position(conn), _position(conn, OTHER)
    rid = first.revision.revision_id
    middle = repo.publish_revision(
        genesis_command(parent_revision_id=rid, expected_parent_revision_id=rid)
    )
    with pg.database.transaction() as conn:
        b = _position(conn)
    rid = middle.revision.revision_id
    repo.publish_revision(genesis_command(parent_revision_id=rid, expected_parent_revision_id=rid))
    with pg.database.transaction() as conn:
        c = _position(conn)
        assert a < foreign < b < c
        conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        with pytest.raises(errors.ForeignKeyViolation), conn.transaction():
            _insert(conn, foreign)
        with pytest.raises(errors.ForeignKeyViolation), conn.transaction():
            _insert(conn, a, foreign)
        for body in ({}, {"entity_id": None}, {"entity_id": "ent:bob"}, {"entity_id": 2}):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                _insert(conn, a, body=body)
        with pytest.raises(errors.CheckViolation), conn.transaction():
            _insert(conn, a, a)
        _insert(conn, c)
        _insert(conn, a, c)
        _insert(conn, foreign, space=OTHER)
        with pytest.raises(errors.ExclusionViolation), conn.transaction():
            _insert(conn, b, c)
        with pytest.raises(errors.RaiseException, match="immutable"), conn.transaction():
            conn.execute("UPDATE dungeonmind.knowledge_record_versions SET body='{}'")
        assert _count(conn) == 2
        assert _count(conn, OTHER) == 1


@pytest.mark.parametrize(
    ("target", "identifier"),
    [("world", SPACE), ("entity", "ent:alice"), ("assertion", "edge:0")],
)
def test_permanent_deletion_discards_staged_space_and_blocks_late_references(
    pg, target, identifier
):
    repo, _ = _graph(pg)
    repo.publish_revision(genesis_command().model_copy(update={"space_id": OTHER}))
    with pg.database.transaction() as conn:
        start = _position(conn)
        _insert(conn, start)
        _insert(conn, _position(conn, OTHER), space=OTHER)
    host = Host(pg)
    preview = host.api.preview(request=host.request(target, identifier))
    result = host.api.confirm(**host.fence(preview), confirmed=True)
    assert host.api.confirm(**host.fence(preview), confirmed=True) == result
    with pg.database.transaction() as conn:
        assert _count(conn) == 0
        assert _count(conn, OTHER) == 1
        if target == "world":
            with pytest.raises(errors.RaiseException, match="existing space"), conn.transaction():
                _insert(conn, start)
            return
        if target == "assertion":
            cases = [("assertions", identifier, {"assertion_id": identifier})]
        else:
            cases = [
                ("entities", identifier, ALICE),
                ("aliases", "alias", dict(alias_id="alias", entity_id=identifier)),
                ("assertions", "a", dict(assertion_id="a", subject_entity_id=identifier)),
                (
                    "assertions",
                    "a",
                    dict(assertion_id="a", value=dict(kind="entity_ref", entity_id=identifier)),
                ),
            ]
        for kind, key, body in cases:
            with pytest.raises(errors.RaiseException, match="deleted native"), conn.transaction():
                _insert(conn, start, kind=kind, key=key, body=body)
        _insert(conn, _position(conn), key="ent:bob", body={"entity_id": "ent:bob"})


def test_pdf_erasure_fences_both_source_ids_and_embedded_locators(pg):
    _, host, _, _, pdf = _pdf(pg)
    with pg.database.transaction() as conn:
        start = _position(conn)
        _insert(conn, start)
    preview = host.api.preview(request=_intent(host, pdf))
    host.api.confirm(**host.fence(preview), confirmed=True)
    with pg.database.transaction() as conn:
        assert _count(conn) == 0
        for fields in (
            dict(source_revision_id=pdf.source_revision_id),
            dict(source_artifact_id=pdf.source_artifact_id),
            dict(source_locator=f"before:{pdf.source_revision_id}:after"),
        ):
            with pytest.raises(errors.RaiseException, match="deleted native"), conn.transaction():
                _insert(
                    conn, start, kind="evidence", key="e", body=dict(evidence_ref_id="e", **fields)
                )


def test_reject_stale_snapshot_and_role_without_import_privileges(pg):
    _graph(pg)
    with pg.database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        start = _position(conn)
        with pytest.raises(errors.RaiseException, match="read committed"), conn.transaction():
            _insert(conn, start)
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        role = sql.Identifier(f"non_importer_{uuid4().hex}")
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA dungeonmind TO {}").format(role))
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
        with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
            _insert(conn, start)


@pytest.mark.parametrize("commit", [False, True])
def test_waiting_import_rechecks_deletion_after_space_lock(pg, commit):
    _graph(pg)
    connect = pg.database.connect
    with (
        connect() as first,
        connect() as second,
        connect() as observer,
        ThreadPoolExecutor(1) as pool,
    ):
        start = _position(first)
        first.execute(
            "SELECT FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE", (SPACE,)
        )
        second.execute("SET LOCAL statement_timeout='8s'")
        blocked = pool.submit(_insert, second, start)
        deadline = monotonic() + 4
        while not observer.execute(
            "SELECT %s=ANY(pg_blocking_pids(%s)) AS waiting",
            (first.info.backend_pid, second.info.backend_pid),
        ).fetchone()["waiting"]:
            if blocked.done():
                blocked.result()
                pytest.fail("import did not serialize with deletion")
            assert monotonic() < deadline
            sleep(0.01)
        _receipt(first)
        if commit:
            first.commit()
            with pytest.raises(errors.RaiseException, match="deleted native"):
                blocked.result()
            second.rollback()
        else:
            first.rollback()
            blocked.result()
            second.commit()
        assert _count(observer) == int(not commit)


def test_downgrade_cannot_silently_discard_versions(pg):
    _graph(pg)
    with pg.database.transaction() as conn:
        _insert(conn, _position(conn))
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "0030_native_revision_positions"],
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "cannot downgrade populated native record versions" in result.stderr
    with pg.database.transaction() as conn:
        assert _count(conn) == 1


def _receipt(conn):
    purge = "purge:" + "a" * 64
    record = dict(
        space_key=sha256_text(SPACE),
        target_kind="entity",
        target_key=sha256_text("ent:alice"),
        receipt=dict(purge_id=purge),
    )
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_deletion_receipts
            (operation_id,purge_id,space_key,target_kind,target_key,receipt,fingerprint)
            VALUES (%s,%s,%s,'entity',%s,%s,%s)""",
        (uuid4(), purge, record["space_key"], record["target_key"], Jsonb(record), "0" * 64),
    )


def test_receipt_only_role_invalidates_without_direct_table_or_function_grants(pg):
    _graph(pg)
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        _insert(conn, _position(conn))
        role = sql.Identifier(f"receipt_{uuid4().hex}")
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA dungeonmind TO {}").format(role))
        conn.execute(
            sql.SQL("GRANT INSERT ON dungeonmind.knowledge_deletion_receipts TO {}").format(role)
        )
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
        assert not conn.execute("""
            SELECT has_any_column_privilege(current_user, 'dungeonmind.knowledge_record_versions',
                    'SELECT,INSERT,UPDATE,REFERENCES')
                OR has_table_privilege(current_user, 'dungeonmind.knowledge_record_versions',
                    'DELETE,TRUNCATE,TRIGGER')
                OR has_function_privilege(current_user, 'dungeonmind.discard_record_import()',
                    'EXECUTE') AS allowed
        """).fetchone()["allowed"]
        _receipt(conn)
        conn.execute("RESET ROLE")
        assert _count(conn) == 0


def test_unexpected_owner_rolls_back_receipt_and_keeps_staged_rows(pg):
    _graph(pg)
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        _insert(conn, _position(conn))
        conn.execute("ALTER FUNCTION dungeonmind.discard_record_import() OWNER TO CURRENT_USER")
        with (
            pytest.raises(errors.RaiseException, match="invalid record discard"),
            conn.transaction(),
        ):
            _receipt(conn)
        assert _count(conn) == 1
        assert not conn.execute("SELECT FROM dungeonmind.knowledge_deletion_receipts").fetchall()
