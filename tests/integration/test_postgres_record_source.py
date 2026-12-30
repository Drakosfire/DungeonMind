"""Concrete record admission, exact replay, access and withdrawal in PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256

import pytest

from dungeonmind.application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from dungeonmind.application.vnext.world_copy import NativeWorldCopyError, copy_native_world
from dungeonmind.contracts.vnext.native_source import (
    NativeTextEvidenceSpanRequestV1,
    NativeTextSourceOriginV1,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres import record_source as adapter
from dungeonmind.infrastructure.postgres.database import PostgresDatabase
from dungeonmind.infrastructure.postgres.record_source_release import (
    record_source_release_is_current,
)
from dungeonmind.infrastructure.postgres.vnext_sources import _PostgresNativeTextSourceView
from tests.integration.test_postgres_record_append import isolated, seed
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["isolated", "seed"]
pytestmark = pytest.mark.integration


def _operation(parent, pins, key="source:first", body="Map — harbor"):
    request = _request(
        space_id=parent.space_id, parent_revision_id=parent.revision_id, admission_id=key, body=body
    )
    request.origin = NativeTextSourceOriginV1(namespace="lab", object_id="map", revision_id=key)
    request.spans.append(
        NativeTextEvidenceSpanRequestV1(
            client_ref="word",
            evidence_role="context",
            start_byte=0,
            end_byte=3,
            expected_slice_sha256=sha256(body[:3].encode()).hexdigest(),
        )
    )
    return adapter.RecordSourceCommand(
        request=request, authorize=lambda conn, req: req.space_id == parent.space_id, **pins
    )


def _counts(db):
    with db.transaction() as conn:
        return conn.execute("""
            SELECT epoch,
                (SELECT count(*) FROM dungeonmind.knowledge_native_source_admissions) admissions,
                (SELECT count(*) FROM dungeonmind.knowledge_native_source_spans) spans,
                (SELECT count(*) FROM dungeonmind.knowledge_native_span_terms) terms,
                (SELECT count(*) FROM dungeonmind.knowledge_record_versions) records,
                (SELECT count(*) FROM dungeonmind.knowledge_head_events) events
            FROM dungeonmind.knowledge_native_source_authority WHERE singleton_id=1
        """).fetchone()


def test_verified_admission_replays_after_descendant_and_honors_withdrawal(seed, monkeypatch):
    db, parent, pins = seed
    epoch = _counts(db)["epoch"]
    command = _operation(parent, pins)
    intent = command.prepare(db)
    assert command.read(db, intent) is None
    assert command.read_from_request(db) is None
    assert command.dispatch(db, intent) is None
    # Recreate the original command to reconcile a lost reply on a fresh connection.
    restored = _operation(parent, pins)
    receipt = restored.read(db, intent)
    assert receipt.origin == command.request.origin
    assert [b.client_ref for b in receipt.bindings] == ["opening", "word"]
    assert _counts(db) == dict(epoch=epoch + 1, admissions=1, spans=2, terms=1, records=2, events=2)
    second = _operation(parent, pins, key="source:second")
    second.request.expected_parent_revision_id = receipt.publication_receipt.published_revision_id
    following = second.prepare(db)
    second.dispatch(db, following)
    assert second.read(db, following).source_authority_epoch == epoch + 2
    assert command.prepare(db) == intent
    command.dispatch(db, intent)
    assert command.read(db, intent) == receipt
    transactions = 0
    transaction = PostgresDatabase.transaction

    def count(database):
        nonlocal transactions
        transactions += 1
        return transaction(database)

    with monkeypatch.context() as probe:
        probe.setattr(PostgresDatabase, "transaction", count)
        assert restored.read_from_request(db) == receipt
    assert transactions == 1
    other = _operation(parent, pins, body="New text")
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        other.dispatch(db, other.prepare(db))
    with pytest.raises(PersistenceIntegrityError, match="command mismatch"):
        other.read(db, intent)
    repo = PostgresNativeSourceEvidenceRepository(db)
    assert (
        repo.withdraw_native_source(
            space_id=parent.space_id,
            source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
        )
        == epoch + 3
    )
    assert command.read(db, intent) is None
    assert command.read_from_request(db) is None
    assert second.read(db, following) is not None
    assert _counts(db) == dict(epoch=epoch + 3, admissions=2, spans=4, terms=2, records=4, events=3)


def test_denied_or_changed_access_checked_before_receipt_lookup(seed):
    db, parent, pins = seed
    command = _operation(parent, pins)
    denied = replace(command, authorize=lambda *args: False)
    intent = command.prepare(db)
    with pytest.raises(PermissionError):
        denied.prepare(db)
    with pytest.raises(PermissionError):
        denied.dispatch(db, intent)
    with pytest.raises(PermissionError):
        denied.read(db, intent)
    with pytest.raises(PermissionError):
        denied.read_from_request(db)
    assert command.read(db, intent) is None
    command.dispatch(db, intent)
    with pytest.raises(PermissionError):
        denied.read(db, intent)
    with pytest.raises(PermissionError):
        denied.dispatch(db, intent)
    with pytest.raises(PersistenceIntegrityError, match="identity mismatch"):
        command.read(db, replace(intent, space_id="foreign"))
    assert command.read(db, intent)


def test_span_failure_rolls_back_authority_then_duplicate_retry_writes_once(seed, monkeypatch):
    db, parent, pins = seed
    command = _operation(parent, pins)
    intent = command.prepare(db)
    before = _counts(db)
    write = adapter._store_admission_spans

    def fail(*args):
        write(*args)
        raise RuntimeError("after terms")

    with monkeypatch.context() as m:
        m.setattr(adapter, "_store_admission_spans", fail)
        with pytest.raises(RuntimeError, match="after terms"):
            command.dispatch(db, intent)
    assert _counts(db) == before
    assert command.read(db, intent) is None

    def send(_):
        command.dispatch(db, intent)
        return command.read(db, intent)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(send, range(2))
    assert first and first == second
    assert _counts(db) == dict(
        epoch=before["epoch"] + 1, admissions=1, spans=2, terms=1, records=2, events=2
    )


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM dungeonmind.knowledge_native_source_spans",
        "UPDATE dungeonmind.knowledge_native_source_spans SET proof='{}'",
        "UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes='other'",
        "UPDATE dungeonmind.knowledge_native_source_admissions SET source_revision='{}'",
        "UPDATE dungeonmind.knowledge_native_source_admissions SET record_fingerprint='bad'",
        "UPDATE dungeonmind.knowledge_native_source_authority SET epoch=0",
        "INSERT INTO dungeonmind.knowledge_native_source_spans "
        "SELECT 'extra','extra',space_id,admission_id,'{}' "
        "FROM dungeonmind.knowledge_native_source_admissions",
    ],
)
def test_source_corruption_prevents_use(seed, statement):
    db, parent, pins = seed
    command = _operation(parent, pins)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    with db.transaction() as conn:
        conn.execute(statement)
    with pytest.raises(PersistenceIntegrityError):
        command.read(db, intent)
    with pytest.raises(PersistenceIntegrityError):
        command.read_from_request(db)


def test_copy_uses_the_pinned_record_source_and_honors_withdrawal(seed, monkeypatch):
    db, parent, pins = seed
    repo = PostgresNativeSourceEvidenceRepository(db)
    source = _operation(parent, pins)
    first = source.prepare(db)
    source.dispatch(db, first)
    receipt = source.read(db, first)
    pin = receipt.publication_receipt.published_revision_id
    later = _operation(parent, pins, key="source:later", body="Map — inland")
    later.request.expected_parent_revision_id = pin
    later_intent = later.prepare(db)
    later.dispatch(db, later_intent)

    request = dict(
        repository=repo,
        source_space_id=parent.space_id,
        source_revision_id=pin,
        created_at=source.request.created_at,
        **pins,
    )
    body_reads = []
    metadata_reads = []
    get_body = _PostgresNativeTextSourceView.get_native_text_source
    get_metadata = _PostgresNativeTextSourceView.get_native_metadata_snapshot

    def count_body(self, **kwargs):
        if self._space_id == parent.space_id:
            body_reads.append(kwargs["span_id"])
        return get_body(self, **kwargs)

    def count_metadata(self, **kwargs):
        if self._space_id == parent.space_id:
            metadata_reads.append(kwargs["artifact_ids"])
        return get_metadata(self, **kwargs)

    with monkeypatch.context() as counted:
        counted.setattr(_PostgresNativeTextSourceView, "get_native_text_source", count_body)
        counted.setattr(
            _PostgresNativeTextSourceView, "get_native_metadata_snapshot", count_metadata,
        )
        copied = copy_native_world(**request, operation_id="copy:pinned-record")
    assert sorted(body_reads) == sorted(binding.span_id for binding in receipt.bindings)
    assert metadata_reads == [[receipt.source_artifact_id]]
    assert copied == copy_native_world(**request, operation_id="copy:pinned-record")
    stored = repo.get_revision(copied.space_id, copied.revision_id)
    assert len(stored.graph_payload["evidence"]) == len(receipt.bindings)
    evidence = stored.graph_payload["evidence"][0]
    snapshot = repo.open_native_source_view(copied.space_id).get_native_metadata_snapshot(
        artifact_ids=[evidence["source_artifact_id"]],
        revision_ids=[evidence["source_revision_id"]],
    )
    assert snapshot.get_origin(evidence["source_artifact_id"], evidence["source_revision_id"]) == (
        receipt.origin
    )
    assert repo.get_head(parent.space_id).head_revision_id == (
        later.read(db, later_intent).publication_receipt.published_revision_id
    )

    repo.withdraw_native_source(
        space_id=parent.space_id,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(NativeWorldCopyError, match="unavailable"):
        copy_native_world(**request, operation_id="copy:withdrawn-record")



def test_release_proves_unrelated_source_admission_and_withdrawal(seed):
    db, parent, pins = seed
    epoch = _counts(db)["epoch"]
    command = _operation(parent, pins)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    receipt = command.read(db, intent)
    assert receipt.source_authority_epoch == epoch + 1
    other_world = "world:unchanged"

    def release(world, observed=epoch):
        return record_source_release_is_current(db, space_id=world, acquired_epoch=observed)

    assert release(other_world)
    assert not release(parent.space_id)
    repository = PostgresNativeSourceEvidenceRepository(db)
    repository.withdraw_native_source(
        space_id=parent.space_id, source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    assert release(other_world)
    assert release(other_world, epoch + 1)
    assert not release(parent.space_id, epoch + 1)
