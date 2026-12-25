"""Enforce storage at transaction commit, including an in-flight snapshot client."""

import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.authority import revision_from_command
from dungeonmind.application.vnext.records import StoredKnowledgeRevision
from dungeonmind.infrastructure.postgres.vnext_knowledge import (
    PostgresKnowledgeRevisionRepository,
    _insert_revision,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import _saved, copy_db
from tests.integration.test_postgres_relational_history import _publish
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("switch", [True, False])
def test_partial_conversion_cannot_commit_even_with_another_matching_space(copy_db, switch):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    other = repo.publish_revision(genesis_command().model_copy(update={"space_id": "other"}))
    if not switch:
        convert_fixture(copy_db, other.revision)
    first = _publish(repo, genesis_command().graph_payload)
    _publish(repo, first.graph_payload)
    before = _saved(copy_db)
    with (
        copy_db.connect() as conn,
        pytest.raises(errors.ForeignKeyViolation) as failure,
        conn.transaction(),
    ):
        if switch:
            conn.execute(
                "UPDATE dungeonmind.knowledge_graph_storage SET record_backed=true "
                "WHERE space_id=%s",
                (SPACE,),
            )
        changed = conn.execute(
            """UPDATE dungeonmind.knowledge_revisions SET graph_payload=NULL,
               record_backed=false WHERE space_id=%s AND revision_id=%s
               RETURNING record_backed""",
            (SPACE, first.revision.revision_id),
        ).fetchone()
        assert changed == {"record_backed": True}
    assert failure.value.diag.constraint_name == "native_revision_storage"
    assert _saved(copy_db) == before


@pytest.mark.parametrize("repeatable", [False, True])
def test_old_writer_cannot_append_a_snapshot_after_conversion(copy_db, repeatable):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    first = _publish(repo, genesis_command().graph_payload)
    parent = first.revision
    child = genesis_command(
        parent_revision_id=parent.revision_id,
        expected_parent_revision_id=parent.revision_id,
        operation_ids=["op:delayed"],
    )
    stored = StoredKnowledgeRevision.seal(revision_from_command(child), child.graph_payload)
    with copy_db.connect() as old:
        if repeatable:
            old.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert old.execute(
            "SELECT record_backed FROM dungeonmind.knowledge_graph_storage"
        ).fetchone() == {"record_backed": False}
        convert_fixture(copy_db, parent)
        before = _saved(copy_db)
        if repeatable:
            # The existing parent FK locks the converted parent at insert time.
            with pytest.raises(errors.SerializationFailure):
                _insert_revision(old, stored)
            old.rollback()
        else:
            _insert_revision(old, stored)
            with pytest.raises(errors.ForeignKeyViolation) as failure:
                old.commit()
            assert failure.value.diag.constraint_name == "native_revision_storage"
    assert _saved(copy_db) == before
    with copy_db.transaction() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM dungeonmind.knowledge_native_read_artifacts"
        ).fetchone() == {"n": 1}


def test_snapshot_writer_starting_after_conversion_cannot_commit(copy_db):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    first = _publish(repo, genesis_command().graph_payload)
    convert_fixture(copy_db, first.revision)
    before = _saved(copy_db)
    with (
        copy_db.connect() as conn,
        pytest.raises(errors.ForeignKeyViolation) as failure,
        conn.transaction(),
    ):
        changed = conn.execute(
            """UPDATE dungeonmind.knowledge_revisions
               SET graph_payload=%s, record_backed=true RETURNING record_backed""",
            (Jsonb(first.graph_payload),),
        ).fetchone()
        assert changed == {"record_backed": False}
    assert failure.value.diag.constraint_name == "native_revision_storage"
    assert _saved(copy_db) == before


def test_downgrade_refuses_converted_history(copy_db, monkeypatch):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    first = _publish(repo, genesis_command().graph_payload)
    convert_fixture(copy_db, first.revision)
    before = _saved(copy_db)
    with copy_db.connect() as conn, pytest.raises(errors.RaiseException, match="record-backed"):
        _migration(conn, monkeypatch, "0037_revision_storage")["downgrade"]()
    assert _saved(copy_db) == before
