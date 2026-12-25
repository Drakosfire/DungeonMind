"""A converted World can retire an object before its first record append."""

import pytest

from dungeonmind.domain.canonical import canonical_json
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _args, _fixture_checkpoint
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_export import _export
from tests.integration.test_postgres_record_retirement import _plan
from tests.unit.test_vnext_cas_publication import genesis_command
from tests.unit.test_vnext_record_checkpoint import _prepare

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def converted(copy_db):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    graph = genesis_command().graph_payload
    graph["entities"].extend(
        {"schema_version": "dm_entity_v1", "entity_id": key} for key in ("ent:02", "ent:01")
    )
    original = repo.publish_revision(genesis_command(payload=graph))
    convert_fixture(copy_db, original.revision)
    return copy_db, original


def test_two_checkpoints_before_first_append_keep_import_order_and_omitted_defaults(converted):
    db, original = converted
    root = original.revision.revision_id
    first = _fixture_checkpoint(db, _args(db, root, "entity", "ent:02"))
    rid = first.revision.revision_id
    assert _export(db, root) is None
    assert _export(db, rid) == first._payload_json.encode()
    expected = original.graph_payload
    del expected["entities"][1]
    assert _export(db, rid) == canonical_json(expected).encode()
    second = _fixture_checkpoint(db, _args(db, rid, "entity", "ent:01", (root,)))
    assert _export(db, rid) is None
    assert _export(db, second.revision.revision_id) == second._payload_json.encode()
    args = _args(db, second.revision.revision_id, "entity", "ent:alice", (root, rid))
    assert len(_plan(db, args["request"]).residuals) == 3


@pytest.mark.parametrize("damage", ["preview", "target"])
def test_invalid_first_checkpoint_blocks_export_and_next_retirement(converted, damage):
    db, original = converted
    root = original.revision.revision_id
    first = _fixture_checkpoint(db, _args(db, root, "entity", "ent:02"), damage=damage)
    with pytest.raises(PersistenceIntegrityError, match="checkpoint link"):
        _export(db, first.revision.revision_id)
    args = _prepare(first.revision, first.graph_payload, "entity", "ent:01", (root,))
    with pytest.raises(PersistenceIntegrityError, match="checkpoint link"):
        _plan(db, args["request"])


@pytest.mark.parametrize(
    "operations",
    [
        ["permanent-delete:old"],
        ["permanent-delete:old", "record-decision:v1:old", "record-residuals:v1:old"],
    ],
)
def test_similar_operation_names_do_not_select_a_checkpoint(copy_db, operations):
    repo = PostgresKnowledgeRevisionRepository(copy_db)
    original = repo.publish_revision(genesis_command(operation_ids=operations))
    convert_fixture(copy_db, original.revision)
    assert _export(copy_db, original.revision.revision_id) == original._payload_json.encode()
