"""Atomic source extensions and independent recovery on both admission formats."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.errors import (
    KnowledgePublicationIdempotencyConflictError,
    KnowledgeStaleParentRevisionError,
    NativeTextSourceAdmissionIntegrityError,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_extension as adapter
from dungeonmind.infrastructure.postgres.record_append import _header
from dungeonmind.infrastructure.postgres.record_import import _record_graph
from dungeonmind.infrastructure.postgres.record_source_release import (
    record_source_release_is_current,
)
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension_view import _setup
from tests.integration.test_postgres_record_source import _counts

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture(params=["record", "converted"])
def selected(isolated, request):
    db, repo, _, _, _, command = _setup(isolated, request.param)
    return db, repo, command


def _change(command, key, start, end):
    request = command.request.model_copy(deep=True)
    request.extension_id = key
    span = request.spans[0]
    span.start_byte, span.end_byte = start, end
    span.expected_slice_sha256 = sha256("Map — harbor".encode()[start:end]).hexdigest()
    return replace(command, request=request)


def _graph(db, space, rid):
    with db.transaction() as conn:
        header, step = _header(conn, space, rid)
        return _record_graph(conn, header, step)


def test_atomic_replay_and_reconstruction(selected, monkeypatch):
    db, repo, command = selected
    request = command.request
    space, parent = request.space_id, request.expected_parent_revision_id
    initial = _counts(db)
    before = _graph(db, space, parent)
    intent = command.prepare(db)
    assert command.read(db, intent) is None

    def interrupt(conn, *args, **kwargs):
        original(conn, *args, **kwargs)
        raise RuntimeError("after term insert")

    original = adapter.store_native_span_terms
    with monkeypatch.context() as patch:
        patch.setattr(adapter, "store_native_span_terms", interrupt)
        with pytest.raises(RuntimeError, match="after term insert"):
            command.dispatch(db, intent)
    assert _counts(db) == initial
    assert repo.get_head(space).head_revision_id == parent
    assert command.read(db, intent) is None
    execute = Connection.execute

    def inspect(conn, query, *args, **kwargs):
        sql = " ".join(str(query).lower().split())
        assert "graph_payload" not in sql.replace("graph_payload_sha256", "").replace(
            "graph_payload is not null", ""
        )
        if "from dungeonmind.knowledge_record_versions" in sql:
            assert "start_at" in sql or "end_at" in sql
        return execute(conn, query, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", inspect)
        assert command.prepare(db) == intent
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(lambda _: command.dispatch(db, intent), range(2))) == [None, None]
        receipt = command.read(db, intent)
        assert (
            receipt
            and receipt.publication_receipt.published_revision_id
            == intent.expected_published_revision_id
        )
    expected = dict(initial)
    for key in ("epoch", "terms", "records", "events"):
        expected[key] += 1
    assert _counts(db) == expected
    assert _graph(db, space, parent) == before
    child = receipt.publication_receipt.published_revision_id
    after = _graph(db, space, child)
    assert len(after["evidence"]) == len(before["evidence"]) + 1
    assert all(after[key] == before[key] for key in ("entities", "aliases", "assertions"))
    duplicate = _change(command, "duplicate", 8, 14)
    duplicate.request.expected_source_authority_epoch = receipt.source_authority_epoch
    duplicate.request.expected_parent_revision_id = child
    with pytest.raises(NativeTextSourceAdmissionIntegrityError) as exc:
        duplicate.prepare(db)
    assert exc.value.reason == "extension_interval_already_registered"
    other = _change(duplicate, "another", 8, 12)
    other.dispatch(db, other.prepare(db))
    assert command.prepare(db) == intent
    command.dispatch(db, intent)
    assert command.read(db, intent) == receipt
    assert _counts(db)["events"] == expected["events"] + 1


def test_authority_and_provenance_are_live_on_every_call(selected):
    db, repo, command = selected
    intent = command.prepare(db)
    denied = replace(command, authorize=lambda *_: 1)
    for call in (
        lambda: denied.prepare(db),
        lambda: denied.dispatch(db, intent),
        lambda: denied.read(db, intent),
    ):
        with pytest.raises(PermissionError):
            call()

    def hide(space, rows):
        return [row[0].model_copy(update={"status": "retracted"}) for row in rows]

    hidden = replace(command, source_projection=hide)
    with pytest.raises(PermissionError):
        hidden.dispatch(db, intent)
    wrong = replace(command, evidence_ref_id="other", authorize=lambda *_: True)
    with pytest.raises(PersistenceIntegrityError):
        wrong.dispatch(db, intent)
    assert command.read(db, intent) is None
    command.dispatch(db, intent)
    with pytest.raises(PermissionError):
        hidden.read(db, intent)
    different = _change(command, command.request.extension_id, 8, 12)
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        different.prepare(db)
    for call in (different.dispatch, different.read):
        with pytest.raises(PersistenceIntegrityError, match="prepared intent"):
            call(db, intent)
    request = command.request
    repo.withdraw_native_source(
        space_id=request.space_id,
        source_artifact_id=request.source_artifact_id,
        source_revision_id=request.source_revision_id,
    )
    for call in (command.dispatch, command.read):
        with pytest.raises(PermissionError):
            call(db, intent)
    with pytest.raises(PermissionError):
        command.prepare(db)


def test_conflicting_intervals_and_stale_parent(selected):
    db, _, command = selected
    for end in (3, 14):
        duplicate = _change(command, "duplicate", 0, end)
        with pytest.raises(NativeTextSourceAdmissionIntegrityError) as exc:
            duplicate.prepare(db)
        assert exc.value.reason == "extension_interval_already_registered"
    intent = command.prepare(db)
    other = _change(command, "another", 8, 12)
    other.dispatch(db, other.prepare(db))
    with pytest.raises(KnowledgeStaleParentRevisionError):
        command.prepare(db)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        command.dispatch(db, intent)
    assert command.read(db, intent) is None


def test_changed_epoch_without_new_parent_and_missing_companion(selected):
    db, _, command = selected
    intent = command.prepare(db)
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        conn.execute("UPDATE dungeonmind.knowledge_native_source_authority SET epoch=epoch+1")
    with pytest.raises(NativeTextSourceAdmissionIntegrityError) as exc:
        command.dispatch(db, intent)
    assert exc.value.reason == "extension_source_epoch_stale"
    assert command.read(db, intent) is None
    fresh = _change(command, "fresh", 8, 12)
    fresh.request.expected_source_authority_epoch += 1
    saved = fresh.prepare(db)
    fresh.dispatch(db, saved)
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        conn.execute(
            "DELETE FROM dungeonmind.knowledge_native_source_extensions "
            "WHERE space_id=%s AND extension_id=%s",
            (saved.space_id, saved.publication_id),
        )
    with pytest.raises(PersistenceIntegrityError, match="missing record extension receipt"):
        fresh.read(db, saved)



def test_release_refuses_selected_world_change_and_proves_unrelated_extension(selected):
    db, _, command = selected
    epoch = _counts(db)["epoch"]
    actual_world = command.request.space_id
    other_world = "world:unchanged"

    def release(world, observed=epoch):
        return record_source_release_is_current(db, space_id=world, acquired_epoch=observed)

    assert release(actual_world)
    assert not release(actual_world, epoch + 1)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    receipt = command.read(db, intent)
    assert receipt.source_authority_epoch == epoch + 1
    assert release(other_world)
    assert not release(actual_world)

    with db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_authority "
            "SET epoch=epoch+1 WHERE singleton_id=1"
        )
    assert not release(other_world)
