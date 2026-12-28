"""One authorized dependency selection at the current record-backed parent."""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg import Cursor

from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.application.vnext.record_add import AddLookup
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_append,
)
from dungeonmind.infrastructure.postgres import record_add as adapter
from dungeonmind.infrastructure.postgres.record_append import _header
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_vnext_native_source_evidence_extension import snapshot
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _read(db, command, **changes):
    args: dict[str, Any] = dict(
        space_id=SPACE,
        expected_parent_revision_id=command.publication.expected_parent_revision_id,
        entity_ids=frozenset(),
        evidence_ref_ids=frozenset(),
        source=command.source,
        source_intent=command.source_intent,
        authorize=lambda *_: True,
    )
    return adapter.read_record_preparation(db, **(args | changes))


def test_exact_parent_ordinary_add_and_dependent_endpoint(admitted, monkeypatch):
    db, receipt, make = admitted
    rid = receipt.publication_receipt.published_revision_id
    evidence = receipt.bindings[0].evidence_ref_id
    command = make("person", rid)
    from dungeonmind.infrastructure.postgres import vnext_knowledge

    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    observed = []

    def authorize(conn, lookup):
        assert (
            conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
            == "repeatable read"
        )
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        observed.append(lookup)
        return True

    pg = SimpleNamespace(database=db)
    original = snapshot(pg)
    first = _read(db, command, authorize=authorize, evidence_ref_ids={evidence})
    assert first.parent.revision_id == rid
    assert first.source_intent == command.source_intent
    assert observed == [first.dependencies.lookup]
    assert observed[0].evidence_ids == {evidence} and not observed[0].entity_ids
    assert [e.evidence_ref_id for e in first.dependencies.evidence] == [evidence]
    assert not first.dependencies.entity_ids
    empty = _read(db, command)
    assert not empty.dependencies.evidence and not empty.dependencies.entity_ids
    assert snapshot(pg) == original
    pin = command.prepare(db)
    command.dispatch(db, pin)
    result = command.read(db, pin)
    person = next(item.durable_id for item in result.results if item.result_kind == "entity")
    with pytest.raises(KnowledgeStaleParentRevisionError):
        _read(db, command)
    link = make("link", result.published_revision_id, person)
    selected = _read(db, link, entity_ids={person, "missing"}, evidence_ref_ids={evidence})
    assert selected.dependencies.entity_ids == {person}
    assert selected.dependencies.evidence == first.dependencies.evidence
    assert selected.parent.revision_id == result.published_revision_id


def test_add_membership_reads_only_selected_keys_at_the_requested_revision(admitted, monkeypatch):
    db, receipt, make = admitted
    parent = receipt.publication_receipt.published_revision_id
    command = make("person", parent)
    pin = command.prepare(db)
    command.dispatch(db, pin)
    result = command.read(db, pin)
    assert result is not None
    entity = next(item.durable_id for item in result.results if item.result_kind == "entity")
    assertion = next(item.durable_id for item in result.results if item.result_kind == "assertion")
    lookup = AddLookup(
        SPACE,
        result.published_revision_id,
        frozenset({entity, assertion}),
        frozenset({assertion, entity}),
        frozenset(),
    )
    empty = replace(lookup, entity_ids=frozenset(), assertion_ids=frozenset())
    projections = []
    execute = Cursor.execute

    def observe(cursor, query, *args, **kwargs):
        result_cursor = execute(cursor, query, *args, **kwargs)
        if isinstance(query, str) and "FROM dungeonmind.knowledge_record_versions" in query:
            assert result_cursor.description is not None
            projections.append(tuple(column.name for column in result_cursor.description))
        return result_cursor

    with db.transaction() as conn:
        _, previous_step = _header(conn, SPACE, parent)
        monkeypatch.setattr(Cursor, "execute", observe)
        none = adapter._membership(conn, empty, None)
        assert not none.entity_ids and not none.assertion_ids and not projections
        current = adapter._membership(conn, lookup, None)
        assert current.entity_ids == {entity} and current.assertion_ids == {assertion}
        historical = adapter._membership(
            conn, replace(lookup, revision_id=parent), previous_step
        )
        assert not historical.entity_ids and not historical.assertion_ids

    assert projections == [("kind", "record_id"), ("kind", "record_id")]


def test_preparation_refuses_wider_scope_wrong_source_and_withdrawal(admitted):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    with pytest.raises(PersistenceIntegrityError, match="missing preparation parent"):
        _read(db, command, expected_parent_revision_id=None)
    with pytest.raises(PermissionError, match="preparation denied"):
        _read(db, command, space_id="other", authorize=lambda *_: False)
    with pytest.raises(PersistenceIntegrityError, match="foreign source"):
        _read(db, command, space_id="other")
    with pytest.raises(PermissionError, match="admission denied"):
        _read(db, command, source=replace(command.source, authorize=lambda *_: False))
    with pytest.raises(PersistenceIntegrityError, match="verified source"):
        _read(db, command, evidence_ref_ids={"ev:lab"})
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(PermissionError, match="unavailable"):
        _read(db, command)


def test_native_source_and_dependencies_share_one_verified_read(admitted, monkeypatch):
    db, receipt, make = admitted
    rid = receipt.publication_receipt.published_revision_id
    evidence = receipt.bindings[0].evidence_ref_id
    command = make("person", rid)
    endpoints = frozenset({"ent:alice", "ent:missing"})
    previous = _read(db, command, entity_ids=endpoints, evidence_ref_ids={evidence})
    assert previous.dependencies.entity_ids == {"ent:alice"}
    connections = []
    headers = []
    read_source = adapter._read_source
    read_header = record_append._publication_header

    def observe_header(conn, space, revision, *, retired):
        if (space, revision) == (SPACE, rid):
            headers.append(conn)
        return read_header(conn, space, revision, retired=retired)

    def observe_source(conn, *args, **kwargs):
        connections.append(conn)
        return read_source(conn, *args, **kwargs)

    def authorize(conn, lookup, verified):
        assert lookup == previous.dependencies.lookup
        assert verified == receipt
        assert (
            conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
            == "repeatable read"
        )
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return connections == [conn]

    monkeypatch.setattr(adapter, "_read_source", observe_source)
    monkeypatch.setattr(record_append, "_publication_header", observe_header)
    selected, verified = adapter.read_native_source_preparation(
        db,
        entity_ids=endpoints,
        source=command.source,
        source_intent=command.source_intent,
        authorize=authorize,
    )
    assert selected == previous and verified == receipt
    assert len(connections) == 1
    assert headers == connections


def test_native_source_preparation_refuses_denial_stale_head_and_withdrawal(admitted):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    options = dict(
        entity_ids=frozenset(),
        source=command.source,
        source_intent=command.source_intent,
        authorize=lambda *_: True,
    )
    with pytest.raises(PermissionError, match="preparation denied"):
        adapter.read_native_source_preparation(db, **(options | {"authorize": lambda *_: False}))
    with pytest.raises(PermissionError, match="admission denied"):
        denied = replace(command.source, authorize=lambda *_: False)
        adapter.read_native_source_preparation(db, **(options | {"source": denied}))
    command.dispatch(db, command.prepare(db))
    with pytest.raises(KnowledgeStaleParentRevisionError):
        adapter.read_native_source_preparation(db, **options)
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(adapter.NativeSourceReceiptUnavailable, match="source evidence unavailable"):
        adapter.read_native_source_preparation(db, **options)


def test_rewound_head_cannot_expose_newer_open_intervals(admitted):
    db, receipt, make = admitted
    rid = receipt.publication_receipt.published_revision_id
    command = make("person", rid)
    first = _read(db, command)
    command.dispatch(db, command.prepare(db))
    with db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_heads "
            "SET head_revision_id=%s,updated_at=%s WHERE space_id=%s",
            (rid, first.parent.created_at, SPACE),
        )
    with pytest.raises(PersistenceIntegrityError, match="invalid current record parent"):
        _read(db, command)


def test_complete_reviewed_parent_digest_required_on_dispatch_and_historical_retry(admitted):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    command = make("person", source)
    selection = _read(db, command)
    digest = selection.parent.header_sha256
    assert digest == command.source_intent.header_sha256
    assert command.source_intent.expected_published_revision_id == source
    command = replace(command, expected_parent_header_sha256=digest)
    pin = command.prepare(db)
    # Preserve the short address while changing the rest of the reviewed digest.
    wrong = replace(
        command, expected_parent_header_sha256=digest[:-1] + ("0" if digest[-1] != "0" else "1")
    )
    with pytest.raises(PersistenceIntegrityError, match="reviewed record parent"):
        wrong.prepare(db)
    with pytest.raises(PersistenceIntegrityError, match="reviewed record parent"):
        wrong.dispatch(db, pin)
    assert command.read(db, pin) is None
    command.dispatch(db, pin)
    saved = command.read(db, pin)
    assert saved.published_revision_id == pin.expected_published_revision_id
    person = next(r.durable_id for r in saved.results if r.result_kind == "entity")
    link = make("link", saved.published_revision_id, person)
    link.dispatch(db, link.prepare(db))
    with pytest.raises(PersistenceIntegrityError, match="reviewed record parent"):
        wrong.read(db, pin)
    with pytest.raises(PersistenceIntegrityError, match="reviewed record parent"):
        wrong.dispatch(db, pin)
    command.dispatch(db, pin)
    assert command.read(db, pin) == saved
