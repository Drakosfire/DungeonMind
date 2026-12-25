"""Require one admitted predicate on every reviewed target, including under lock."""

import json
from dataclasses import replace

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.record_add import RecordLinkAdmissionDenied
from dungeonmind.contracts.vnext.prospective import DurableEntityRef, ProspectiveEntityRefValue
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_neighborhood import (
    RecordTargetAdmission,
    read_visible_record_endpoints,
)
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _projection
from tests.integration.test_postgres_record_preparation import _read
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _meta
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_prospective_publication import _accepted, _assertion

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def targets(admitted):
    db, receipt, make = admitted
    first = _publish(db, make("first", receipt.publication_receipt.published_revision_id))
    second = _publish(db, make("second", first.published_revision_id))
    keys = [
        next(b.durable_id for b in saved.results if b.result_kind == "entity")
        for saved in (first, second)
    ]
    # A visible relationship on its own must not satisfy the title requirement.
    linked = _publish(db, make("visible", second.published_revision_id, keys[1]))
    seed = make("dependent", linked.published_revision_id)
    source = replace(
        seed.source,
        request=_request(
            space_id=SPACE,
            admission_id="separate",
            parent_revision_id=linked.published_revision_id,
            body="Independent support",
        ),
    )
    intent = source.prepare(db)
    source.dispatch(db, intent)
    ref = source.read(db, intent).bindings[0].evidence_ref_id
    parent = intent.expected_published_revision_id
    command = make("dependent", parent, ref=ref)
    items = list(command.contribution.items)
    for i, key in enumerate(keys):
        edge = _assertion(
            item_id=f"link-{i}",
            client_op_id=f"link-{i}",
            value=ProspectiveEntityRefValue(entity=DurableEntityRef(entity_id=key)),
        )
        items.append(edge.model_copy(update={"metadata": _meta(ref)}))
    expected = frozenset(("lab:reports_to", key) for key in keys)
    projection = _projection(revision_id=parent)
    gate = RecordTargetAdmission(
        expected,
        "lab:title",
        projection,
        AlwaysAdmitPolicy("lab.always"),
        lambda _, rows: [row[0] for row in rows],
        lambda _, pairs, predicate, scope: (
            pairs == expected and predicate == "lab:title" and scope == projection
        ),
    )
    command = replace(
        command,
        contribution=command.contribution.model_copy(update={"items": items}),
        dispositions=tuple(_accepted(*(item.item_id for item in items))),
        source=source,
        source_intent=intent,
        link_admission=gate,
    )
    hidden = frozenset(b.durable_id for b in second.results if b.result_kind == "assertion")
    return command, frozenset(keys), ref, hidden


def _inspect(db, command, ids, evidence):
    def check(conn, lookup):
        command.link_admission.check_selection(
            conn, lookup, command.domain_contract, command.semantic_profile
        )
        return True

    return _read(db, command, entity_ids=ids, evidence_ref_ids={evidence}, authorize=check)


def test_exact_reviewed_targets_at_preparation_and_publication(admitted, targets, monkeypatch):
    db, _, _ = admitted
    command, ids, ref, _ = targets
    seen = []
    execute = Connection.execute

    def observe(conn, query, *args, **options):
        sql = str(query)
        if "body->>'subject_entity_id'" in sql:
            assert "ANY(" in sql and "end_at IS NULL" in sql and "body->>'predicate'" in sql
            assert args[0] == (SPACE, sorted(ids), "lab:title")
            seen.append(
                execute(conn, "SHOW transaction_read_only").fetchone()["transaction_read_only"]
            )
        return execute(conn, query, *args, **options)

    monkeypatch.setattr(Connection, "execute", observe)
    assert _inspect(db, command, ids, ref).dependencies.entity_ids == ids
    pin = command.prepare(db)
    command.dispatch(db, pin)
    saved = command.read(db, pin)
    assert saved is not None and len(saved.results) == 5
    command.dispatch(db, pin)
    assert seen == ["on", "off"]


def test_visible_link_without_required_title_cannot_be_used(admitted, targets):
    db, _, _ = admitted
    command, ids, ref, hidden = targets
    pin = command.prepare(db)
    gate = replace(
        command.link_admission, domain_policy=ExcludeByAssertionIdPolicy("lab.always", hidden)
    )
    assert (
        read_visible_record_endpoints(
            db,
            entity_ids=ids,
            request=gate.request,
            domain_contract=command.domain_contract,
            semantic_profile=command.semantic_profile,
            domain_policy=gate.domain_policy,
            source_projection=gate.source_projection,
            authorize=lambda *_: True,
        ).entity_ids
        == ids
    )
    refused = replace(command, link_admission=gate)
    with pytest.raises(RecordLinkAdmissionDenied):
        _inspect(db, refused, ids, ref)
    with pytest.raises(RecordLinkAdmissionDenied):
        refused.dispatch(db, pin)
    assert command.read(db, pin) is None


def test_withdrawal_after_review_stops_whole_batch(admitted, targets):
    db, receipt, _ = admitted
    command, ids, ref, _ = targets
    _inspect(db, command, ids, ref)
    pin = command.prepare(db)
    repo = PostgresNativeSourceEvidenceRepository(db)
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(RecordLinkAdmissionDenied):
        command.dispatch(db, pin)
    assert repo.get_head(SPACE).head_revision_id == command.publication.expected_parent_revision_id
    assert command.read(db, pin) is None


def test_target_membership_direction_and_policy_are_exact(admitted, targets):
    db, _, _ = admitted
    command, ids, ref, _ = targets
    gate = command.link_admission
    pin = command.prepare(db)
    with pytest.raises(ValueError, match="target selection"):
        _inspect(db, command, ids | {"extra"}, ref)
    with pytest.raises(ValueError, match="reviewed parent"):
        replace(command, link_admission=replace(gate, request=_projection())).dispatch(db, pin)
    with pytest.raises(PermissionError):
        replace(command, link_admission=replace(gate, authorize=lambda *_: 1)).dispatch(db, pin)
    with pytest.raises(PermissionError):
        replace(
            command, link_admission=replace(gate, required_predicate="lab:reports_to")
        ).dispatch(db, pin)
    for changed in (
        frozenset({next(iter(gate.targets))}),
        frozenset(("lab:other", key) for key in ids),
        gate.targets | {("lab:reports_to", "ent:alice")},
    ):
        with pytest.raises(PersistenceIntegrityError, match="outbound links"):
            replace(command, link_admission=replace(gate, targets=changed)).dispatch(db, pin)
    with db.transaction() as conn:
        plan = command._plan(conn)
        claims = [row for row in plan.rows if row[0] == "assertions"]
        edge = next(row for row in claims if "lab:reports_to" in row[2])
        duplicate = replace(plan, rows=(*plan.rows, edge))
        with pytest.raises(PersistenceIntegrityError, match="outbound links"):
            gate.check_locked(conn, duplicate, command.domain_contract, command.semantic_profile)
    assert command.read(db, pin) is None


def test_one_target_may_have_two_reviewed_roles_but_direction_is_fixed(admitted, targets):
    db, _, _ = admitted
    command, _, _, _ = targets
    with db.transaction() as conn:
        plan = command._plan(conn)
        rows = list(plan.rows)
        a, b = [i for i, row in enumerate(rows) if "lab:reports_to" in row[2]]
        target = json.loads(rows[a][2])["value"]["entity_id"]
        role = json.loads(rows[b][2])
        role["predicate"] = "lab:also_about"
        role["value"]["entity_id"] = target
        pairs = frozenset({("lab:reports_to", target), ("lab:also_about", target)})
        gate = replace(
            command.link_admission,
            targets=pairs,
            authorize=lambda _, edges, predicate, scope: edges == pairs,
        )

        def check_shape():
            rows[b] = (rows[b][0], rows[b][1], json.dumps(role))
            gate.check_locked(
                conn,
                replace(plan, rows=tuple(rows)),
                command.domain_contract,
                command.semantic_profile,
            )

        # Exercise just the locked shape check. The command planner owns vocabulary.
        check_shape()
        role["value"]["entity_id"], role["subject_entity_id"] = role["subject_entity_id"], target
        with pytest.raises(PersistenceIntegrityError, match="new subject"):
            check_shape()
