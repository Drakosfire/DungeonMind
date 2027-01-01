"""Prove current display parity and authority on real record storage."""

from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext import EntityReadService, open_native_graph_overview_context
from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_display_backfill,
)
from dungeonmind.infrastructure.postgres.record_display import (
    RecordDisplayText,
    read_visible_record_display,
)
from dungeonmind.infrastructure.postgres.record_neighborhood import DirectedRecordLink
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_link_undo import edge
from tests.integration.test_postgres_record_object import _audience_creation, _projection
from tests.integration.test_postgres_record_only_storage import _migrate
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "edge", "isolated"]
pytestmark = pytest.mark.integration


def _reader(db, revision_id):
    domain, profile = _lab_descriptors()
    request = _projection(revision_id=revision_id)

    def authorize(conn, selected):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return selected == request

    return partial(
        read_visible_record_display,
        db,
        name_predicate="lab:title",
        classification_predicate="lab:type",
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda _, rows: [row[0] for row in rows],
        authorize=authorize,
    )


def test_current_display_matches_ordinary_read_without_export(admitted, edge, monkeypatch):
    db, _, _ = admitted
    _, _, original, _ = edge
    relationship = original()
    key = original.keywords["selection"]
    revision = relationship.child_revision_id
    read = _reader(db, revision)
    request = read.keywords["request"]
    domain, profile = _lab_descriptors()
    context = open_native_graph_overview_context(
        repository=PostgresNativeSourceEvidenceRepository(db),
        space_id=SPACE,
        revision_id=revision,
        domain_contract=domain,
    )
    expected = EntityReadService().list_entity_rows(
        KnowledgeReadContext(
            parsed=context.parsed,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
            domain_policy=AlwaysAdmitPolicy("lab.always"),
            source_reader=context.source_view,
        )
    )

    def no_export(*_args, **_kwargs):
        pytest.fail("the present display reopened the full graph archive")

    execute = Connection.execute
    record_queries = []

    def observe(conn, query, params=None, **kwargs):
        if "FROM dungeonmind.knowledge_record_versions" in str(query):
            record_queries.append(str(query))
        return execute(conn, query, params, **kwargs)

    monkeypatch.setattr(PostgresKnowledgeRevisionRepository, "_read_record_graph", no_export)
    monkeypatch.setattr(Connection, "execute", observe)
    actual = read()
    assert len(record_queries) == 3
    assert all("end_at IS NULL" in query for query in record_queries)
    assert actual.head.revision_id == revision
    assert actual.head.source_epoch == context.source_view.epoch
    proof = actual.provenance
    assert proof.artifact_ids and proof.revision_ids
    assert (
        proof.fingerprint
        == context.source_view.get_provenance_snapshot(
            artifact_ids=proof.artifact_ids,
            revision_ids=proof.revision_ids,
        ).fingerprint
    )
    assert actual.entity_ids == tuple(entity.entity_id for entity in expected.entities)
    assert actual.admitted_assertion_count == len(expected.admitted_assertion_ids)
    assert actual.names == tuple(
        RecordDisplayText(row.assertion_id, row.subject_entity_id, row.value.value)
        for row in expected.assertions
        if row.predicate == "lab:title"
    )
    assert {claim.value for claim in actual.names} == {"Guide", "Scout"}
    assert actual.classifications == ()
    assert actual.relationships == (
        DirectedRecordLink(key.assertion_id, key.source_id, "lab:reports_to", "ent:alice"),
    )


def test_withdrawal_removes_the_link_and_its_exclusive_endpoint(admitted, edge):
    db, _, _ = admitted
    _, source, original, _ = edge
    read = _reader(db, original().child_revision_id)
    before = read()
    assert "ent:alice" in before.entity_ids and before.relationships
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=source.source_artifact_id,
        source_revision_id=source.source_revision_id,
    )
    after = read()
    assert after.head.revision_id == before.head.revision_id
    assert after.head.source_epoch > before.head.source_epoch
    assert after.provenance.fingerprint != before.provenance.fingerprint
    assert after.names == before.names
    assert after.relationships == ()
    assert after.admitted_assertion_count == before.admitted_assertion_count - 1
    assert "ent:alice" not in after.entity_ids


def test_denies_scope_and_rejects_a_stale_current_revision(admitted, edge, monkeypatch):
    db, _, make = admitted
    _, _, original, _ = edge
    revision = original().child_revision_id
    read = _reader(db, revision)
    _publish(db, make("later", revision))

    execute = Connection.execute

    def observe(conn, query, params=None, **kwargs):
        assert "FROM dungeonmind.knowledge_record_versions" not in str(query)
        return execute(conn, query, params, **kwargs)

    monkeypatch.setattr(Connection, "execute", observe)
    with pytest.raises(PermissionError):
        read(authorize=lambda *_: False)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        read()


@pytest.mark.parametrize("restrict_source", [True, False])
def test_current_display_witnesses_follow_the_requested_audience(isolated, restrict_source):
    command = _audience_creation(isolated, restrict_source)
    saved = _publish(isolated, command)
    revision = saved.published_revision_id

    def display(*labels):
        request = _projection(True, revision_id=revision, audience_labels=labels)
        return _reader(isolated, revision)(
            request=request,
            authorize=lambda _, selected: selected == request,
        )

    hidden = display()
    assert hidden.entity_ids == hidden.names == hidden.relationships == ()
    assert hidden.admitted_assertion_count == 0
    visible = display("lab:hidden")
    assert visible.entity_ids == (visible.names[0].entity_id,)
    assert visible.names[0].value == "Scout"
    assert visible.admitted_assertion_count == 1

    result = _migrate(isolated, "upgrade", "0057_record_display_projection")
    assert result.returncode == 0, result.stderr
    try:
        batch = record_display_backfill.backfill_display_batch(isolated, space=SPACE, limit=20)
        assert batch.inserted > 0
        assert display() == hidden
        assert display("lab:hidden") == visible
    finally:
        result = _migrate(isolated, "downgrade", "0053_direct_record_retirement")
        assert result.returncode == 0, result.stderr
