"""The deletion service uses separate sessions and no ownership or role membership."""

import re
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.database import PostgresDatabase
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_conversion import _saved
from tests.integration.test_postgres_record_deletion_confirm import _fence
from tests.integration.test_postgres_record_export import _export
from tests.integration.test_postgres_vnext_deletion import Host

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _grant(conn, role):
    conn.execute(
        sql.SQL("""
            GRANT USAGE ON SCHEMA dungeonmind TO {role};
            GRANT SELECT ON dungeonmind.knowledge_spaces,
                dungeonmind.knowledge_revisions, dungeonmind.knowledge_heads,
                dungeonmind.knowledge_head_events, dungeonmind.knowledge_record_versions,
                dungeonmind.knowledge_graph_storage, dungeonmind.knowledge_deletion_receipts,
                dungeonmind.deletion_decision, dungeonmind.knowledge_publication_receipts,
                dungeonmind.knowledge_prospective_publication_results,
                dungeonmind.knowledge_space_provisioning_receipts,
                dungeonmind.knowledge_native_source_authority,
                dungeonmind.knowledge_native_source_admissions,
                dungeonmind.knowledge_native_source_publications,
                dungeonmind.knowledge_native_source_extensions,
                dungeonmind.knowledge_native_source_withdrawals,
                dungeonmind.knowledge_native_source_spans,
                dungeonmind.knowledge_native_span_terms,
                dungeonmind.knowledge_native_pdf_sources,
                dungeonmind.knowledge_operator_source_preparations,
                dungeonmind.knowledge_operator_source_artifacts, dungeonmind.worlds TO {role};
            GRANT SELECT, DELETE ON dungeonmind.knowledge_native_read_artifacts,
                dungeonmind.selective_read_records, dungeonmind.selective_read_buckets,
                dungeonmind.selective_read_proofs, dungeonmind.selective_read_activations TO {role};
            GRANT INSERT ON dungeonmind.knowledge_deletion_receipts,
                dungeonmind.knowledge_revisions, dungeonmind.knowledge_head_events,
                dungeonmind.knowledge_heads TO {role};
            GRANT UPDATE(head_revision_id,updated_at,schema_version)
                ON dungeonmind.knowledge_heads TO {role};
            GRANT UPDATE(retired_payload_sha256) ON dungeonmind.knowledge_revisions TO {role};
            GRANT DELETE ON dungeonmind.knowledge_record_versions TO {role};
            -- PostgreSQL requires some column UPDATE privilege for row locks.
            GRANT UPDATE(epoch) ON dungeonmind.knowledge_native_source_authority TO {role};
            GRANT UPDATE(space_id) ON dungeonmind.knowledge_spaces,
                dungeonmind.knowledge_record_versions, dungeonmind.knowledge_publication_receipts,
                dungeonmind.knowledge_native_source_admissions,
                dungeonmind.knowledge_native_source_extensions,
                dungeonmind.knowledge_native_source_publications TO {role};
        """).format(role=role)
    )


@contextmanager
def _service(db):
    name = "checkpoint_" + uuid4().hex
    role = sql.Identifier(name)
    with db.transaction() as conn:
        if not re.fullmatch("append_[a-f0-9]{32}", conn.info.dbname):
            raise RuntimeError("expected disposable append database")
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(role))
        _grant(conn, role)
    try:
        service = PostgresDatabase(make_conninfo(db._database_url, options=f"-c role={name}"))
        with service.transaction() as conn:
            assert conn.execute("SELECT current_user AS role").fetchone() == {"role": name}
            privileges = conn.execute("""
                SELECT has_schema_privilege(current_user,'dungeonmind','CREATE')
                    OR pg_has_role(current_user,'dungeonmind_deletion_guard','MEMBER')
                    OR has_any_column_privilege(current_user,
                        'dungeonmind.knowledge_graph_storage','UPDATE,INSERT')
                    OR has_table_privilege(current_user,
                        'dungeonmind.knowledge_graph_storage','DELETE,TRIGGER,TRUNCATE')
                    OR has_table_privilege(current_user,
                        'dungeonmind.knowledge_deletion_receipts','UPDATE,DELETE,TRIGGER,TRUNCATE')
                    OR has_table_privilege(current_user,
                        'dungeonmind.deletion_decision','INSERT,UPDATE,DELETE,TRIGGER,TRUNCATE')
                    OR has_table_privilege(current_user,
                        'dungeonmind.knowledge_native_pdf_sources','DELETE')
                    OR has_column_privilege(current_user,
                        'dungeonmind.knowledge_revisions','graph_payload','UPDATE') AS elevated
            """).fetchone()
            assert privileges == {"elevated": False}
        yield SimpleNamespace(database=service), role
    finally:
        with db.transaction() as conn:
            conn.execute(
                sql.SQL("""
                    REVOKE ALL ON ALL TABLES IN SCHEMA dungeonmind FROM {role};
                    REVOKE ALL ON FUNCTION dungeonmind.check_checkpoint_receipt() FROM {role};
                    REVOKE ALL ON FUNCTION dungeonmind.check_record_pdf_receipt() FROM {role};
                    REVOKE ALL ON FUNCTION dungeonmind.release_record_world(text) FROM {role};
                    REVOKE ALL ON SCHEMA dungeonmind FROM {role};
                    DROP ROLE {role}
                """).format(role=role)
            )


def test_restricted_deletion_requires_separate_checkpoint_permission_and_recovers(admitted):
    db, _, _ = admitted
    _, person, ids = _person(admitted)
    with _service(db) as (pg, role):
        host = Host(pg)
        fence = _fence(host, "entity", ids["entity-op"])
        before = _saved(db)
        with pytest.raises(PersistenceIntegrityError, match="checkpoint receipt guards"):
            host.api.confirm(**fence, confirmed=True)
        assert _saved(db) == before
        with db.transaction() as conn:
            conn.execute(
                sql.SQL(
                    "GRANT EXECUTE ON FUNCTION dungeonmind.check_checkpoint_receipt() TO {}"
                ).format(role)
            )
        saved = host.api.confirm(**fence, confirmed=True)
        assert _export(db, person) is None
        assert _export(db, saved["result_revision_id"])
        with db.transaction() as conn:
            conn.execute(
                sql.SQL(
                    "REVOKE EXECUTE ON FUNCTION dungeonmind.check_checkpoint_receipt() FROM {}"
                ).format(role)
            )
        recovery = Host(pg)
        recovery.scope = {**host.scope, "mode": "recovery"}
        assert recovery.api.receipt(**fence) == saved
        assert recovery.api.confirm(**fence, confirmed=True) == saved
        assert recovery.api.decision(**fence) == {"status": "committed", "receipt": saved}
