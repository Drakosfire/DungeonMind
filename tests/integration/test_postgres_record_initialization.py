"""Record-native empty creation, with no conversion privileges or snapshot writer."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from psycopg import errors, sql

from dungeonmind.application.vnext import create_empty_space, initialize_empty_knowledge_space
from dungeonmind.application.vnext.errors import (
    KnowledgePublicationIdempotencyConflictError,
    KnowledgePublicationOutcomeUnknownError,
    KnowledgeStaleParentRevisionError,
)
from dungeonmind.application.vnext.materialization import (
    NATIVE_AUDIENCE_GRAPH_SCHEMA,
    NATIVE_VNEXT_GRAPH_SCHEMA,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import vnext_knowledge
from dungeonmind.infrastructure.postgres.record_genesis import GenesisSelection, read_record_genesis
from dungeonmind.infrastructure.postgres.record_initialization import (
    PostgresRecordGenesisRepository,
)
from tests.integration.test_postgres_deletion_writer_privileges import restricted_role, writer
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_source import _operation
from tests.unit.test_vnext_native_source_admission import NOW, _domain, _profile

__all__ = ["restricted_role", "writer"]
pytestmark = pytest.mark.integration
SPACE = "space:new-world"


def _create(repo, schema=NATIVE_VNEXT_GRAPH_SCHEMA, *, key="genesis", created_at=NOW):
    return initialize_empty_knowledge_space(
        repository=repo,
        space_id=SPACE,
        initialization_id=key,
        created_at=created_at,
        domain_contract=_domain(),
        semantic_profile=_profile(),
        graph_schema=schema,
    )


@pytest.mark.parametrize("schema", [NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA])
def test_empty_creation_and_exact_retry_after_record_edit(pg, monkeypatch, schema):
    db = pg.database
    repo = PostgresRecordGenesisRepository(db)

    def forbidden(*args, **kwargs):
        pytest.fail("snapshot writer")

    monkeypatch.setattr(vnext_knowledge, "_insert_artifact", forbidden)
    monkeypatch.setattr(vnext_knowledge, "_insert_revision", forbidden)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, other = pool.map(lambda _: _create(repo, schema), range(2))
    assert first == other
    assert len(repo.head_events(SPACE)) == 1
    selection = GenesisSelection(SPACE, "genesis", first.published_revision_id)
    root = read_record_genesis(db, selection=selection, authorize=lambda _, pin: pin == selection)
    assert root.receipt == first
    with db.transaction() as conn:
        assert conn.execute(
            "SELECT record_backed,graph_payload FROM dungeonmind.knowledge_revisions"
        ).fetchall() == [dict(record_backed=True, graph_payload=None)]
        for table in ("knowledge_record_versions", "knowledge_native_read_artifacts"):
            assert not conn.execute(f"SELECT FROM dungeonmind.{table}").fetchone()
    pins = dict(domain_contract=_domain(), semantic_profile=_profile())
    source = _operation(root.revision, pins)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    child = source.read(db, intent).publication_receipt.published_revision_id
    assert _create(repo, schema) == first
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        _create(repo, schema, created_at=NOW + timedelta(seconds=1))
    with pytest.raises(KnowledgeStaleParentRevisionError):
        _create(repo, schema, key="different")
    assert repo.get_head(SPACE).head_revision_id == child
    assert len(repo.head_events(SPACE)) == 2


def test_failed_creation_leaves_no_registration_and_existing_snapshot_stays_put(pg):
    db = pg.database

    def interrupt():
        raise RuntimeError("interrupted")

    repo = PostgresRecordGenesisRepository(db, after_receipt_insert=interrupt)
    with pytest.raises(KnowledgePublicationOutcomeUnknownError):
        _create(repo)
    with db.transaction() as conn:
        assert not conn.execute("SELECT FROM dungeonmind.knowledge_graph_storage").fetchone()
    assert repo.get_head(SPACE) is None
    receipt = _create(vnext_knowledge.PostgresKnowledgeRevisionRepository(db))
    with pytest.raises(PersistenceIntegrityError, match="new record storage"):
        _create(repo)
    assert repo.get_head(SPACE).head_revision_id == receipt.published_revision_id
    assert len(repo.head_events(SPACE)) == 1


@pytest.mark.parametrize("restricted_role", ["repeatable_read"], indirect=True)
def test_create_needs_no_permission_to_change_existing_registrations(restricted_role, writer):
    conn, role, _ = restricted_role
    conn.execute("RESET ROLE")
    conn.execute(
        sql.SQL("""
        GRANT SELECT ON dungeonmind.knowledge_graph_storage,
            dungeonmind.knowledge_record_versions TO {}
    """).format(role)
    )
    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
    first = _create(PostgresRecordGenesisRepository(writer.database))
    assert first.space_id == SPACE
    with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
        conn.execute("UPDATE dungeonmind.knowledge_graph_storage SET record_backed=false")
    conn.execute("INSERT INTO dungeonmind.knowledge_spaces VALUES ('other',now())")
    conn.execute("RESET ROLE")
    assert conn.execute(
        "SELECT space_id, record_backed FROM dungeonmind.knowledge_graph_storage ORDER BY space_id"
    ).fetchall() == [
        dict(space_id="other", record_backed=False),
        dict(space_id=SPACE, record_backed=True),
    ]


def test_missing_registration_trigger_cannot_silently_select_snapshots(pg, monkeypatch):
    db = pg.database
    repo = PostgresRecordGenesisRepository(db)
    with db.transaction() as conn:
        _migration(conn, monkeypatch, "0052_record_genesis")["downgrade"]()
    try:
        with pytest.raises(PersistenceIntegrityError, match="new record storage"):
            _create(repo)
        assert repo.get_head(SPACE) is None
    finally:
        with db.transaction() as conn:
            _migration(conn, monkeypatch, "0052_record_genesis")["upgrade"]()
    assert _create(repo).space_id == SPACE


@pytest.mark.parametrize("restricted_role", ["repeatable_read"], indirect=True)
@pytest.mark.parametrize("schema", [NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA])
def test_minted_record_genesis_under_restricted_role(restricted_role, writer, schema):
    conn, role, _ = restricted_role
    conn.execute("RESET ROLE")
    conn.execute(
        sql.SQL("""
            GRANT SELECT ON dungeonmind.knowledge_graph_storage,
                dungeonmind.knowledge_record_versions TO {}
        """).format(role)
    )
    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
    repo = PostgresRecordGenesisRepository(writer.database)
    request = dict(
        repository=repo,
        allocation_id="fixture:record-allocation",
        domain_contract=_domain(),
        semantic_profile=_profile(),
        graph_schema=schema,
    )

    first = create_empty_space(**request, created_at=NOW)
    assert create_empty_space(**request, created_at=NOW + timedelta(seconds=1)) == first
    assert repo.get_space_provisioning_receipt(request["allocation_id"]) == first
    assert repo.get_head(first.space_id).head_revision_id == (
        first.publication_receipt.published_revision_id
    )
    assert conn.execute(
        "SELECT record_backed, graph_payload FROM dungeonmind.knowledge_revisions"
    ).fetchall() == [dict(record_backed=True, graph_payload=None)]
    assert not conn.execute("SELECT FROM dungeonmind.knowledge_native_read_artifacts").fetchone()

    conn.execute("INSERT INTO dungeonmind.knowledge_spaces VALUES ('other',now())")
    assert conn.execute(
        "SELECT record_backed FROM dungeonmind.knowledge_graph_storage WHERE space_id='other'"
    ).fetchone() == dict(record_backed=False)
