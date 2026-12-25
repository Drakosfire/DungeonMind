"""Never disclose half a connected creation or trust a different directed receipt."""

from dataclasses import replace
from functools import partial

import pytest

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.record_add import RecordLinkAdmissionDenied
from dungeonmind.contracts.vnext.common import LabelsAnyVisibility
from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.contracts.vnext.prospective import (
    DurableEntityRef,
    ProspectiveEntityRefValue,
    ProspectiveKnowledgeContributionV2,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_add import RecordAddCommand
from dungeonmind.infrastructure.postgres.record_connected import ConnectedCreation
from dungeonmind.infrastructure.postgres.record_neighborhood import RecordConnectedAdmission
from dungeonmind.infrastructure.postgres.record_object import (
    RecordConnectedSelection,
    RecordObjectSelection,
    read_admitted_connected_creation,
    read_admitted_record_object,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_connected import connected
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _audience_creation, _projection
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors, _meta
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_prospective_publication import (
    _accepted,
    _assertion,
    _contribution,
    _entity,
    _publication,
)

__all__ = ["admitted", "connected", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def receipt(admitted, connected):
    db, _, _ = admitted
    pin = connected.prepare(db)
    gate = connected.link_admission
    connected.dispatch(db, pin)
    result = connected.read(db, pin)
    keys = {row.client_op_id: row.durable_id for row in result.results}
    selection = RecordConnectedSelection(
        pin,
        keys["entity-op"],
        frozenset({keys["Scout"], keys["Guide"]}),
        keys["assertion-op"],
        gate.intent,
    )
    return selection, partial(
        read_admitted_connected_creation,
        db,
        selection=selection,
        request=_projection(),
        source=connected.source,
        source_intent=connected.source_intent,
        domain_policy=gate.domain_policy,
        source_projection=gate.source_projection,
        authorize=lambda c, s, p: s.publication.space_id == p.space_id == SPACE,
    )


def test_exact_result_and_later_head_without_snapshot(receipt, admitted, monkeypatch):
    db, _, make = admitted
    selection, read = receipt
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_kw: pytest.fail("snapshot path"))
    result = read()
    obj = result.creation
    assert (
        obj.child_revision_id
        == obj.current_revision_id
        == selection.publication.expected_published_revision_id
    )
    assert obj.entity_id == selection.entity_id
    assert {a.assertion_id for a in obj.assertions} == selection.assertion_ids
    edge = result.relationship
    assert edge.assertion_id == selection.relationship_id
    assert edge.predicate == selection.intent.predicate
    pair = (obj.entity_id, selection.intent.existing_id)
    if selection.intent.new_object_end == "target":
        pair = pair[::-1]
    assert (edge.subject_entity_id, edge.value.entity_id) == pair
    other = _publish(db, make("later", obj.current_revision_id))
    assert read() == replace(
        result, creation=replace(obj, current_revision_id=other.published_revision_id)
    )


def test_mismatch_cannot_relabel_or_extract_subset(receipt, admitted):
    db, _, _ = admitted
    selection, read = receipt
    key, other = sorted(selection.assertion_ids)
    for wrong in (
        replace(selection, relationship_id=key),
        replace(
            selection,
            relationship_id=key,
            assertion_ids=frozenset({other, selection.relationship_id}),
        ),
        replace(selection, assertion_ids=frozenset({key})),
        replace(selection, entity_id=selection.intent.existing_id),
        replace(selection, intent=replace(selection.intent, existing_id="ent:alice")),
        replace(selection, intent=replace(selection.intent, predicate="lab:other")),
    ):
        with pytest.raises(PersistenceIntegrityError):
            read(selection=wrong)
    with pytest.raises(ValueError, match="assertion-local"):
        read(domain_policy=object())
    with pytest.raises(PermissionError):
        read(authorize=lambda *_: False)
    standalone = RecordObjectSelection(
        selection.publication,
        selection.entity_id,
        selection.assertion_ids | {selection.relationship_id},
    )
    with pytest.raises(PersistenceIntegrityError, match="standalone"):
        read_admitted_record_object(
            db,
            **{
                k: v
                for k, v in read.keywords.items()
                if k not in {"selection", "source_projection"}
            },
            selection=standalone,
        )


def test_no_partial_disclosure_after_exclusion_or_withdrawal(receipt, connected, admitted):
    db, _, _ = admitted
    selection, read = receipt
    for key in (*selection.assertion_ids, selection.relationship_id):
        assert (
            read(domain_policy=ExcludeByAssertionIdPolicy("lab.always", frozenset({key}))) is None
        )

    def hide(space, entries):
        return [a.model_copy(update={"status": "retracted"}) for a, _, _ in entries]

    assert read(source_projection=hide) is None
    source = connected.source.read(db, connected.source_intent)
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=source.source_artifact_id,
        source_revision_id=source.source_revision_id,
    )
    with pytest.raises(PermissionError):
        read()


def test_audience_hidden_edge_also_hides_the_new_object(isolated):
    db = isolated
    saved = _publish(db, _audience_creation(db, restrict_source=False))
    existing = next(row.durable_id for row in saved.results if row.client_op_id == "entity-op")
    parent = saved.published_revision_id
    domain, profile = _lab_descriptors()
    source = RecordSourceCommand(
        _request(
            space_id=SPACE,
            parent_revision_id=parent,
            admission_id="connected-v2",
            body="Second scout",
        ),
        domain,
        profile,
        lambda *_: True,
    )
    evidence = source.prepare(db)
    source.dispatch(db, evidence)
    ref = source.read(db, evidence).bindings[0].evidence_ref_id
    name = _assertion(
        item_id="name",
        client_op_id="name",
        predicate="lab:title",
        value=LiteralValue(value="Scout"),
    )
    items = [
        _entity(),
        name.model_copy(update={"metadata": _meta(ref)}),
        _assertion(
            value=ProspectiveEntityRefValue(entity=DurableEntityRef(entity_id=existing))
        ).model_copy(update={"metadata": _meta(ref)}),
    ]
    envelope = _contribution(items).model_dump(mode="json")
    envelope["schema_version"] = "dm_prospective_knowledge_contribution_v2"
    for row in envelope["items"][1:]:
        row["metadata"].pop("standing")
        row["metadata"]["lifecycle"] = "active"
    envelope["items"][2]["metadata"]["visibility"] = LabelsAnyVisibility(
        labels=["lab:hidden"]
    ).model_dump()
    rid = evidence.expected_published_revision_id
    gate = RecordConnectedAdmission(
        ConnectedCreation(existing, "lab:reports_to", "source"),
        _projection(True, revision_id=rid, audience_labels=["lab:hidden"]),
        AlwaysAdmitPolicy("lab.always"),
        lambda _, rows: [a for a, _, _ in rows],
        lambda *_: True,
    )
    command = RecordAddCommand(
        contribution=ProspectiveKnowledgeContributionV2.model_validate(envelope),
        dispositions=tuple(_accepted(*(i.item_id for i in items))),
        publication=replace(_publication(rid), operation_ids=("connected",)),
        publication_id="connected",
        domain_contract=domain,
        semantic_profile=profile,
        source=source,
        source_intent=evidence,
        authorize=lambda *_: True,
        link_admission=gate,
    )
    pin = command.prepare(db)
    denied = replace(
        command, link_admission=replace(gate, request=_projection(True, revision_id=rid))
    )
    with pytest.raises(RecordLinkAdmissionDenied):
        denied.dispatch(db, pin)
    assert command.read(db, pin) is None
    command.dispatch(db, pin)
    keys = {r.client_op_id: r.durable_id for r in command.read(db, pin).results}
    read = partial(
        read_admitted_connected_creation,
        db,
        selection=RecordConnectedSelection(
            pin, keys["entity-op"], frozenset({keys["name"]}), keys["assertion-op"], gate.intent
        ),
        source=source,
        source_intent=evidence,
        domain_policy=gate.domain_policy,
        source_projection=gate.source_projection,
        authorize=lambda *_: True,
    )
    assert read(request=_projection(True)) is None
    visible = read(request=_projection(True, audience_labels=["lab:hidden"]))
    assert visible.creation.entity_id == keys["entity-op"]
    assert visible.relationship.assertion_id == keys["assertion-op"]
