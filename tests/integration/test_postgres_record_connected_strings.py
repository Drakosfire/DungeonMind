"""A connected creation uses current labels admitted with the exact receipt."""

from dataclasses import replace
from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_link_strings import read_admitted_connected_strings
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_connected import connected
from tests.integration.test_postgres_record_connected_read import receipt
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _projection
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "connected", "isolated", "receipt"]
pytestmark = pytest.mark.integration


@pytest.fixture
def strings(receipt):
    key, read = receipt

    def authorize(conn, selection, predicate, projection):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return key == selection and predicate == "lab:title" and projection.space_id == SPACE

    return partial(
        read_admitted_connected_strings,
        *read.args,
        **(read.keywords | {"authorize": authorize}),
        predicate="lab:title",
    )


def test_current_labels_follow_original_creation(receipt, admitted, strings, monkeypatch):
    db, _, make = admitted
    key, read = receipt
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    expected = read()
    original = expected.creation.child_revision_id
    queries = []
    revision_reads = []
    execute = Connection.execute

    def capture(conn, query, *args, **kwargs):
        if "subject_entity_id" in str(query) and "start_at" in str(query):
            queries.append(args[0])
        if "e.target_revision_id=r.revision_id" in str(query):
            revision_reads.append(args[0][1])
        return execute(conn, query, *args, **kwargs)

    with monkeypatch.context() as fresh:
        fresh.setattr(Connection, "execute", capture)
        result = strings()
    assert result.result == expected
    assert result.created_values == result.existing_values == ("Guide", "Scout")
    assert revision_reads.count(original) == 1
    queries.clear()
    revision_reads.clear()

    later = make("later", original, key.intent.existing_id)
    (item,) = later.contribution.items
    title = item.model_copy(update={"predicate": "lab:title", "value": LiteralValue(value="Later")})
    saved = _publish(
        db, replace(later, contribution=later.contribution.model_copy(update={"items": [title]}))
    )
    with pytest.raises(KnowledgeStaleParentRevisionError):
        strings(request=_projection(revision_id=original))

    monkeypatch.setattr(Connection, "execute", capture)
    current = strings()
    assert current.result.creation.current_revision_id == saved.published_revision_id
    assert current.result.creation.child_revision_id == original
    assert current.existing_values == ("Guide", "Later", "Scout")
    assert current.created_values == ("Guide", "Scout")
    assert revision_reads.count(original) == 1
    assert revision_reads.count(saved.published_revision_id) == 1
    (query,) = queries
    assert query["ids"] == sorted([key.entity_id, key.intent.existing_id])


def test_scope_and_partial_disclosure(receipt, strings):
    key, _ = receipt
    with pytest.raises(PermissionError):
        strings(predicate="lab:other")
    with pytest.raises(ValueError):
        strings(predicate=" ")
    with pytest.raises(PersistenceIntegrityError):
        strings(
            selection=replace(key, relationship_id=next(iter(key.assertion_ids))),
            authorize=lambda *_: True,
        )
    for hidden in key.assertion_ids | {key.relationship_id}:
        assert (
            strings(domain_policy=ExcludeByAssertionIdPolicy("lab.always", frozenset({hidden})))
            is None
        )


def test_inherited_strings_follow_source_withdrawal(admitted, strings):
    db, source, _ = admitted
    before = strings()
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=source.source_artifact_id,
        source_revision_id=source.source_revision_id,
    )
    after = strings()
    assert after.existing_values == ()
    assert after.created_values == before.created_values
    assert after.result.creation.source_epoch > before.result.creation.source_epoch
