"""Exercise normal publication with a disposable role unable to read deletion receipts."""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg import errors, sql

from dungeonmind.application.vnext import create_empty_space, publish_native_text_source_evidence
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.vnext_knowledge import _read_revision
from tests.integration.test_postgres_vnext_deletion import Host, _graph
from tests.integration.test_postgres_vnext_pdf_deletion import _pdf
from tests.unit.test_vnext_cas_publication import NOW, SPACE, genesis_command
from tests.unit.test_vnext_native_source_admission import _domain, _profile, _request

pytestmark = pytest.mark.integration


@pytest.fixture
def restricted_role(pg, request):
    # Roll back role creation and every grant even when a privilege assertion fails.
    name = f"test_graph_{uuid4().hex}"
    role = sql.Identifier(name)
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        if getattr(request, "param", None) == "repeatable_read":
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(role))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA dungeonmind TO {}").format(role))
        yield conn, role, name


@pytest.fixture
def writer(restricted_role):
    conn, role, name = restricted_role
    conn.execute(
        sql.SQL("""
            GRANT SELECT, INSERT ON dungeonmind.knowledge_spaces,
                dungeonmind.knowledge_revisions, dungeonmind.knowledge_heads,
                dungeonmind.knowledge_head_events, dungeonmind.knowledge_publication_receipts,
                dungeonmind.knowledge_space_provisioning_receipts,
                dungeonmind.knowledge_native_read_artifacts,
                dungeonmind.knowledge_native_pdf_sources,
                dungeonmind.knowledge_native_source_admissions,
                dungeonmind.knowledge_native_source_spans,
                dungeonmind.knowledge_native_span_terms TO {role};
            GRANT SELECT ON dungeonmind.knowledge_native_source_authority,
                dungeonmind.knowledge_native_source_withdrawals TO {role};
            GRANT UPDATE ON dungeonmind.knowledge_spaces, dungeonmind.knowledge_heads,
                dungeonmind.knowledge_native_source_authority TO {role};
            SET LOCAL ROLE {role}
        """).format(role=role)
    )
    assert conn.execute("SELECT current_user AS name").fetchone()["name"] == name
    assert not conn.execute("""
        SELECT has_any_column_privilege(current_user, 'dungeonmind.knowledge_deletion_receipts',
                                        'SELECT,INSERT,UPDATE,REFERENCES')
            OR has_table_privilege(current_user, 'dungeonmind.knowledge_deletion_receipts',
                                   'DELETE,TRUNCATE,TRIGGER')
            OR has_function_privilege(current_user, 'dungeonmind.prevent_deleted_identity()',
                                      'EXECUTE')
            OR has_function_privilege(current_user, 'dungeonmind.commit_deletion_decision()',
                                      'EXECUTE')
            OR has_any_column_privilege(current_user, 'dungeonmind.deletion_decision',
                                        'SELECT,INSERT,UPDATE,REFERENCES')
            OR has_table_privilege(current_user, 'dungeonmind.deletion_decision',
                                   'DELETE,TRUNCATE,TRIGGER')
            OR has_function_privilege(current_user, 'dungeonmind.claim_space_identity()',
                                      'EXECUTE')
            OR has_any_column_privilege(current_user, 'dungeonmind.world_identity_claim',
                                        'SELECT,INSERT,UPDATE,REFERENCES')
            OR has_table_privilege(current_user, 'dungeonmind.world_identity_claim',
                                   'DELETE,TRUNCATE,TRIGGER') AS allowed
    """).fetchone()["allowed"]

    # Keep repository calls on the same restricted connection. A failed publication
    # rolls back to its own savepoint and leaves the test role in effect.
    @contextmanager
    def transaction():
        with conn.transaction():
            yield conn

    return SimpleNamespace(database=SimpleNamespace(transaction=transaction))


def test_restricted_writer_can_admit_pdf_without_ledger_access(writer):
    with pytest.raises(errors.InsufficientPrivilege), writer.database.transaction() as conn:
        conn.execute("SELECT receipt FROM dungeonmind.knowledge_deletion_receipts WHERE FALSE")

    repo, _, _, _, pdf = _pdf(writer)
    assert repo.list_public_native_pdf_revisions(SPACE) == [pdf]


def test_restricted_writer_can_provision_and_publish_text(writer):
    repo = PostgresNativeSourceEvidenceRepository(writer.database)
    domain, profile = _domain(), _profile()
    allocation = create_empty_space(
        repository=repo,
        allocation_id="fixture:writer",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    assert repo.get_space_provisioning_receipt("fixture:writer") == allocation
    receipt = publish_native_text_source_evidence(
        repository=repo,
        request=_request(
            space_id=allocation.space_id,
            parent_revision_id=allocation.publication_receipt.published_revision_id,
        ),
        domain_contract=domain,
        semantic_profile=profile,
    )
    assert repo.get_head(allocation.space_id).head_revision_id == receipt.published_revision_id
    assert repo.get_revision(allocation.space_id, receipt.published_revision_id)


def test_restricted_writer_cannot_republish_retired_identity(pg, writer):
    _graph(pg)
    host = Host(pg)
    preview = host.api.preview(request=host.request("entity", "ent:alice"))
    rid = host.api.confirm(**host.fence(preview), confirmed=True)["result_revision_id"]
    repo = PostgresNativeSourceEvidenceRepository(writer.database)
    command = genesis_command(
        parent_revision_id=rid, expected_parent_revision_id=rid, operation_ids=["late"]
    )
    with pytest.raises(errors.RaiseException, match="deleted graph identity"):
        repo.publish_revision(command)
    assert repo.get_head(SPACE).head_revision_id == rid
    surviving = repo.get_revision(SPACE, rid).graph_payload
    assert repo.publish_revision(command.model_copy(update={"graph_payload": surviving}))


def test_column_scoped_reader_requires_retirement_marker(pg, restricted_role):
    _, rid = _graph(pg)
    conn, role, _ = restricted_role
    conn.execute(
        sql.SQL("""
            GRANT SELECT (space_id, revision_id, parent_revision_id, created_at, graph_schema,
                graph_payload_sha256, schema_version, record_fingerprint, revision_payload,
                graph_payload) ON dungeonmind.knowledge_revisions TO {role};
            SET LOCAL ROLE {role}
        """).format(role=role)
    )
    with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
        _read_revision(conn, SPACE, rid)
    conn.execute(
        sql.SQL("""
            RESET ROLE;
            GRANT SELECT (retired_payload_sha256) ON dungeonmind.knowledge_revisions TO {role};
            SET LOCAL ROLE {role}
        """).format(role=role)
    )
    assert _read_revision(conn, SPACE, rid).revision.revision_id == rid
