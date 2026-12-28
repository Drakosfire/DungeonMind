"""End-to-end record evidence, accepted creations, and a dependent relationship."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.contracts.vnext.prospective import DurableEntityRef
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres import record_add as adapter
from dungeonmind.infrastructure.postgres import record_append
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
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

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def admitted(isolated, request):
    db = isolated
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(db)
    variant = getattr(request, "param", None)
    graph = genesis_command().graph_payload
    if variant == "native_only":
        graph = {key: [] for key in graph}
    if variant == "unsorted":
        graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    parent = repo.publish_revision(genesis_command(payload=graph))
    convert_fixture(db, parent.revision)
    domain, profile = _lab_descriptors()
    request = _request(space_id=SPACE, parent_revision_id=parent.revision.revision_id)
    source = RecordSourceCommand(request, domain, profile, lambda *_: True)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    receipt = source.read(db, intent)
    assert receipt is not None
    evidence = receipt.bindings[0].evidence_ref_id

    def make(key, rid, subject=None, ref=evidence):
        if subject is None:
            items = [_entity()] + [
                _assertion(
                    item_id=x, client_op_id=x, predicate="lab:title", value=LiteralValue(value=x)
                ).model_copy(update={"metadata": _meta(ref)})
                for x in ("Scout", "Guide")
            ]
        else:
            items = [
                _assertion(subject=DurableEntityRef(entity_id=subject)).model_copy(
                    update={"metadata": _meta(ref)}
                )
            ]
        return adapter.RecordAddCommand(
            contribution=_contribution(items),
            dispositions=tuple(_accepted(*(i.item_id for i in items))),
            publication=replace(_publication(rid), operation_ids=(key,)),
            publication_id=key,
            domain_contract=domain,
            semantic_profile=profile,
            source=source,
            source_intent=intent,
            authorize=lambda *_: True,
        )

    return db, receipt, make


def test_verified_person_followup_and_exact_recovery(admitted, monkeypatch):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    # A snapshot load, parse or full read artifact on either edit is a regression.
    from dungeonmind.infrastructure.postgres import vnext_knowledge

    for name in ("_read_revision", "_insert_revision", "_insert_artifact", "_reconstruct"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *a, **k: pytest.fail("snapshot path"))
    pin = command.prepare(db)
    assert command.read(db, pin) is None
    assert command.dispatch(db, pin) is None
    saved = command.read(db, pin)
    ids = {r.client_op_id: r.durable_id for r in saved.results}
    assert set(ids) == {"entity-op", "Scout", "Guide"}
    follow = make("link", saved.published_revision_id, ids["entity-op"])
    link_pin = follow.prepare(db)
    follow.dispatch(db, link_pin)
    relationship = follow.read(db, link_pin)
    assert len(relationship.results) == 1
    command.dispatch(db, pin)
    assert command.prepare(db) == pin and command.read(db, pin) == saved
    with db.transaction() as conn:
        rows = conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
            WHERE space_id=%s AND kind='assertions' AND record_id<> 'asrt:alice-title'
            AND end_at IS NULL""",
            (SPACE,),
        ).fetchall()
        assert len(rows) == 3
        for row in rows:
            body = row["body"]
            assert body["subject_entity_id"] == ids["entity-op"]
            assert body["metadata"]["evidence_ref_ids"] == [receipt.bindings[0].evidence_ref_id]
            if row["record_id"] == relationship.results[0].durable_id:
                assert body["value"]["entity_id"] == "ent:alice"
            else:
                assert row["record_id"] == ids[body["value"]["value"]]
        assert (
            conn.execute("SELECT count(*) AS n FROM dungeonmind.knowledge_head_events").fetchone()[
                "n"
            ]
            == 4
        )


def test_fresh_dispatch_reuses_the_locked_append_parent(admitted, monkeypatch):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    intent = command.prepare(db)

    def reload(*_args):
        pytest.fail("locked planner reloaded the parent already checked by append")

    with monkeypatch.context() as scoped:
        scoped.setattr(adapter.RecordAddCommand, "_dependency_parent", reload)
        command.dispatch(db, intent)

    saved = command.read(db, intent)
    assert saved is not None
    command.dispatch(db, intent)
    assert command.read(db, intent) == saved


def test_prepared_readback_checks_the_receipt_without_rebuilding_the_change(admitted, monkeypatch):
    db, receipt, make = admitted
    allow = True

    def authorize(_conn, _contribution):
        return allow

    parent = receipt.publication_receipt.published_revision_id
    command = replace(make("person", parent), authorize=authorize)
    headers = []
    read_header = record_append._publication_header

    def observe_header(conn, space, revision, *, retired):
        if (space, revision) == (SPACE, parent):
            headers.append(conn)
        return read_header(conn, space, revision, retired=retired)

    monkeypatch.setattr(record_append, "_publication_header", observe_header)
    intent, readback = command.prepare_with_readback(db)
    assert len(headers) == 1
    command.dispatch(db, intent)
    saved = command.read(db, intent)
    assert saved is not None

    # The prepared proof remains tied to its exact child after a descendant.
    target = next(r.durable_id for r in saved.results if r.result_kind == "entity")
    follow = make("link", saved.published_revision_id, target)
    follow.dispatch(db, follow.prepare(db))

    def unexpected_plan(*args, **kwargs):
        pytest.fail("readback rebuilt the change")

    monkeypatch.setattr(adapter, "plan_record_add", unexpected_plan)
    headers.clear()
    result = readback()
    assert result is not None and result == saved
    assert len(headers) == 1
    result.results.clear()
    assert readback() == saved
    allow = False
    with pytest.raises(PermissionError, match="creation denied"):
        readback()
    allow = True

    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(PermissionError, match="unavailable"):
        readback()


def test_withdrawal_or_denial_between_prepare_and_dispatch_prevents_write(admitted):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    pin = command.prepare(db)
    with pytest.raises(PermissionError):
        replace(command, authorize=lambda *_: False).dispatch(db, pin)
    with pytest.raises(PermissionError):
        replace(command, source=replace(command.source, authorize=lambda *_: False)).dispatch(
            db, pin
        )
    repo = PostgresNativeSourceEvidenceRepository(db)
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(PermissionError, match="unavailable"):
        command.dispatch(db, pin)
    head = repo.get_head(SPACE)
    assert head is not None
    assert head.head_revision_id == receipt.publication_receipt.published_revision_id


def test_source_must_prove_the_actual_evidence_and_result_binding(admitted):
    db, receipt, make = admitted
    parent = receipt.publication_receipt.published_revision_id
    with pytest.raises(PersistenceIntegrityError, match="verified source"):
        make("other", parent, ref="ev:lab").prepare(db)
    command = make("person", parent)
    pin, readback = command.prepare_with_readback(db)
    assert readback() is None
    command.dispatch(db, pin)
    with pytest.raises(PermissionError):
        replace(command, authorize=lambda *_: False).read(db, pin)
    result = command.read(db, pin)
    # Swap two well-formed assertion bindings and refresh the stored fingerprint.
    first, second = result.results[:2]
    assert first.result_kind == second.result_kind == "assertion"
    first.durable_id, second.durable_id = second.durable_id, first.durable_id
    data = result.model_dump(mode="json")
    with db.transaction() as conn:
        conn.execute(
            """UPDATE dungeonmind.knowledge_prospective_publication_results
            SET result_bindings=%s,record_fingerprint=%s""",
            (Jsonb(data["results"]), canonical_sha256(data)),
        )
    with pytest.raises(PersistenceIntegrityError, match="prospective result"):
        command.read(db, pin)
    with pytest.raises(PersistenceIntegrityError, match="prospective result"):
        readback()


def test_result_insert_failure_rolls_back_and_retries_once(admitted, monkeypatch):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    pin = command.prepare(db)
    original = adapter._insert_prospective_result

    def fail(*args):
        original(*args)
        raise RuntimeError("after result")

    with monkeypatch.context() as m:
        m.setattr(adapter, "_insert_prospective_result", fail)
        with pytest.raises(RuntimeError, match="after result"):
            command.dispatch(db, pin)
    assert command.read(db, pin) is None

    def send(_):
        command.dispatch(db, pin)
        return command.read(db, pin)

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(send, range(2))
    assert a and a == b


def test_stale_parent_and_changed_prepared_request_fail(admitted):
    db, receipt, make = admitted
    parent = receipt.publication_receipt.published_revision_id
    first, second = make("one", parent), make("two", parent)
    pin, other = first.prepare(db), second.prepare(db)
    with pytest.raises(PersistenceIntegrityError, match="prepared intent"):
        second.dispatch(db, pin)
    first.dispatch(db, pin)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        second.dispatch(db, other)
    assert second.read(db, other) is None
