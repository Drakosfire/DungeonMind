"""Check that the first-view sample is bounded and admitted at the current pin."""

from dataclasses import replace
from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository, record_facts
from dungeonmind.infrastructure.postgres.record_facts import (
    RecentRecordRelationshipQuery,
    read_visible_recent_record_relationships,
)
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_link_undo import edge
from tests.integration.test_postgres_record_object import _projection
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "edge", "isolated"]
pytestmark = pytest.mark.integration


def _reader(db, revision, limit):
    domain, profile = _lab_descriptors()
    query = RecentRecordRelationshipQuery(limit, frozenset({"lab:title"}))
    scope = _projection(revision_id=revision)
    return partial(
        read_visible_recent_record_relationships,
        db,
        query=query,
        request=scope,
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda _, rows: [row[0] for row in rows],
        authorize=lambda _, selected, projection: selected == query and projection == scope,
    )


def test_recent_links_admit_only_the_selected_endpoints(admitted, edge, monkeypatch):
    db, _, make = admitted
    _, _, original, _ = edge
    original_id = original.keywords["selection"].assertion_id
    newer_person = _publish(db, make("other-person", original().child_revision_id))
    person = next(row.durable_id for row in newer_person.results if row.client_op_id == "entity-op")
    newest = _publish(db, make("other-link", newer_person.published_revision_id, person))
    newest_id = newest.results[0].durable_id
    read = _reader(db, newest.published_revision_id, 1)

    def forbid_export(*_args, **_kwargs):
        pytest.fail("a recent sample must use the record selection")

    typed_rows = []
    original_execute = Connection.execute

    def observe(conn, statement, params=None, **kwargs):
        if isinstance(statement, str) and "WITH recent AS MATERIALIZED" in statement:
            typed_rows.append("recent")
            assert "LIMIT 256" in statement and params == (SPACE, 1)
        elif isinstance(statement, str) and "LIMIT %s" in statement:
            typed_rows.append("details")
            assert set(params[1]) == {person, "ent:alice"} and params[3] == 257
        return original_execute(conn, statement, params, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(PostgresKnowledgeRevisionRepository, "_read_record_graph", forbid_export)
        guard.setattr(Connection, "execute", observe)
        result = read()
    assert result is not None
    assert [claim.assertion_id for claim in result.relationships] == [newest_id]
    # Alice is visible through the link, but has no admitted title in this fixture.
    assert {claim.subject_entity_id for claim in result.details} == {person}
    assert typed_rows == ["recent", "details"]

    both = _reader(db, newest.published_revision_id, 8)()
    assert both is not None
    assert [claim.assertion_id for claim in both.relationships] == [newest_id, original_id]
    with pytest.raises(PermissionError):
        read(query=replace(read.keywords["query"], candidate_limit=2))


def test_recent_sample_omits_withdrawn_links_and_their_exclusive_endpoints(admitted, edge):
    db, _, _ = admitted
    _, source, original, _ = edge
    revision = original().child_revision_id
    read = _reader(db, revision, 8)
    before = read()
    assert before is not None and len(before.relationships) == 1 and before.details

    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE, source_artifact_id=source.source_artifact_id,
        source_revision_id=source.source_revision_id,
    )
    after = read()
    assert after is not None and after.head.revision_id == revision
    assert after.head.source_epoch > before.head.source_epoch
    assert after.relationships == after.details == ()


def test_recent_sample_refuses_incomplete_endpoint_details(admitted, edge, monkeypatch):
    db, _, _ = admitted
    _, _, original, _ = edge
    read = _reader(db, original().child_revision_id, 8)
    result = read()
    assert result is not None and len(result.details) > 1

    monkeypatch.setattr(record_facts, "_MAX_RECENT_RELATIONSHIP_DETAILS", 1)
    assert read() is None
