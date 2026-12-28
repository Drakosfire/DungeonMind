"""One new object and its directed relationship form a single verified publication."""

from dataclasses import replace

import pytest

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.application.vnext.record_add import RecordLinkAdmissionDenied
from dungeonmind.contracts.vnext.prospective import (
    DurableEntityRef,
    ProspectiveEntityRef,
    ProspectiveEntityRefValue,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_connected import ConnectedCreation
from dungeonmind.infrastructure.postgres.record_neighborhood import (
    RecordConnectedAdmission,
    RecordLinkAdmission,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _projection
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _meta
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_prospective_publication import _accepted, _assertion

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture(params=["source", "target"])
def connected(admitted, request):
    db, receipt, make = admitted
    first = make("first", receipt.publication_receipt.published_revision_id)
    saved = _publish(db, first)
    existing = next(row.durable_id for row in saved.results if row.client_op_id == "entity-op")
    source = RecordSourceCommand(
        _request(
            space_id=SPACE,
            admission_id="other-source",
            parent_revision_id=saved.published_revision_id,
            body="Connected object",
        ),
        first.domain_contract,
        first.semantic_profile,
        lambda *_: True,
    )
    intent = source.prepare(db)
    source.dispatch(db, intent)
    ref = source.read(db, intent).bindings[0].evidence_ref_id
    parent = intent.expected_published_revision_id
    command = make("connected", parent, ref=ref)
    new = ProspectiveEntityRef(client_op_id="entity-op")
    old = DurableEntityRef(entity_id=existing)
    subject, target = (new, old) if request.param == "source" else (old, new)
    edge = _assertion(subject=subject, value=ProspectiveEntityRefValue(entity=target))
    items = [*command.contribution.items, edge.model_copy(update={"metadata": _meta(ref)})]
    gate = RecordConnectedAdmission(
        intent=ConnectedCreation(existing, edge.predicate, request.param),
        request=_projection(revision_id=parent),
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda _, rows: [row[0] for row in rows],
        visibility_witness_predicate="lab:title",
        authorize=lambda _, requested, scope: (
            requested == {existing} and scope.revision_id == parent
        ),
    )
    return replace(
        command,
        contribution=command.contribution.model_copy(update={"items": items}),
        dispositions=tuple(_accepted(*(i.item_id for i in items))),
        source=source,
        source_intent=intent,
        link_admission=gate,
    )


def test_combined_publication_and_replay_without_snapshot(admitted, connected, monkeypatch):
    db, _, _ = admitted
    for name in ("_read_revision", "_insert_revision", "_insert_artifact", "_reconstruct"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_kw: pytest.fail("snapshot path"))
    gate = connected.link_admission
    seen = []

    def allow(conn, ids, request):
        seen.append(ids)
        return gate.authorize(conn, ids, request)

    command = replace(connected, link_admission=replace(gate, authorize=allow))
    pin = command.prepare(db)
    assert command.read(db, pin) is None
    command.dispatch(db, pin)
    saved = command.read(db, pin)
    assert {r.client_op_id for r in saved.results} == {
        "entity-op",
        "Scout",
        "Guide",
        "assertion-op",
    }
    command.dispatch(db, pin)
    assert command.read(db, pin) == saved
    assert seen == [frozenset({gate.intent.existing_id})]
    with pytest.raises(PermissionError):
        replace(command, authorize=lambda *_: False).dispatch(db, pin)


def test_withdrawn_existing_endpoint_stops_entire_creation(admitted, connected):
    db, receipt, _ = admitted
    pin = connected.prepare(db)
    repo = PostgresNativeSourceEvidenceRepository(db)
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    assert connected.prepare(db) == pin
    with pytest.raises(RecordLinkAdmissionDenied):
        connected.dispatch(db, pin)
    assert (
        repo.get_head(SPACE).head_revision_id == connected.publication.expected_parent_revision_id
    )
    assert connected.read(db, pin) is None


def test_locked_check_binds_direction_scope_and_single_creation(admitted, connected):
    db, _, _ = admitted
    pin = connected.prepare(db)
    gate = connected.link_admission
    intent = gate.intent
    for changed in (
        replace(intent, existing_id="ent:alice"),
        replace(intent, predicate="lab:other"),
        replace(intent, new_object_end="source" if intent.new_object_end == "target" else "target"),
    ):
        with pytest.raises(PersistenceIntegrityError, match="differs from intent"):
            replace(connected, link_admission=replace(gate, intent=changed)).dispatch(db, pin)
    with pytest.raises(PermissionError):
        replace(connected, link_admission=replace(gate, authorize=lambda *_: False)).dispatch(
            db, pin
        )
    with pytest.raises(ValueError, match="reviewed parent"):
        replace(connected, link_admission=replace(gate, request=_projection())).dispatch(db, pin)
    standalone = RecordLinkAdmission(
        gate.request, gate.domain_policy, gate.source_projection, gate.authorize, lambda _: True
    )
    with pytest.raises(ValueError, match="one link"):
        replace(connected, link_admission=standalone).dispatch(db, pin)
    assert connected.read(db, pin) is None


def test_reject_missing_extra_or_unrelated_claims(admitted, connected):
    db, _, _ = admitted
    entity, first, second, link = connected.contribution.items
    outside = first.model_copy(
        update={"subject": DurableEntityRef(entity_id=connected.link_admission.intent.existing_id)}
    )
    another = link.model_copy(update={"item_id": "other", "client_op_id": "other"})
    for items, message in (
        ([entity, first, second], "expected object facts"),
        ([entity, link], "expected object facts"),
        ([entity, outside, second, link], "unexpected connected creation subject"),
        ([entity, first, second, link, another], "differs from intent"),
    ):
        command = replace(
            connected,
            contribution=connected.contribution.model_copy(update={"items": items}),
            dispositions=tuple(_accepted(*(i.item_id for i in items))),
        )
        pin = command.prepare(db)
        with pytest.raises(PersistenceIntegrityError, match=message):
            command.dispatch(db, pin)
        assert command.read(db, pin) is None
