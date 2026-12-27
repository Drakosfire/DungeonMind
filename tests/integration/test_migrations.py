"""Migration and schema presence proofs against live PostgreSQL."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest

from tests.integration.conftest import RECOVERY_SCHEMA

REPO_ROOT = Path(__file__).resolve().parents[2]

EXPECTED_TABLES = {
    "worlds",
    "campaigns",
    "graph_revisions",
    "world_graph_heads",
    "world_graph_head_events",
    "finalized_review_publications",
    "source_artifacts",
    "source_revisions",
    "evidence_refs",
    "graph_contributions",
    "contribution_reviews",
    "identity_decisions",
    "retrieval_sessions",
    "mind_threads",
    "mind_turns",
    "embedding_runs",
    "active_embedding_runs",
    "semantic_documents",
    "existing_world_adoptions",
    "reviewed_world_initializations",
    "knowledge_spaces",
    "knowledge_graph_storage",
    "knowledge_deletion_receipts",
    "world_identity_claim",
    "deletion_decision",
    "knowledge_revisions",
    "knowledge_record_versions",
    "selective_read_activations",
    "selective_read_proofs",
    "selective_read_records",
    "selective_read_buckets",
    "knowledge_heads",
    "knowledge_head_events",
    "knowledge_publication_receipts",
    "knowledge_prospective_publication_results",
    "knowledge_native_source_authority",
    "knowledge_native_source_admissions",
    "knowledge_native_source_spans",
    "knowledge_native_span_terms",
    "knowledge_native_source_extensions",
    "knowledge_native_source_publications",
    "knowledge_native_pdf_sources",
    "knowledge_operator_source_preparations",
    "knowledge_operator_source_artifacts",
    "knowledge_operator_source_attestations",
    "knowledge_space_provisioning_receipts",
    "adopted_assertion_withdrawals",
}


def _replace_db(url: str, dbname: str) -> str:
    parsed = urlparse(url)
    return urlunparse(parsed._replace(path=f"/{dbname}"))


def _admin_url(url: str) -> str:
    # Official postgres image accepts connections to the maintenance DB.
    return _replace_db(url, "postgres")


@pytest.mark.integration
def test_vector_extension_and_schema_tables(db) -> None:
    with db.connect() as conn:
        ext = conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'").fetchone()
        assert ext is not None

        rows = conn.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'dungeonmind'
            """
        ).fetchall()
        names = {row["table_name"] for row in rows}
        missing = EXPECTED_TABLES - names
        assert not missing, f"missing tables: {sorted(missing)}"

        version = conn.execute("SELECT version_num FROM dungeonmind.alembic_version").fetchone()
        assert version is not None
        assert version["version_num"] == RECOVERY_SCHEMA

        constraints = conn.execute(
            """
            SELECT pg_get_constraintdef(oid) AS definition,
                   confrelid = 'dungeonmind.graph_contributions'::regclass AS contribution_target
            FROM pg_constraint
            WHERE conrelid = 'dungeonmind.finalized_review_publications'::regclass
            """
        ).fetchall()
        constraint_text = "\n".join(row["definition"].replace('"', "") for row in constraints)
        assert "PRIMARY KEY (world_id, operation_id)" in constraint_text
        assert "UNIQUE (world_id, review_id)" in constraint_text
        assert "UNIQUE (world_id, published_revision_id)" in constraint_text
        assert "FOREIGN KEY (world_id, reviewed_contribution_id)" in constraint_text
        assert any(
            row["contribution_target"]
            and "FOREIGN KEY (world_id, reviewed_contribution_id)" in row["definition"]
            for row in constraints
        )


@pytest.mark.integration
def test_guard_has_only_the_declared_bindings_and_ledger_columns(db) -> None:
    guard = "dungeonmind_deletion_guard"
    with db.connect() as conn:
        proc = conn.execute("""
            SELECT pg_get_userbyid(proowner) AS owner, prosecdef, proconfig,
                   has_schema_privilege(proowner,'dungeonmind','CREATE') AS can_create,
                   has_any_column_privilege(proowner,'dungeonmind.knowledge_deletion_receipts',
                                            'INSERT, UPDATE, REFERENCES') AS can_write,
                   has_table_privilege(proowner,'dungeonmind.knowledge_deletion_receipts',
                                       'DELETE, TRUNCATE, TRIGGER') AS can_remove,
                   EXISTS (
                       SELECT FROM aclexplode(coalesce(proacl, acldefault('f', proowner))) a
                       WHERE a.grantee<>proowner
                   ) AS shared
            FROM pg_proc WHERE oid='dungeonmind.prevent_deleted_identity()'::regprocedure
        """).fetchone()
        assert proc["owner"] == guard and proc["prosecdef"]
        assert set(proc["proconfig"]) == {"search_path=pg_catalog, pg_temp", "row_security=off"}
        assert not any(proc[k] for k in ("can_create", "can_write", "can_remove", "shared"))
        cols = conn.execute(
            """
            SELECT attname FROM pg_attribute
            WHERE attrelid='dungeonmind.knowledge_deletion_receipts'::regclass
              AND attnum>0 AND NOT attisdropped
              AND has_column_privilege(%s, attrelid, attnum, 'SELECT')
        """,
            (guard,),
        ).fetchall()
        assert {c["attname"] for c in cols} == {
            "space_key",
            "target_kind",
            "target_key",
            "allocation_key",
            "artifact_key",
            "receipt",
        }
        bindings = conn.execute("""
            SELECT n.nspname, c.relname, t.tgname, t.tgenabled, t.tgtype
            FROM pg_trigger t JOIN pg_class c ON t.tgrelid=c.oid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE tgfoid='dungeonmind.prevent_deleted_identity()'::regprocedure
        """).fetchall()
        assert len(bindings) == 5
        assert {row["relname"] for row in bindings} == {
            "knowledge_spaces",
            "knowledge_space_provisioning_receipts",
            "knowledge_revisions",
            "knowledge_native_pdf_sources",
            "knowledge_native_source_admissions",
        }
        for row in bindings:
            assert row["nspname"] == "dungeonmind"
            assert row["tgname"] == "deleted_identity"
            assert row["tgenabled"] == "O" and row["tgtype"] == 5  # AFTER INSERT FOR EACH ROW


@pytest.mark.integration
def test_restore_under_an_unexpected_definer_refuses_writes(db) -> None:
    from psycopg import errors

    with db.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute("ALTER FUNCTION dungeonmind.prevent_deleted_identity() OWNER TO CURRENT_USER")
        with pytest.raises(errors.RaiseException, match="unexpected deletion guard owner"):
            conn.execute(
                "INSERT INTO dungeonmind.knowledge_spaces VALUES ('fixture:bad-restore', now())"
            )


@pytest.mark.integration
def test_migrate_recovery_schema_roundtrip(database_url: str) -> None:
    """empty → upgrade → assert → downgrade base → upgrade → smoke publish."""
    psycopg = pytest.importorskip("psycopg")
    from tests.conftest import make_publish

    dbname = f"dm_mig_{uuid.uuid4().hex[:12]}"
    admin = _admin_url(database_url)
    target = _replace_db(database_url, dbname)

    with psycopg.connect(admin, autocommit=True) as conn:
        try:
            conn.execute(f'CREATE DATABASE "{dbname}"')
        except psycopg.Error as exc:
            pytest.skip(f"cannot CREATE DATABASE (need CREATEDB): {exc}")

    env = {**os.environ, "DUNGEONMIND_DATABASE_URL": target}
    try:
        # A failure *inside* 0027 must also roll back 0026, so older writers
        # never see the broken intermediate trigger. Use only this scratch DB.
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "0025_native_span_terms"],
            cwd=REPO_ROOT,
            env=env,
            check=True,
        )
        with psycopg.connect(target) as conn:
            conn.execute(
                "INSERT INTO dungeonmind.knowledge_spaces VALUES ('fixture:existing', now())"
            )
        for grant, revoke, reason in (
            (
                "GRANT CREATE ON SCHEMA dungeonmind TO dungeonmind_deletion_guard",
                "REVOKE CREATE ON SCHEMA dungeonmind FROM dungeonmind_deletion_guard",
                "unsafe deletion guard owner",
            ),
            (
                "ALTER DEFAULT PRIVILEGES IN SCHEMA dungeonmind "
                "GRANT SELECT ON TABLES TO dungeonmind_deletion_guard",
                "ALTER DEFAULT PRIVILEGES IN SCHEMA dungeonmind "
                "REVOKE SELECT ON TABLES FROM dungeonmind_deletion_guard",
                "unexpected deletion receipt privileges",
            ),
            (
                "ALTER DEFAULT PRIVILEGES IN SCHEMA dungeonmind "
                "GRANT EXECUTE ON FUNCTIONS TO dungeonmind_deletion_guard",
                "ALTER DEFAULT PRIVILEGES IN SCHEMA dungeonmind "
                "REVOKE EXECUTE ON FUNCTIONS FROM dungeonmind_deletion_guard",
                "unexpected deletion guard execute grant",
            ),
        ):
            with psycopg.connect(target) as conn:
                conn.execute(grant)
            refused = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", RECOVERY_SCHEMA],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert refused.returncode and reason in refused.stderr
            with psycopg.connect(target) as conn:
                assert conn.execute("""
                    SELECT version_num, to_regclass('dungeonmind.knowledge_deletion_receipts'),
                           (SELECT count(*) FROM dungeonmind.knowledge_spaces)
                    FROM dungeonmind.alembic_version
                """).fetchone() == ("0025_native_span_terms", None, 1)
                conn.execute(revoke)
        for args in (
            ["upgrade", RECOVERY_SCHEMA],
            ["downgrade", "0026_confirmed_deletion"],
            ["upgrade", RECOVERY_SCHEMA],
            ["downgrade", "0013_adopted_withdrawal_v1"],
            ["upgrade", RECOVERY_SCHEMA],
            ["downgrade", "base"],
            ["upgrade", RECOVERY_SCHEMA],
        ):
            result = subprocess.run(
                [sys.executable, "-m", "alembic", *args],
                cwd=REPO_ROOT,
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            assert result.returncode == 0, (
                f"alembic {' '.join(args)} failed:\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

        from dungeonmind.infrastructure.postgres import (
            PostgresDatabase,
            PostgresWorldGraphRepository,
        )

        database = PostgresDatabase(target)
        with database.connect() as conn:
            version = conn.execute("SELECT version_num FROM dungeonmind.alembic_version").fetchone()
            assert version["version_num"] == RECOVERY_SCHEMA
            tables = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM information_schema.tables
                WHERE table_schema = 'dungeonmind'
                  AND table_name = ANY(%s)
                """,
                (list(EXPECTED_TABLES),),
            ).fetchone()
            assert tables["n"] == len(EXPECTED_TABLES)

        graph = PostgresWorldGraphRepository(database)
        envelope = graph.publish_revision(make_publish(world_id="world:mig-smoke"))
        assert graph.get_head("world:mig-smoke").head_revision_id == envelope.revision_id  # type: ignore[union-attr]

        # Upgrade the last supported writer schema with both kinds of identities.
        from tests.integration.test_world_identity_claim import _insert, _key, _state

        def migrate(*args):
            return subprocess.run(
                [sys.executable, "-m", "alembic", *args],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
            )

        result = migrate("downgrade", "0027_deletion_guard_owner")
        assert result.returncode == 0, result.stderr
        with database.connect() as conn:
            _insert(conn, "live", False)
            _insert(conn, "retired", True)
            _insert(conn, "conflict", False)
            _insert(conn, "conflict", True)
        result = migrate("upgrade", RECOVERY_SCHEMA)
        assert result.returncode != 0 and "world_identity_claim_pkey" in result.stderr
        with database.connect() as conn:
            assert conn.execute("""
                SELECT version_num, to_regclass('dungeonmind.world_identity_claim') AS claims
                FROM dungeonmind.alembic_version
            """).fetchone() == dict(version_num="0027_deletion_guard_owner", claims=None)
            conn.execute("DELETE FROM dungeonmind.knowledge_spaces WHERE space_id='conflict'")
            conn.execute("INSERT INTO dungeonmind.worlds VALUES ('conflict', now())")
        result = migrate("upgrade", RECOVERY_SCHEMA)
        assert result.returncode != 0 and "world_identity_claim_pkey" in result.stderr
        with database.connect() as conn:
            conn.execute("DELETE FROM dungeonmind.worlds WHERE world_id='conflict'")
            _insert(conn, "damaged", True, receipt={"purge_id": "wrong"})
        result = migrate("upgrade", RECOVERY_SCHEMA)
        assert result.returncode != 0 and "receipt_purge_identity" in result.stderr
        with database.connect() as conn:
            assert conn.execute("""
                SELECT to_regclass('dungeonmind.deletion_decision') AS decisions,
                       to_regclass('dungeonmind.world_identity_claim') AS claims
            """).fetchone() == dict(decisions=None, claims=None)
            conn.execute("""
                ALTER TABLE dungeonmind.knowledge_deletion_receipts
                    DISABLE TRIGGER protect_deletion_receipt;
                DELETE FROM dungeonmind.knowledge_deletion_receipts
                    WHERE receipt #>> '{receipt,purge_id}' = 'wrong';
                ALTER TABLE dungeonmind.knowledge_deletion_receipts
                    ENABLE TRIGGER protect_deletion_receipt;
            """)
        result = migrate("upgrade", RECOVERY_SCHEMA)
        assert result.returncode == 0, result.stderr
        with database.connect() as conn:
            assert conn.execute("""
                SELECT legacy, retired FROM dungeonmind.world_identity_claim
                WHERE space_key=%s
            """, (_key("world:mig-smoke"),)).fetchall() == [dict(legacy=True, retired=False)]
            assert conn.execute("""
                SELECT legacy, retired FROM dungeonmind.world_identity_claim
                WHERE space_key=%s ORDER BY legacy
            """, (_key("retired"),)).fetchall() == [
                dict(legacy=False, retired=True), dict(legacy=True, retired=True),
            ]
            assert conn.execute("""
                SELECT count(*) AS n FROM dungeonmind.deletion_decision d
                JOIN dungeonmind.knowledge_deletion_receipts r USING (operation_id, purge_id)
                WHERE d.committed AND d.cancellation IS NULL AND d.fingerprint IS NULL
            """).fetchone() == dict(n=2)
            assert _state(conn, "live") == dict(live=True, retired=False, claim=False)
            assert _state(conn, "retired") == dict(live=False, retired=True, claim=True)
        _roundtrip_native_positions(database, migrate)
        result = migrate("downgrade", "0027_deletion_guard_owner")
        assert result.returncode != 0 and "cannot downgrade permanent deletion" in result.stderr
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (dbname,),
            )
            conn.execute(f'DROP DATABASE IF EXISTS "{dbname}"')


def _roundtrip_native_positions(database, migrate):
    from dungeonmind.infrastructure.postgres.relational_history import _lineage, rehearse_history
    from dungeonmind.infrastructure.postgres.vnext_knowledge import (
        PostgresKnowledgeRevisionRepository,
    )
    from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

    result = migrate("downgrade", "0029_deletion_decision")
    assert result.returncode == 0, result.stderr
    repo = PostgresKnowledgeRevisionRepository(database)
    first = repo.publish_revision(genesis_command())
    repo.publish_revision(genesis_command().model_copy(update={"space_id": "space:other"}))
    rid = first.revision.revision_id
    second = repo.publish_revision(
        genesis_command(parent_revision_id=rid, expected_parent_revision_id=rid)
    )
    with database.connect() as conn:
        positions = _lineage(conn, SPACE)
        assert positions[1][0] > positions[0][0] + 1
        assert [item[1] for item in positions] == [rid, second.revision.revision_id]
        conn.execute(
            "UPDATE dungeonmind.knowledge_head_events SET previous_revision_id=NULL "
            "WHERE event_id=%s",
            (positions[1][0],),
        )
    result = migrate("upgrade", RECOVERY_SCHEMA)
    assert result.returncode != 0 and "native publication history" in result.stderr
    with database.connect() as conn:
        assert conn.execute("""
            SELECT version_num, to_regclass('dungeonmind.native_space_position') AS position
            FROM dungeonmind.alembic_version
        """).fetchone() == dict(version_num="0029_deletion_decision", position=None)
        conn.execute(
            "UPDATE dungeonmind.knowledge_head_events SET previous_revision_id=%s "
            "WHERE event_id=%s",
            (rid, positions[1][0]),
        )
    for args in (
        ("upgrade", RECOVERY_SCHEMA),
        ("downgrade", "0029_deletion_decision"),
        ("upgrade", RECOVERY_SCHEMA),
    ):
        result = migrate(*args)
        assert result.returncode == 0, result.stderr
        with database.connect() as conn:
            assert _lineage(conn, SPACE) == positions
        assert repo.get_revision(SPACE, rid) == first
        assert repo.get_revision(SPACE, second.revision.revision_id) == second
        assert rehearse_history(database, space_id=SPACE).retained_revisions == 2
