"""Historical prospective receipts remain readable after a record publication."""

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from dungeonmind.application.vnext.prospective import get_prospective_publication
from dungeonmind.application.vnext.publication import _command_from_stored
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_conversion import restore_snapshot_history
from dungeonmind.infrastructure.postgres.record_converted_result import (
    read_converted_publication_if_active,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_search_publication import converted
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["admitted", "converted", "isolated"]
pytestmark = pytest.mark.integration


def _read(db, result, **options):
    entity = next(row.durable_id for row in result.results if row.result_kind == "entity")
    args = dict(
        space_id=SPACE,
        revision_id=result.published_revision_id,
        publication_id=result.publication_id,
        entity_id=entity,
        authorize=lambda *_: True,
    )
    return read_converted_publication_if_active(db, **{**args, **options})


def test_receipt_and_ordered_results_survive_conversion_and_later_edit(converted, monkeypatch):
    db, result = converted
    rid = result.published_revision_id
    restore_snapshot_history(db, space_id=SPACE, expected_head_revision_id=rid)
    repo = PostgresNativeSourceEvidenceRepository(db)
    expected = get_prospective_publication(SPACE, result.publication_id, repository=repo)
    assert expected is not None
    assert _read(db, result) is None
    convert_fixture(db, repo.get_revision(SPACE, rid).revision)
    request = _request(space_id=SPACE, parent_revision_id=rid, admission_id="later")
    command = RecordSourceCommand(request, *_lab_descriptors(), lambda *_: True)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    assert get_prospective_publication(SPACE, result.publication_id, repository=repo) == expected
    child = repo.get_revision(SPACE, rid)
    original = _command_from_stored(child)
    args = (original, result.publication_id, result.prospective_request_sha256, result.results)
    execute = Connection.execute

    def observe(conn, query, *args, **kwargs):
        text = (query if isinstance(query, str) else query.as_string(conn)).lower()
        if "knowledge_record_versions" in text:
            assert "record_id=any" in text
        assert "graph_payload" not in text.replace("graph_payload_sha256", "").replace(
            "graph_payload is not null", ""
        )
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", observe)
    assert repo.get_prospective_publication(SPACE, result.publication_id) == expected
    assert repo.publish_prospective_publication(*args) == expected
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        repo.publish_prospective_publication(*args[:2], "0" * 64, result.results)
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        changed = original.model_copy(update={"operation_ids": ["other"]})
        repo.publish_prospective_publication(changed, *args[1:])
    assert repo.get_head(SPACE).head_revision_id == intent.expected_published_revision_id
    assert _read(db, result, revision_id=intent.expected_published_revision_id) == expected
    assert _read(db, result) == expected
    with pytest.raises(PersistenceIntegrityError, match="after selected"):
        _read(db, result, revision_id=expected.publication_receipt.expected_parent_revision_id)


def test_only_authorized_exact_publication_and_entity(converted):
    db, result = converted

    def deny(conn, space, pin, publication, entity):
        assert (space, pin, publication, entity) == (SPACE, "unknown", result.publication_id, "x")
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return 1

    with pytest.raises(PermissionError):
        _read(db, result, revision_id="unknown", entity_id="x", authorize=deny)
    with pytest.raises(PersistenceIntegrityError, match="does not bind"):
        _read(db, result, entity_id="other")
    with pytest.raises(PersistenceIntegrityError, match="missing converted"):
        _read(db, result, publication_id="unknown")


@pytest.mark.parametrize("field", ["record_fingerprint", "conversion_sha256"])
def test_proof_drift_cannot_return_a_receipt(converted, field):
    db, result = converted
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE dungeonmind.knowledge_prospective_publication_results SET {field}=%s "
            "WHERE space_id=%s AND publication_id=%s",
            ("0" * 64, SPACE, result.publication_id),
        )
    with pytest.raises(PersistenceIntegrityError):
        _read(db, result)
    with pytest.raises(PersistenceIntegrityError):
        PostgresNativeSourceEvidenceRepository(db).get_prospective_publication(
            SPACE, result.publication_id
        )


def test_no_synthetic_snapshot_receipt_for_record_publication(admitted):
    db, source, make = admitted
    result = _publish(db, make("person", source.publication_receipt.published_revision_id))
    with pytest.raises(PersistenceIntegrityError):
        _read(db, result)
