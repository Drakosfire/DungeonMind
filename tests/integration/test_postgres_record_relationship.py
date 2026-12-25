"""Scoped verification for a link that depends on a newly created entity."""

from dataclasses import replace
from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.records import ParsedEntityRefValue
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_object import (
    RecordRelationshipSelection,
    read_admitted_record_relationship,
)
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_object import _projection, _reader
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def relationship(admitted):
    db, receipt, make = admitted
    person, visible = _reader(
        db, make("person", receipt.publication_receipt.published_revision_id), _projection()
    )
    current = visible()
    assert current is not None
    link = make("connection", current.current_revision_id, current.entity_id)
    pin = link.prepare(db)
    link.dispatch(db, pin)
    saved = link.read(db, pin)
    selection = RecordRelationshipSelection(
        pin, saved.results[0].durable_id, person.entity_id, "lab:reports_to", "ent:alice"
    )
    read = partial(
        read_admitted_record_relationship,
        db,
        selection=selection,
        request=_projection(),
        source=link.source,
        source_intent=link.source_intent,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        authorize=lambda c, s, p: s.publication.space_id == p.space_id == SPACE,
    )
    return selection, read, visible


def test_directed_edge_and_later_head_without_snapshot(relationship, admitted, monkeypatch):
    db, receipt, make = admitted
    selection, read, person = relationship
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    with pytest.raises(PersistenceIntegrityError, match="object selection"):
        person(selection=selection)
    with pytest.raises(PersistenceIntegrityError, match="relationship selection"):
        read(selection=person.keywords["selection"])
    queries = []
    execute = Connection.execute

    def capture(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            queries.append((str(sql), args))
        return execute(conn, sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", capture)
        result = read()
    assert len(queries) == 3
    _, parameters = next(q for q in queries if "kind='entities'" in q[0])
    assert set(parameters[0][1]) == {selection.source_id, selection.target_id}
    assert result is not None
    assert (
        result.current_revision_id
        == result.child_revision_id
        == selection.publication.expected_published_revision_id
    )
    edge = result.assertion
    assert edge.assertion_id == selection.assertion_id
    assert edge.subject_entity_id == selection.source_id
    assert isinstance(edge.value, ParsedEntityRefValue)
    assert edge.value.entity_id == selection.target_id
    assert edge.predicate == selection.predicate
    assert edge.metadata.evidence_ref_ids == (receipt.bindings[0].evidence_ref_id,)
    later = make("another", result.current_revision_id)
    pin = later.prepare(db)
    later.dispatch(db, pin)
    assert read() == replace(result, current_revision_id=pin.expected_published_revision_id)


def test_mixed_identity_reversal_policy_and_withdrawal(relationship, admitted):
    db, receipt, _ = admitted
    selected, read, _ = relationship
    for change in [
        dict(source_id=selected.target_id, target_id=selected.source_id),
        dict(predicate="lab:other"),
        dict(target_id="ent:other"),
        dict(assertion_id="asrt:other"),
    ]:
        with pytest.raises(PersistenceIntegrityError):
            read(selection=replace(selected, **change))
    with pytest.raises(PermissionError):
        read(authorize=lambda *_: False)
    assert (
        read(
            domain_policy=ExcludeByAssertionIdPolicy(
                "lab.always", frozenset({selected.assertion_id})
            )
        )
        is None
    )
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(PermissionError):
        read()


@pytest.mark.parametrize("side", ["source_id", "target_id"])
def test_closed_endpoint_cannot_support_a_current_link(relationship, admitted, side):
    db, _, make = admitted
    selected, read, _ = relationship
    later = make("another", selected.publication.expected_published_revision_id)
    later.dispatch(db, later.prepare(db))
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        table = "ALTER TABLE dungeonmind.knowledge_record_versions"
        conn.execute(table + " DISABLE TRIGGER check_record_import")
        updated = conn.execute(
            """UPDATE dungeonmind.knowledge_record_versions SET end_at=(
                SELECT max(event_id) FROM dungeonmind.knowledge_head_events WHERE space_id=%s
            ) WHERE space_id=%s AND kind='entities' AND record_id=%s""",
            (SPACE, SPACE, getattr(selected, side)),
        )
        assert updated.rowcount == 1
        conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        conn.execute(table + " ENABLE TRIGGER check_record_import")
    with pytest.raises(PersistenceIntegrityError, match="endpoint membership"):
        read()
