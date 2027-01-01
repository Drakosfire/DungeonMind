"""A profile adoption has a new identity but opens and closes no records."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg import Connection
from pydantic import BaseModel

from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.application.vnext.records import StoredKnowledgeRevision
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_export,
    record_import,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_profile import PostgresRecordProfileRepository
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import (
    _args,
    _fixture_checkpoint,
    _person,
)
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_export import _export
from tests.integration.test_postgres_record_first_checkpoint import converted
from tests.integration.test_postgres_record_retirement import _plan
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_profile_transition import fixture, transition

__all__ = ["admitted", "converted", "copy_db", "isolated"]
pytestmark = pytest.mark.integration


def _apply(db, rid, key="apply"):
    f = fixture()
    return transition(
        f,
        repository=PostgresRecordProfileRepository(db),
        request=f.request.model_copy(
            update={"expected_parent_revision_id": rid, "publication_id": key}
        ),
    )


def _rows(db):
    with db.transaction() as conn:
        assert not conn.execute(
            "SELECT FROM dungeonmind.knowledge_revisions WHERE graph_payload IS NOT NULL"
        ).fetchone()
        return conn.execute(
            "SELECT * FROM dungeonmind.knowledge_record_versions ORDER BY kind,record_id,start_at"
        ).fetchall()


def test_converted_preserves_unsorted_parent_and_replay(converted):
    db, original = converted
    rid = original.revision.revision_id
    before = _rows(db)
    receipt = _apply(db, rid)
    assert _rows(db) == before
    assert (
        _export(db, receipt.published_revision_id)
        == _export(db, rid)
        == original._payload_json.encode()
    )
    assert _apply(db, rid) == receipt


@pytest.mark.parametrize("matching_profile_rows", [True, False])
def test_append_profile_and_followup_admission_preserve_pins(
    admitted, monkeypatch, matching_profile_rows,
):
    db, _, _ = admitted
    _, rid, _ = _person(admitted)
    before = _rows(db)
    original = _export(db, rid)
    receipt = _apply(db, rid)
    child = receipt.published_revision_id
    assert _rows(db) == before
    assert _export(db, child) == original
    f = fixture()
    request = _request(
        space_id=SPACE, parent_revision_id=child, admission_id="next", body="new text"
    )
    source = RecordSourceCommand(request, f.domain, f.target, lambda *_: True)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    newer = source.read(db, intent).publication_receipt.published_revision_id
    transferred = []
    receipt_reads = []
    execute = Connection.execute

    def observe_graph_reads(conn, query, *args, **kwargs):
        cursor = execute(conn, query, *args, **kwargs)
        if str(query).startswith(record_export._RECORD_RECEIPT_SELECT):
            receipt_reads.append(cursor.rowcount)
        if "THEN NULL ELSE body END AS body" not in str(query):
            return cursor
        rows = list(cursor)
        transferred.append((len(rows), sum(row["body"] is not None for row in rows)))
        return rows

    validated = []
    reused_metadata = []
    decode = record_import._SnapshotGraphRows.decoded
    model_validate = BaseModel.model_validate.__func__

    def observe_model_validation(rows, *args):
        calls = shared = 0

        def count(model, body, **kwargs):
            nonlocal calls, shared
            calls += 1
            if isinstance(body.get("metadata"), BaseModel):
                shared += 1
            return model_validate(model, body, **kwargs)

        with monkeypatch.context() as models:
            models.setattr(BaseModel, "model_validate", classmethod(count))
            decoded = decode(rows, *args)
        validated.append((sum(map(len, decoded)), calls))
        reused_metadata.append(shared)
        return decoded

    normalized = []
    metadata_skips = []
    encode = record_import.encode_native_graph_payload
    dump = BaseModel.model_dump

    def observe_normalization(**kwargs):
        calls = skipped = 0

        def count(model, *args, **options):
            nonlocal calls, skipped
            calls += 1
            skipped += options.get("exclude") == {"metadata"}
            return dump(model, *args, **options)

        with monkeypatch.context() as encoder:
            encoder.setattr(BaseModel, "model_dump", count)
            graph = encode(**kwargs)
        normalized.append((sum(map(len, graph.values())), calls))
        metadata_skips.append(skipped)
        return graph

    with monkeypatch.context() as reference:
        reference.setattr(
            record_import._SnapshotGraphRows, "normalize",
            lambda _, model: model.model_dump(mode="json"),
        )
        expected_export = _export(db, newer)

    def unexpected_decode(_stored):
        pytest.fail("export decoded an already verified canonical Graph")

    lineage_reads = 0
    read_lineage = record_export._lineage

    def observe_lineage(conn, space):
        nonlocal lineage_reads
        lineage_reads += 1
        return read_lineage(conn, space)

    profile_encodings = 0
    serialize = record_import.canonical_json

    def observe_profile_json(value):
        nonlocal profile_encodings
        encoded = serialize(value)
        if encoded.encode("utf-8") == original:
            profile_encodings += 1
        return encoded

    expected_work = [(8, 8)] if matching_profile_rows else [(7, 7), (8, 1)]
    expected_metadata = [1] if matching_profile_rows else [1, 0]
    read_raw = record_import._export_import
    with db.transaction() as conn:
        profile_step = conn.execute(
            "SELECT event_id FROM dungeonmind.knowledge_head_events WHERE target_revision_id=%s",
            (child,),
        ).fetchone()["event_id"]

    def noncanonical_profile_rows(conn, space, step, *, rows=None):
        graph = read_raw(conn, space, step, rows=rows)
        if rows is not None and step == profile_step:
            # Simulate an older row projection that does not already encode the
            # exact canonical profile. The stable snapshot still owns fallback.
            graph["entities"] = graph["entities"][1:]
        return graph

    with monkeypatch.context() as export:
        if not matching_profile_rows:
            export.setattr(record_import, "_export_import", noncanonical_profile_rows)
        export.setattr(StoredKnowledgeRevision, "graph_payload", property(unexpected_decode))
        export.setattr(Connection, "execute", observe_graph_reads)
        export.setattr(record_import._SnapshotGraphRows, "decoded", observe_model_validation)
        export.setattr(record_import, "encode_native_graph_payload", observe_normalization)
        export.setattr(record_export, "_lineage", observe_lineage)
        export.setattr(record_import, "_lineage", observe_lineage)
        export.setattr(record_import, "canonical_json", observe_profile_json)
        export.setattr(vnext_knowledge, "canonical_json", observe_profile_json)
        verified = PostgresNativeSourceEvidenceRepository(db)._read_record_graph(SPACE, newer)
        assert verified._payload_json.encode() == expected_export
        assert profile_encodings == 1
        assert lineage_reads == 1
        assert receipt_reads == [3]
        profile, ancestor, head = transferred
        assert profile[0] == profile[1] > 0
        assert ancestor == (0, 0)
        assert head[0] == head[1] + 1 < 8
        assert validated == expected_work
        assert normalized == expected_work
        assert reused_metadata == expected_metadata
        assert metadata_skips == expected_metadata
        metadata_skips.clear()
        transferred.clear()
        validated.clear()
        reused_metadata.clear()
        normalized.clear()
        profile_encodings = 0
        lineage_reads = 0
        receipt_reads.clear()
        assert _export(db, newer) == verified._payload_json.encode()
        assert profile_encodings == 1
        assert lineage_reads == 1
        assert receipt_reads == [3]
        assert transferred == [profile, ancestor, head]
        assert validated == expected_work
        assert normalized == expected_work
        assert reused_metadata == expected_metadata
        assert metadata_skips == expected_metadata

        # The latest source append opens one interval. Its verified body must
        # not be fetched a second time when reading the current Graph.
        transferred.clear()
        with monkeypatch.context() as baseline:
            baseline.setattr(record_import._SnapshotGraphRows, "remember_openings", lambda *_: None)
            assert _export(db, newer) == verified._payload_json.encode()
        assert transferred == [profile, ancestor, (head[0], head[1] + 1)]
        assert _export(db, newer) != original
        assert _export(db, rid) == _export(db, child) == original
    assert _apply(db, rid) == receipt
    with pytest.raises(KnowledgeStaleParentRevisionError):
        _apply(db, rid, "other")


def test_profile_survives_later_retirement_audit_without_reviving_parent(admitted):
    db, _, _ = admitted
    _, rid, ids = _person(admitted)
    child = _apply(db, rid).published_revision_id
    checkpoint = _fixture_checkpoint(db, _args(db, child, "assertion", ids["Scout"], (rid,)))
    assert _export(db, child) is None and _export(db, rid) is None
    latest = checkpoint.revision.revision_id
    assert _export(db, latest) == checkpoint._payload_json.encode()
    request = _args(db, latest, "entity", ids["entity-op"], (rid, child))["request"]
    assert len(_plan(db, request).residuals) == 3


def test_competing_profile_requests_have_one_winner(admitted):
    db, receipt, _ = admitted
    rid = receipt.publication_receipt.published_revision_id

    def publish(key):
        try:
            return _apply(db, rid, key)
        except KnowledgeStaleParentRevisionError:
            return None

    with ThreadPoolExecutor(2) as pool:
        winners = [value for value in pool.map(publish, ("one", "two")) if value is not None]
    assert len(winners) == 1
    assert _apply(db, rid, winners[0].publication_id) == winners[0]


def test_missing_receipt_invalidates_profile_link(admitted):
    db, receipt, _ = admitted
    rid = receipt.publication_receipt.published_revision_id
    child = _apply(db, rid).published_revision_id
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM dungeonmind.knowledge_publication_receipts WHERE publication_id='apply'"
        )
    with pytest.raises(PersistenceIntegrityError, match="profile receipt"):
        _export(db, child)


def test_profile_export_rechecks_command_after_reconstructing_graph(admitted, monkeypatch):
    db, receipt, _ = admitted
    parent = receipt.publication_receipt.published_revision_id
    child = _apply(db, parent).published_revision_id
    read_receipt = record_import._profile_link

    def mismatched_command(*args):
        valid = read_receipt(*args)
        return valid.model_copy(update={"command_sha256": "0" * 64})

    monkeypatch.setattr(record_import, "_profile_link", mismatched_command)
    with pytest.raises(PersistenceIntegrityError, match="profile command drift"):
        _export(db, child)


def test_altered_content_cannot_hide_inside_a_profile_command(admitted):
    from dungeonmind.application.vnext.profile_transition import read_profile_parent
    from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand

    db, receipt, _ = admitted
    key = receipt.publication_receipt.published_revision_id
    repo = PostgresRecordProfileRepository(db)
    original = read_profile_parent(repo, SPACE, key)
    request = fixture().request
    command = PublishKnowledgeRevisionCommand(
        space_id=SPACE,
        parent_revision_id=key,
        expected_parent_revision_id=key,
        operation_ids=[request.publication_id],
        graph_schema=original.revision.graph_schema,
        graph_payload={**original.graph_payload, "entities": []},
        domain_contract_ref=request.domain_contract_ref,
        semantic_profile_ref=request.to_profile_ref,
        created_at=request.created_at,
    )
    with pytest.raises(PersistenceIntegrityError, match="changed graph"):
        repo.publish_publication(command, request.publication_id)
    assert repo.get_head(SPACE).head_revision_id == key
    assert repo.get_publication_receipt(SPACE, request.publication_id) is None
