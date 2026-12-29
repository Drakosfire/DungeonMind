"""A link must still be allowed when the new publication is locked."""

from dataclasses import replace

import pytest
from psycopg.errors import LockNotAvailable

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.application.vnext.record_add import RecordLinkAdmissionDenied
from dungeonmind.contracts.vnext.prospective import DurableEntityRef, ProspectiveEntityRefValue
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_neighborhood import RecordLinkAdmission
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _projection
from tests.integration.test_postgres_record_visible_endpoints import _read
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def pending(admitted):
    db, receipt, make = admitted
    first = make("first", receipt.publication_receipt.published_revision_id)
    saved = _publish(db, first)
    source = RecordSourceCommand(
        _request(
            space_id=SPACE,
            admission_id="second-source",
            parent_revision_id=saved.published_revision_id,
            body="Other person and link",
        ),
        first.domain_contract,
        first.semantic_profile,
        lambda *_: True,
    )
    intent = source.prepare(db)
    source.dispatch(db, intent)
    other = source.read(db, intent)
    ref = other.bindings[0].evidence_ref_id
    second = replace(
        make("second", intent.expected_published_revision_id, ref=ref),
        source=source,
        source_intent=intent,
    )
    target = _publish(db, second)

    def entity(result):
        return next(row.durable_id for row in result.results if row.client_op_id == "entity-op")

    ids = frozenset((entity(saved), entity(target)))
    parent = target.published_revision_id
    assert len(ids) == 2 and _read(db, parent)(entity_ids=ids).entity_ids == ids
    link = make("link", parent, entity(saved), ref=ref)
    item = link.contribution.items[0].model_copy(
        update={
            "value": ProspectiveEntityRefValue(entity=DurableEntityRef(entity_id=entity(target))),
        }
    )
    gate = RecordLinkAdmission(
        request=_projection(revision_id=parent),
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda _, rows: [row[0] for row in rows],
        authorize=lambda _, requested, scope: requested == ids and scope.revision_id == parent,
        allow_links=lambda links: not links,
    )
    return replace(
        link,
        contribution=link.contribution.model_copy(update={"items": [item]}),
        source=source,
        source_intent=intent,
        link_admission=gate,
    )


def test_withdrawing_just_one_endpoint_prevents_new_link(admitted, pending):
    db, receipt, _ = admitted
    pin = pending.prepare(db)
    repo = PostgresNativeSourceEvidenceRepository(db)
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    assert pending.prepare(db) == pin  # The link's evidence and parent are still valid.
    with pytest.raises(RecordLinkAdmissionDenied, match="link no longer admitted"):
        pending.dispatch(db, pin)
    assert pending.read(db, pin) is None
    assert repo.get_head(SPACE).head_revision_id == pending.publication.expected_parent_revision_id


def test_locked_selection_and_authorized_replay(admitted, pending, monkeypatch):
    db, _, _ = admitted
    calls = []
    gate = pending.link_admission

    def check(conn, ids, scope):
        for table in ("knowledge_native_source_authority", "knowledge_spaces"):
            with pytest.raises(LockNotAvailable), db.connect() as other:
                other.execute(f"SELECT 1 FROM dungeonmind.{table} FOR UPDATE NOWAIT")
        calls.append(ids)
        return gate.authorize(conn, ids, scope)

    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    command = replace(pending, link_admission=replace(gate, authorize=check))
    pin = command.prepare(db)
    command.dispatch(db, pin)
    saved = command.read(db, pin)
    assert saved is not None and len(calls) == 1
    # A second dispatch encounters its own link. Do not reapply new-link policy.
    command.dispatch(db, pin)
    assert command.read(db, pin) == saved and len(calls) == 1
    denied = replace(command, authorize=lambda *_: False)
    with pytest.raises(PermissionError):
        denied.dispatch(db, pin)
    with pytest.raises(PermissionError):
        denied.read(db, pin)


def test_projection_binding_authority_and_duplicate_policy_fail_closed(admitted, pending):
    db, _, _ = admitted
    gate = pending.link_admission
    pin = pending.prepare(db)
    for request in (
        _projection(),
        _projection(revision_id="stale"),
        gate.request.model_copy(update={"space_id": "other"}),
    ):
        with pytest.raises(ValueError, match="reviewed parent"):
            replace(pending, link_admission=replace(gate, request=request)).dispatch(db, pin)
    for change in (
        dict(authorize=lambda *_: False),
        dict(allow_links=lambda _: False),
        dict(allow_links=lambda _: 1),
    ):
        with pytest.raises(PermissionError):
            replace(pending, link_admission=replace(gate, **change)).dispatch(db, pin)
    assert pending.read(db, pin) is None


def test_duplicate_policy_gets_the_admitted_direction_before_insert(admitted, pending):
    db, _, _ = admitted
    saved = _publish(db, pending)
    parent = saved.published_revision_id
    seen = []

    def allow(links):
        seen.extend(links)
        return not links

    replay = replace(
        pending,
        publication_id="other",
        publication=replace(
            pending.publication, operation_ids=("other",), expected_parent_revision_id=parent
        ),
        link_admission=replace(
            pending.link_admission,
            request=_projection(revision_id=parent),
            authorize=lambda *_: True,
            allow_links=allow,
        ),
    )
    pin = replay.prepare(db)
    with pytest.raises(RecordLinkAdmissionDenied, match="link no longer admitted"):
        replay.dispatch(db, pin)
    assert replay.read(db, pin) is None
    (previous,) = seen
    (item,) = pending.contribution.items
    assert previous.assertion_id == saved.results[0].durable_id
    assert previous.source_id == item.subject.entity_id
    assert previous.target_id == item.value.entity.entity_id
    assert previous.predicate == item.predicate


def test_only_admitted_link_expands_both_endpoints(admitted, pending):
    from dungeonmind.application.vnext.admission import ExcludeByAssertionIdPolicy
    from dungeonmind.infrastructure.postgres.record_facts import (
        RecordFactQuery,
        read_visible_record_facts,
    )

    db, _, _ = admitted
    saved = _publish(db, pending)
    predicate = pending.contribution.items[0].predicate

    def read(policy):
        return read_visible_record_facts(
            db,
            query=RecordFactQuery(
                frozenset({predicate}),
                "lab:class",
                frozenset(),
                frozenset({"lab:title"}),
                frozenset(),
                "lab:scope",
            ),
            request=_projection(revision_id=saved.published_revision_id),
            domain_contract=pending.domain_contract,
            semantic_profile=pending.semantic_profile,
            domain_policy=policy,
            source_projection=pending.link_admission.source_projection,
            authorize=lambda *_: True,
        )

    claims = read(AlwaysAdmitPolicy("lab.always")).assertions
    (link,) = (a for a in claims if a.predicate == predicate)
    assert {a.subject_entity_id for a in claims if a.predicate == "lab:title"} == {
        link.subject_entity_id,
        link.value.entity_id,
    }
    hidden = read(ExcludeByAssertionIdPolicy("lab.always", frozenset({link.assertion_id})))
    assert not hidden.assertions
