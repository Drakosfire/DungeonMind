"""Read metadata and exact spans across a source proof format transition."""

from hashlib import sha256

import pytest
from psycopg import Connection
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_source_catalog import (
    RecordEvidenceExcerptLimitError,
    read_record_evidence_excerpts_if_active,
)
from dungeonmind.infrastructure.postgres.vnext_sources import _PostgresNativeTextSourceView
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import _snapshot_seed, isolated
from tests.integration.test_postgres_record_source import _operation
from tests.unit.test_vnext_native_source_admission import _domain, _request

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def mixed(isolated):
    db, parent, pins = _snapshot_seed(isolated)
    repo = PostgresNativeSourceEvidenceRepository(db)
    space = parent.space_id
    request = _request(space_id=space, parent_revision_id=parent.revision_id)
    partial = request.body_text[:3].encode()
    request.spans.append(request.spans[0].model_copy(update={
        "client_ref": "partial", "evidence_role": "context", "end_byte": len(partial),
        "expected_slice_sha256": sha256(partial).hexdigest(),
    }))
    old = publish_native_text_source_evidence(repository=repo, request=request, **pins)
    prior = repo.get_revision(space, old.published_revision_id)
    assert prior is not None
    current = prior.revision
    convert_fixture(db, current)
    before = repo.open_native_source_view(space)
    created = []
    rid = current.revision_id
    for i in range(2):
        command = _operation(current, pins, key=f"lab:source-{i}", body=f"Harbor — {i}")
        command.request.expected_parent_revision_id = rid
        pin = command.prepare(db)
        command.dispatch(db, pin)
        receipt = command.read(db, pin)
        assert receipt is not None
        rid = receipt.publication_receipt.published_revision_id
        created.append(receipt)
    return db, space, before, [old, *created]


def _metadata(view, receipts):
    return view.get_native_metadata_snapshot(
        artifact_ids=[r.source_artifact_id for r in receipts],
        revision_ids=[r.source_revision_id for r in receipts],
    )


def _key(receipt):
    return (receipt.source_artifact_id, receipt.source_revision_id, receipt.bindings[0].span_id)


def test_record_excerpts_return_only_selected_bytes(mixed, monkeypatch):
    db, space, _, (old, first, second) = mixed
    repo = PostgresNativeSourceEvidenceRepository(db)
    last = second.publication_receipt.published_revision_id
    partial, whole = old.bindings[1], first.bindings[0]
    assert partial.client_ref == "partial"
    domain = _domain()
    view = repo.open_native_source_view(space)
    old_slice = view.get_native_text_source(
        source_artifact_id=old.source_artifact_id, source_revision_id=old.source_revision_id,
        span_id=partial.span_id,
    )
    assert old_slice is not None
    fragment = old_slice.body_bytes[old_slice.span_proof.start_byte:old_slice.span_proof.end_byte]
    limit = len(fragment) + len("Harbor — 0".encode())

    originals = _PostgresNativeTextSourceView._read_native_span_records

    def metadata_only(self, keys, **kwargs):
        assert kwargs["include_body"] is False
        return originals(self, keys, **kwargs)

    monkeypatch.setattr(_PostgresNativeTextSourceView, "_read_native_span_records", metadata_only)

    def read(max_bytes=limit, authorize=lambda *_: True, repository=repo):
        return read_record_evidence_excerpts_if_active(
            repository, space_id=space, revision_id=last, authorize=authorize,
            domain_contract=domain, max_bytes=max_bytes,
            evidence_ref_ids=(whole.evidence_ref_id, "missing", partial.evidence_ref_id),
        )

    result = read()
    assert result is not None
    assert [(value.text, value.byte_count, value.role) for value in result.values()] == [
        ("Harbor — 0", len("Harbor — 0".encode()), "support"),
        (fragment.decode(), len(fragment), "context"),
    ]
    assert list(result) == [whole.evidence_ref_id, partial.evidence_ref_id]
    with pytest.raises(RecordEvidenceExcerptLimitError):
        read(limit - 1)
    with pytest.raises(PermissionError):
        read(authorize=lambda *_: False)

    def restrict(space_id, entries):
        assert space_id == space
        (artifact, _, origin), = entries
        if artifact.source_artifact_id == first.source_artifact_id:
            assert origin == first.origin
            artifact = artifact.model_copy(update={"status": "retracted"})
        return [artifact]

    restricted = PostgresNativeSourceEvidenceRepository(db, source_read_projection=restrict)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions "
            "SET body_bytes = body_bytes || 'x'::bytea WHERE admission_id=%s",
            (first.publication_receipt.publication_id,),
        )
    # Hidden bodies are outside the byte query. The same corruption is fatal
    # when a caller has access to that source.
    assert read(repository=restricted) == {partial.evidence_ref_id: result[partial.evidence_ref_id]}
    with pytest.raises(PersistenceIntegrityError, match="body digest drift"):
        read()
    repo.withdraw_native_source(
        space_id=space, source_artifact_id=first.source_artifact_id,
        source_revision_id=first.source_revision_id,
    )
    assert read() == {partial.evidence_ref_id: result[partial.evidence_ref_id]}

    with db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions "
            "SET body_bytes = body_bytes || 'x'::bytea WHERE admission_id=%s",
            (old.admission_id,),
        )
    with pytest.raises(PersistenceIntegrityError, match="body digest drift"):
        read()


def test_mixed_views_batch_publications_and_keep_exact_origins(mixed, monkeypatch):
    db, space, before, receipts = mixed
    repo = PostgresNativeSourceEvidenceRepository(db)
    view = repo._open_native_source_view(space)
    old, first, second = receipts
    assert set(_metadata(before, receipts).provenance.artifacts_by_id) == {old.source_artifact_id}
    assert before.get_native_text_sources([_key(first)]) == (None,)
    calls = []
    execute = Connection.execute

    def trace(conn, query, *args, **kwargs):
        calls.append(str(query))
        return execute(conn, query, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", trace)
        for selection in ([first], receipts):
            calls.clear()
            metadata = _metadata(view, selection)
            assert set(metadata.provenance.artifacts_by_id) == {
                r.source_artifact_id for r in selection
            }
            assert len(calls) == 5 and all("body_bytes" not in sql for sql in calls)
            assert sum("knowledge_publication_receipts" in sql for sql in calls) == 1
            for receipt in selection:
                assert metadata.get_origin(*_key(receipt)[:2]) == receipt.origin
    keys = [_key(second), _key(old), _key(first), _key(first)]
    results = view.get_native_text_sources(keys)
    assert results[2] == results[3]
    for key, row in zip(keys, results, strict=True):
        exact = view.get_native_text_source(
            source_artifact_id=key[0], source_revision_id=key[1], span_id=key[2]
        )
        assert exact == row and exact is not None
        assert exact.span_proof.span_id == key[2]
    assert results[0] is not None and results[0].body_bytes == "Harbor — 1".encode()
    assert view.get_native_text_sources([(*keys[0][:2], "missing")]) == (None,)
    assert repo.get_native_source_admission_receipt(space, old.admission_id) == old
    with pytest.raises(PersistenceIntegrityError):
        repo.get_native_source_admission_receipt(space, first.publication_receipt.publication_id)


def test_projected_and_withdrawn_record_source(mixed):
    db, space, _, receipts = mixed
    new = receipts[-1]

    def policy(selected, entries):
        assert selected == space and entries[0][2] == new.origin
        return [a.model_copy(update={"status": "retracted"}) for a, _, _ in entries]

    restricted = PostgresNativeSourceEvidenceRepository(db, source_read_projection=policy)
    repo = PostgresNativeSourceEvidenceRepository(db)
    earlier = repo._open_native_source_view(space)
    hidden = restricted._open_native_source_view(space)
    repo.withdraw_native_source(
        space_id=space,
        source_artifact_id=new.source_artifact_id,
        source_revision_id=new.source_revision_id,
    )
    for view, status in (
        (earlier, "active"),
        (repo._open_native_source_view(space), "retracted"),
        (hidden, "retracted"),
    ):
        artifact = _metadata(view, [new]).provenance.get_artifact(new.source_artifact_id)
        assert artifact is not None and artifact.status == status
        (span,) = view.get_native_span_metadata([_key(new)])
        (exact,) = view.get_native_text_sources([_key(new)])
        assert span is not None and span.artifact.status == status
        assert exact is not None and exact.source_artifact.status == status


@pytest.mark.parametrize(
    "corruption",
    [
        "UPDATE dungeonmind.knowledge_publication_receipts "
        "SET record_fingerprint=repeat('0',64) WHERE publication_id=%s",
        "UPDATE dungeonmind.knowledge_native_source_admissions "
        "SET record_fingerprint=repeat('0',64) WHERE admission_id=%s",
        "DELETE FROM dungeonmind.knowledge_native_source_spans WHERE admission_id=%s",
    ],
)
def test_view_does_not_trust_unverified_record_companions(mixed, corruption):
    db, space, _, receipts = mixed
    view = PostgresNativeSourceEvidenceRepository(db)._open_native_source_view(space)
    new = receipts[-1]
    with db.transaction() as conn:
        conn.execute(corruption, (new.publication_receipt.publication_id,))
    with pytest.raises(PersistenceIntegrityError):
        _metadata(view, receipts)
    with pytest.raises(PersistenceIntegrityError):
        view.get_native_text_sources([_key(new)])
    with pytest.raises(PersistenceIntegrityError):
        view.get_native_text_source(
            source_artifact_id=new.source_artifact_id,
            source_revision_id=new.source_revision_id,
            span_id=new.bindings[0].span_id,
        )


def test_exact_span_read_rejects_changed_bytes_even_after_metadata_discovery(mixed):
    db, space, _, receipts = mixed
    view = PostgresNativeSourceEvidenceRepository(db)._open_native_source_view(space)
    new = receipts[-1]
    with db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions "
            "SET body_bytes='wrong' WHERE admission_id=%s",
            (new.publication_receipt.publication_id,),
        )
    assert _metadata(view, [new]).get_origin(*_key(new)[:2]) == new.origin
    with pytest.raises(PersistenceIntegrityError, match="fingerprint drift"):
        view.get_native_text_sources([_key(new)])
    with pytest.raises(PersistenceIntegrityError, match="body digest drift"):
        view.get_native_span_metadata([_key(new)])


@pytest.mark.parametrize("field", ["bindings", "header"])
def test_source_fingerprint_alone_cannot_change_binding_or_full_header(mixed, field):
    db, space, _, receipts = mixed
    new = receipts[-1]
    key = new.publication_receipt.publication_id
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM dungeonmind.knowledge_native_source_admissions WHERE admission_id=%s",
            (key,),
        ).fetchone()
        receipt = row["receipt_payload"]
        if field == "bindings":
            receipt["bindings"].reverse()
        else:
            publication = receipt["publication_receipt"]
            header = publication["header_sha256"]
            publication["header_sha256"] = header[:-1] + ("1" if header[-1] == "0" else "0")
        fingerprint = canonical_sha256(
            dict(
                artifact=row["source_artifact"],
                revision=row["source_revision"],
                body_sha256=row["source_revision"]["content_sha256"],
                proofs=row["span_proofs"],
                origin=row["origin"],
                receipt=receipt,
            )
        )
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions "
            "SET receipt_payload=%s,record_fingerprint=%s WHERE admission_id=%s",
            (Jsonb(receipt), fingerprint, key),
        )
    view = PostgresNativeSourceEvidenceRepository(db).open_native_source_view(space)
    with pytest.raises(PersistenceIntegrityError, match=r"binding drift|publication drift"):
        _metadata(view, receipts)
