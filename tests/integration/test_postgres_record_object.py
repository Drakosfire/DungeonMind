"""A verified operation identifies only the claims admitted in today's projection."""

from dataclasses import replace
from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from dungeonmind.application.vnext.errors import (
    KnowledgeReadContextIntegrityError,
    KnowledgeStaleParentRevisionError,
)
from dungeonmind.application.vnext.records import ParsedLiteralValue
from dungeonmind.contracts.vnext.common import LabelsAnyVisibility
from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.contracts.vnext.prospective import ProspectiveKnowledgeContributionV2
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_add import RecordAddCommand
from dungeonmind.infrastructure.postgres.record_neighborhood import (
    read_visible_record_endpoints,
    read_visible_record_literal,
)
from dungeonmind.infrastructure.postgres.record_object import (
    RecordObjectSelection,
    read_admitted_record_object,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors, _meta
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_prospective_publication import (
    _accepted,
    _assertion,
    _contribution,
    _entity,
    _publication,
)

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _projection(audience=False, **fields):
    data = dict(space_id=SPACE, scope_selector={"wildcard_axes": ["lab:scope"]}, **fields)
    if audience:
        return ProjectionRequestV2.model_validate(data)
    return ProjectionRequest.model_validate(dict(data, standing_selector=["established"]))


def _reader(db, command, request):
    pin = command.prepare(db)
    command.dispatch(db, pin)
    saved = command.read(db, pin)
    ids = {r.client_op_id: r.durable_id for r in saved.results}
    selection = RecordObjectSelection(pin, ids.pop("entity-op"), frozenset(ids.values()))

    def permit(conn, selected, projection):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return selected.publication.space_id == projection.space_id == SPACE

    return selection, partial(
        read_admitted_record_object,
        db,
        selection=selection,
        request=request,
        source=command.source,
        source_intent=command.source_intent,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        authorize=permit,
    )


def test_exact_scope_and_followup_without_snapshot(admitted, monkeypatch):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    request = _projection()
    selection, read = _reader(db, command, request)
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    # Each proof already fetched its exact changed rows. Rejoining them
    # through head events caused two full record scans on a populated World.
    versions = []
    execute = Connection.execute

    def observe(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            versions.append(str(sql))
        return execute(conn, sql, *args, **kwargs)

    with monkeypatch.context() as guarded:
        guarded.setattr(Connection, "execute", observe)
        person = read()
    assert len(versions) == 2
    assert all("start_at=" in sql and "end_at=" in sql for sql in versions)
    assert person is not None
    assert (
        person.current_revision_id
        == person.child_revision_id
        == selection.publication.expected_published_revision_id
    )
    assert person.source_epoch == receipt.source_authority_epoch
    assert person.entity_id == selection.entity_id
    assert {a.assertion_id for a in person.assertions} == selection.assertion_ids
    assert {
        a.value.value for a in person.assertions if isinstance(a.value, ParsedLiteralValue)
    } == {"Scout", "Guide"}
    assert all(
        a.subject_entity_id == person.entity_id
        and a.metadata.evidence_ref_ids == (receipt.bindings[0].evidence_ref_id,)
        for a in person.assertions
    )
    excluded = ExcludeByAssertionIdPolicy(
        "lab.always", frozenset({person.assertions[0].assertion_id})
    )
    assert read(domain_policy=excluded) is None
    assert read(request=request.model_copy(update={"standing_selector": []})) is None
    assert (
        read(
            request=ProjectionRequest.model_validate(
                dict(
                    space_id=SPACE,
                    scope_selector={"bindings": [{"axis": "lab:scope", "value": "other"}]},
                    standing_selector=["established"],
                )
            )
        )
        is None
    )
    link = make("link", person.child_revision_id, person.entity_id)
    link_pin = link.prepare(db)
    link.dispatch(db, link_pin)
    current = read()
    assert current is not None
    assert current.current_revision_id == link_pin.expected_published_revision_id
    assert replace(current, current_revision_id=person.current_revision_id) == person

    class OnlyRevision:
        policy_id = "lab.always"

        def __init__(self, revision):
            self.revision = revision

        def narrow(self, *, request, **kwargs):
            return request.revision_id == self.revision

    assert read(domain_policy=OnlyRevision(person.child_revision_id)) is None
    assert read(domain_policy=OnlyRevision(current.current_revision_id)) is None
    with pytest.raises(KnowledgeStaleParentRevisionError):
        read(request=_projection(revision_id=person.current_revision_id))


def test_denial_mismatched_pins_and_withdrawal(admitted):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    selection, read = _reader(db, command, _projection())
    assert (
        read(
            selection=replace(
                selection, publication=replace(selection.publication, publication_id="absent")
            )
        )
        is None
    )
    with pytest.raises(PermissionError):
        read(authorize=lambda *_: False)
    with pytest.raises(PermissionError):
        read(source=replace(command.source, authorize=lambda *_: False))
    with pytest.raises(KnowledgeReadContextIntegrityError):
        read(domain_policy=AlwaysAdmitPolicy("wrong"))
    with pytest.raises(PersistenceIntegrityError):
        read(request=_projection(True))
    with pytest.raises(PersistenceIntegrityError):
        read(request=_projection().model_copy(update={"space_id": "other"}))
    with pytest.raises(PersistenceIntegrityError):
        read(selection=replace(selection, entity_id="ent:alice"))
    with pytest.raises(PersistenceIntegrityError):
        read(
            selection=replace(
                selection, assertion_ids=frozenset([next(iter(selection.assertion_ids))])
            )
        )
    with pytest.raises(PersistenceIntegrityError):
        read(
            selection=replace(
                selection, publication=replace(selection.publication, header_sha256="f" * 64)
            )
        )
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(PermissionError):
        read()


def test_tampered_open_claim_is_not_a_verified_read(admitted):
    db, receipt, make = admitted
    selection, read = _reader(
        db, make("person", receipt.publication_receipt.published_revision_id), _projection()
    )
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        table = "ALTER TABLE dungeonmind.knowledge_record_versions"
        conn.execute(table + " DISABLE TRIGGER check_record_import")
        conn.execute(
            """UPDATE dungeonmind.knowledge_record_versions
            SET body=jsonb_set(body,'{value,value}','"Different"')
            WHERE space_id=%s AND kind='assertions' AND record_id=%s""",
            (SPACE, next(iter(selection.assertion_ids))),
        )
        conn.execute(table + " ENABLE TRIGGER check_record_import")
    with pytest.raises(PersistenceIntegrityError, match="record revision change mismatch"):
        read()


def _audience_parent(db):
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(db)
    seed = genesis_command()
    payload = seed.graph_payload
    for assertion in payload["assertions"]:
        assertion["schema_version"] = "dm_assertion_v2"
        assertion["metadata"].pop("standing")
        assertion["metadata"]["lifecycle"] = "active"
    root = repo.publish_revision(
        seed.model_copy(
            update={
                "graph_schema": NATIVE_AUDIENCE_GRAPH_SCHEMA,
                "graph_payload": payload,
            }
        )
    )
    convert_fixture(db, root.revision)
    return root.revision.revision_id


def _audience_creation(db, restrict_source):
    parent = _audience_parent(db)
    domain, profile = _lab_descriptors()
    private = LabelsAnyVisibility(labels=["lab:hidden"])
    request = _request(
        space_id=SPACE,
        parent_revision_id=parent,
        visibility=private if restrict_source else None,
    )
    source = RecordSourceCommand(request, domain, profile, lambda *_: True)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    receipt = source.read(db, intent)
    assert receipt is not None
    item = _assertion(
        item_id="title",
        client_op_id="title",
        predicate="lab:title",
        value=LiteralValue(value="Scout"),
    )
    item = item.model_copy(update={"metadata": _meta(receipt.bindings[0].evidence_ref_id)})
    envelope = _contribution([_entity(), item]).model_dump(mode="json")
    envelope["schema_version"] = "dm_prospective_knowledge_contribution_v2"
    metadata = envelope["items"][1]["metadata"]
    metadata.pop("standing")
    metadata["lifecycle"] = "active"
    if not restrict_source:
        metadata["visibility"] = private.model_dump()
    return RecordAddCommand(
        contribution=ProspectiveKnowledgeContributionV2.model_validate(envelope),
        dispositions=tuple(_accepted("create-1", "title")),
        publication=replace(
            _publication(intent.expected_published_revision_id), operation_ids=("person",)
        ),
        publication_id="person",
        domain_contract=domain,
        semantic_profile=profile,
        source=source,
        source_intent=intent,
        authorize=lambda *_: True,
    )


@pytest.mark.parametrize("restrict_source", [True, False])
def test_audience_projection_applies_both_source_and_claim_visibility(isolated, restrict_source):
    db = isolated
    command = _audience_creation(db, restrict_source)
    domain, profile = command.domain_contract, command.semantic_profile
    _, read = _reader(db, command, _projection(True))
    assert read() is None
    authorized = read(request=_projection(True, audience_labels=["lab:hidden"]))
    assert authorized is not None
    assert isinstance(authorized.assertions[0].value, ParsedLiteralValue)
    assert authorized.assertions[0].value.value == "Scout"
    ids = frozenset([authorized.entity_id])
    endpoints = partial(
        read_visible_record_endpoints,
        db,
        entity_ids=ids,
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda _, rows: [row[0] for row in rows],
        authorize=lambda *_: True,
    )
    rid = authorized.current_revision_id
    assert not endpoints(request=_projection(True, revision_id=rid)).entity_ids
    allowed = _projection(True, revision_id=rid, audience_labels=["lab:hidden"])
    assert endpoints(request=allowed).entity_ids == ids
    literal = partial(
        read_visible_record_literal,
        db,
        predicate="lab:title",
        value="SCOUT",
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda _, rows: [row[0] for row in rows],
        authorize=lambda *_: True,
    )
    assert not literal(request=_projection(True, revision_id=rid)).matched
    assert literal(request=allowed).matched
    with pytest.raises(PersistenceIntegrityError):
        read(request=_projection())


@pytest.mark.parametrize("kind", ["entities", "assertions", "evidence"])
def test_historical_receipt_cannot_reopen_an_ended_interval(admitted, kind):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    selection, read = _reader(db, command, _projection())
    pin = selection.publication
    saved = command.read(db, pin)
    link = make("link", pin.expected_published_revision_id, selection.entity_id)
    link.dispatch(db, link.prepare(db))
    key = {
        "entities": selection.entity_id,
        "assertions": next(iter(selection.assertion_ids)),
        "evidence": receipt.bindings[0].evidence_ref_id,
    }[kind]
    # Simulate a later close only in the dedicated disposable database.
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        table = "ALTER TABLE dungeonmind.knowledge_record_versions"
        conn.execute(table + " DISABLE TRIGGER check_record_import")
        updated = conn.execute(
            """UPDATE dungeonmind.knowledge_record_versions SET end_at=(
                SELECT max(event_id) FROM dungeonmind.knowledge_head_events WHERE space_id=%s
            ) WHERE space_id=%s AND kind=%s AND record_id=%s""",
            (SPACE, SPACE, kind, key),
        )
        assert updated.rowcount == 1
        conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        conn.execute(table + " ENABLE TRIGGER check_record_import")
    assert command.read(db, pin) == saved
    with pytest.raises(PersistenceIntegrityError, match="no longer current"):
        read()
