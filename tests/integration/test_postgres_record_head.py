"""Metadata before the first source write and reconciliation after losing its response."""

from dataclasses import asdict, replace
from datetime import timedelta
from typing import Any

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.errors import (
    KnowledgePublicationIdempotencyConflictError,
    KnowledgeReadContextIntegrityError,
    KnowledgeStaleParentRevisionError,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_conversion import restore_snapshot_history
from dungeonmind.infrastructure.postgres.record_head import (
    RecordGraphCounts,
    read_current_record_graph_counts_if_active,
    read_record_head,
    read_record_head_if_active,
    read_retained_record_metadata_if_active,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def root(isolated):
    with isolated.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(isolated)
    return repo.publish_revision(genesis_command()).revision


def _head(db, expected=None):
    return read_record_head(
        db, space_id=SPACE, expected_revision_id=expected, authorize=lambda *_: True
    )


def test_only_registered_heads_and_no_graph_reads(isolated, root, monkeypatch):
    db = isolated
    with pytest.raises(PersistenceIntegrityError, match="invalid current record parent"):
        _head(db)
    convert_fixture(db, root)
    execute: Any = Connection.execute
    queries = []

    def observe(conn, query, *args, **kwargs):
        queries.append(query if isinstance(query, str) else query.as_string(conn))
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", observe)
    head = _head(db, root.revision_id)
    assert head.revision_id == root.revision_id and head.graph_schema == root.graph_schema
    assert head.space_id == SPACE
    for attr in ("domain_contract_ref", "semantic_profile_ref"):
        assert asdict(getattr(head, attr)) == getattr(root, attr).model_dump(
            exclude={"schema_version"}
        )
    assert head == _head(db)
    for query in queries:
        sql = query.lower().replace("graph_payload_sha256", "")
        assert "graph_payload" not in sql and "knowledge_record_versions" not in sql
        assert "artifact" not in sql and "select *" not in sql
    with db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_head_events SET occurred_at=occurred_at + "
            "interval '1 second' WHERE space_id=%s",
            (SPACE,),
        )
    with pytest.raises(PersistenceIntegrityError, match="invalid current record parent"):
        _head(db)


def test_authorize_before_even_reporting_a_stale_parent(isolated, root):
    checks = []

    def deny(conn, space, rid) -> Any:
        checks.append((space, rid))
        assert (
            conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
            == "repeatable read"
        )
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return 1

    with pytest.raises(PermissionError, match="record head access denied"):
        read_record_head(isolated, space_id=SPACE, expected_revision_id="wrong", authorize=deny)
    assert checks == [(SPACE, "wrong")]


def test_first_write_recovery_requires_original_parent_and_reservation_time(isolated, root):
    db = isolated
    convert_fixture(db, root)
    before = _head(db)
    domain, profile = _lab_descriptors()
    request = _request(space_id=SPACE, parent_revision_id=before.revision_id)
    source = RecordSourceCommand(request, domain, profile, lambda *_: True)
    pin = source.prepare(db)
    assert source.read(db, pin) is None
    source.dispatch(db, pin)
    # Lose the dispatch response. A new operation on the old head must fail.
    with pytest.raises(KnowledgeStaleParentRevisionError):
        _head(db, before.revision_id)
    after = _head(db)
    assert _select(db) == after
    assert after == replace(
        before, revision_id=pin.expected_published_revision_id, source_epoch=before.source_epoch + 1
    )
    # Rebuild from durable input. Only an exact read can make the source usable.
    recovered = replace(
        source, request=type(request).model_validate_json(request.model_dump_json())
    )
    rebuilt = recovered.prepare(db)
    assert rebuilt == pin
    receipt = recovered.read(db, rebuilt)
    assert (
        receipt is not None
        and receipt.publication_receipt.published_revision_id == after.revision_id
    )
    later = replace(
        source,
        request=request.model_copy(
            update={"created_at": request.created_at + timedelta(microseconds=1)}
        ),
    )
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        later.read(db, later.prepare(db))
    assert _head(db) == after


def test_current_counts_authorize_and_pin_the_same_snapshot(isolated):
    db = isolated
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(db)
    payload = genesis_command().graph_payload
    payload["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:bob"})
    edge = {
        **payload["assertions"][0],
        "assertion_id": "asrt:reports",
        "predicate": "lab:reports_to",
        "value": {"kind": "entity_ref", "entity_id": "ent:bob"},
    }
    payload["assertions"].append(edge)
    root = repo.publish_revision(genesis_command(payload=payload)).revision
    with pytest.raises(PermissionError, match="record graph counts access denied"):
        read_current_record_graph_counts_if_active(
            db, space_id=SPACE, expected_revision_id="unknown", authorize=lambda *_: False
        )
    assert (
        read_current_record_graph_counts_if_active(
            db, space_id=SPACE, expected_revision_id=root.revision_id, authorize=lambda *_: True
        )
        is None
    )
    convert_fixture(db, root)
    request = _request(space_id=SPACE, parent_revision_id=root.revision_id)
    source = RecordSourceCommand(request, *_lab_descriptors(), lambda *_: True)
    intent = source.prepare(db)

    def allow_then_publish(conn, space, rid):
        assert (space, rid) == (SPACE, root.revision_id)
        conn.execute("SELECT 1")
        source.dispatch(db, intent)
        return True

    before = read_current_record_graph_counts_if_active(
        db, space_id=SPACE, expected_revision_id=root.revision_id, authorize=allow_then_publish
    )
    assert before == RecordGraphCounts(SPACE, root.revision_id, 2, 2, 0, 1, 1)
    after = read_current_record_graph_counts_if_active(
        db, space_id=SPACE, expected_revision_id=None, authorize=lambda *_: True
    )
    assert after == replace(before, revision_id=intent.expected_published_revision_id, evidence=2)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        read_current_record_graph_counts_if_active(
            db, space_id=SPACE, expected_revision_id=root.revision_id, authorize=lambda *_: True
        )


def test_missing_epoch_is_not_zero(isolated, root):
    convert_fixture(isolated, root)
    with isolated.transaction() as conn:
        epoch = conn.execute(
            "DELETE FROM dungeonmind.knowledge_native_source_authority RETURNING epoch"
        ).fetchone()["epoch"]
    try:
        with pytest.raises(PersistenceIntegrityError, match="native source epoch missing"):
            _head(isolated)
    finally:
        with isolated.transaction() as conn:
            conn.execute(
                "INSERT INTO dungeonmind.knowledge_native_source_authority(singleton_id,epoch) "
                "VALUES (1,%s)",
                (epoch,),
            )


@pytest.mark.parametrize("reader", [read_record_head, read_record_head_if_active])
def test_authorization_and_metadata_share_a_snapshot(isolated, root, reader):
    convert_fixture(isolated, root)
    before = _head(isolated)
    request = _request(space_id=SPACE, parent_revision_id=root.revision_id)
    source = RecordSourceCommand(request, *_lab_descriptors(), lambda *_: True)
    pin = source.prepare(isolated)

    def allow(conn, space, rid):
        assert space == SPACE and rid is None
        conn.execute("SELECT 1")
        source.dispatch(isolated, pin)
        return True

    observed = reader(isolated, space_id=SPACE, expected_revision_id=None, authorize=allow)
    assert observed == before
    assert _head(isolated).revision_id == pin.expected_published_revision_id


def _select(db, expected=None, *, authorize=lambda *_: True, space_id=SPACE):
    return read_record_head_if_active(
        db, space_id=space_id, expected_revision_id=expected, authorize=authorize
    )


def _retained(db, rid, *, authorize=lambda *_: True):
    return read_retained_record_metadata_if_active(
        db, space_id=SPACE, revision_id=rid, authorize=authorize
    )


def test_retained_metadata_preserves_pin_after_publication(isolated, root):
    rid = root.revision_id
    convert_fixture(isolated, root)
    original = _head(isolated)
    request = _request(space_id=SPACE, parent_revision_id=rid)
    source = RecordSourceCommand(request, *_lab_descriptors(), lambda *_: True)
    pin = source.prepare(isolated)
    source.dispatch(isolated, pin)
    current = _head(isolated)
    assert current.revision_id != rid
    assert _retained(isolated, rid) == replace(original, source_epoch=current.source_epoch)
    assert _retained(isolated, current.revision_id) == current
    with pytest.raises(KnowledgeReadContextIntegrityError):
        _retained(isolated, "missing")


def test_retained_metadata_authorizes_before_selection(isolated, root):
    def deny(conn, space, rid):
        assert space == SPACE and rid == "missing"
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        assert conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"] == (
            "repeatable read"
        )
        return 1

    with pytest.raises(PermissionError):
        _retained(isolated, "missing", authorize=deny)


def test_selector_rechecks_storage_even_at_same_revision(isolated, root):
    db = isolated
    rid = root.revision_id
    assert _select(db, rid) is None
    assert _retained(db, rid) is None
    convert_fixture(db, root)
    assert _select(db, rid) == _head(db, rid) == _retained(db, rid)
    restore_snapshot_history(db, space_id=SPACE, expected_head_revision_id=rid)
    assert _select(db, rid) is None
    assert _retained(db, rid) is None


def test_selector_authorizes_before_any_result(isolated, root):
    def deny(conn, space, rid):
        assert space == SPACE and rid == "wrong"
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        assert conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"] == (
            "repeatable read"
        )
        return 1

    with pytest.raises(PermissionError, match="record head access denied"):
        _select(isolated, "wrong", authorize=deny)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        _select(isolated, "wrong")
    with pytest.raises(PersistenceIntegrityError, match="missing graph head"):
        _select(isolated, space_id="missing")
    convert_fixture(isolated, root)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        _select(isolated, "wrong")
    with isolated.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_head_events SET occurred_at=occurred_at + "
            "interval '1 second' WHERE space_id=%s",
            (SPACE,),
        )
    with pytest.raises(PersistenceIntegrityError, match="invalid current record parent"):
        _select(isolated)


@pytest.mark.parametrize("converted", [False, True])
@pytest.mark.parametrize("select", [_select, _retained])
def test_selector_does_not_lock_or_transfer_graph(isolated, root, monkeypatch, converted, select):
    if converted:
        convert_fixture(isolated, root)
    execute: Any = Connection.execute
    queries = []

    def observe(conn, query, *args, **kwargs):
        queries.append(query if isinstance(query, str) else query.as_string(conn))
        return execute(conn, query, *args, **kwargs)

    def authorize(conn, space, rid):
        conn.execute("SET LOCAL lock_timeout='300ms'")
        return True

    with isolated.transaction() as writer:
        writer.execute(
            "SELECT FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE", (SPACE,)
        )
        writer.execute(
            "SELECT FROM dungeonmind.knowledge_heads WHERE space_id=%s FOR UPDATE", (SPACE,)
        )
        monkeypatch.setattr(Connection, "execute", observe)
        assert (select(isolated, root.revision_id, authorize=authorize) is not None) == converted
    # Reuse the already selected current head and publication header.
    expected_reads = (4 if select is _select else 5) if converted else 1
    assert sum("select" in q.lower() for q in queries) == expected_reads
    for query in queries:
        sql = (
            query.lower()
            .replace("graph_payload_sha256", "")
            .replace("graph_payload is not null", "")
        )
        assert "graph_payload" not in sql and "knowledge_record_versions" not in sql
        assert "select *" not in sql and "artifact" not in sql
