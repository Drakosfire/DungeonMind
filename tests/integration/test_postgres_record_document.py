"""Exact support from several publications of the same saved document."""

from dataclasses import replace
from hashlib import sha256

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    record_admission,
    record_converted_passage,
    record_extension_passage,
    record_head,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_admission import RecordAdmissionSelection
from dungeonmind.infrastructure.postgres.record_document import RecordDocumentUse
from tests.integration import test_postgres_record_extension_dependent as extension_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension_dependent import _ready, selected
from tests.integration.test_postgres_record_extension_passage import _lookup
from tests.integration.test_postgres_record_preparation import _read
from tests.integration.test_postgres_record_source import _counts

__all__ = ["isolated", "selected"]
pytestmark = pytest.mark.integration


def _group(db, root, edit):
    added = edit.source.selection
    pin = added._root(root.publication_receipt.publication_id, root.bindings[0].evidence_ref_id)
    keys = frozenset([pin.evidence_ref_id, added.evidence_ref_id])
    source = RecordDocumentUse(pin, keys, lambda _, choice, refs: choice == pin and refs == keys)
    contribution = edit.contribution.model_copy(deep=True)
    contribution.items[1].metadata.evidence_ref_ids = sorted(keys)
    return replace(
        edit,
        contribution=contribution,
        source=source,
        source_intent=source.prepare(db),
        expected_parent_header_sha256=None,
    )


@pytest.mark.parametrize("split", [False, True])
def test_document_batches_extension_locators_and_visibility(isolated, monkeypatch, split):
    db, _, root, writer, _ = _ready(isolated, "record")
    other = writer.request.spans[0].model_copy(
        update={
            "client_ref": "other",
            "start_byte": 0,
            "end_byte": 7,
            "expected_slice_sha256": sha256("Map —".encode()).hexdigest(),
        }
    )
    if not split:
        request = writer.request.model_copy(update={"spans": [*writer.request.spans, other]})
        writer = replace(writer, request=request)
    intent = writer.prepare(db)
    writer.dispatch(db, intent)
    extension = writer.read(db, intent)
    extensions = [extension]
    if split:
        request = writer.request.model_copy(
            update={
                "extension_id": "extension:second",
                "expected_parent_revision_id": extension.publication_receipt.published_revision_id,
                "expected_source_authority_epoch": extension.source_authority_epoch,
                "spans": [other],
            }
        )
        writer = replace(writer, request=request)
        intent = writer.prepare(db)
        writer.dispatch(db, intent)
        extensions.append(writer.read(db, intent))

    admission = root.publication_receipt.publication_id
    pin = _lookup(extensions[-1])._root(admission, root.bindings[0].evidence_ref_id)
    groups = {frozenset(binding.evidence_ref_id for binding in e.bindings) for e in extensions}
    extension_keys = frozenset().union(*groups)
    keys = extension_keys | {pin.evidence_ref_id}
    use = RecordDocumentUse(pin, keys, lambda _, choice, refs: choice == pin and refs == keys)

    proofs = []
    locators = []
    checked = []
    hidden = None
    verify = record_extension_passage._verify_transition
    execute = Connection.execute

    def count(conn, publication, **options):
        proofs.append(publication.publication_id)
        return verify(conn, publication, **options)

    def inspect(conn, query, *args, **kwargs):
        params = args[0] if args else kwargs.get("params", ())
        result = execute(conn, query, *args, **kwargs)
        if "FROM unnest(%s::text[]) AS selected(key)" in str(query):
            locators.append(frozenset(params[0]))
        if "kind='evidence' AND record_id=ANY(%s) AND start_at=%s" in str(query):
            checked.append(frozenset(params[1]))
            if hidden is not None:
                return iter(row for row in result if row["record_id"] != hidden)
        return result

    monkeypatch.setattr(record_extension_passage, "_verify_transition", count)
    monkeypatch.setattr(Connection, "execute", inspect)
    assert use.prepare(db).admission_id == admission
    assert locators == [extension_keys]
    assert sorted(proofs) == sorted(e.extension_id for e in extensions)
    assert set(checked) == groups and len(checked) == len(extensions)

    hidden = max(extension_keys)
    with pytest.raises(PersistenceIntegrityError, match="extension evidence absent"):
        use.prepare(db)
    hidden = None
    missing = keys | {"evidence:missing"}
    with pytest.raises(PersistenceIntegrityError, match="missing or ambiguous document extension"):
        replace(
            use, evidence_ref_ids=missing, authorize=lambda _, choice, refs: refs == missing
        ).prepare(db)


@pytest.mark.parametrize("include_seed", [False, True])
def test_converted_document_checks_selected_original_spans_with_one_body_read(
    isolated, monkeypatch, include_seed
):
    request_for = extension_fixture._request

    def two_spans(**options):
        request = request_for(**options)
        other = request.spans[0].model_copy(
            update={
                "client_ref": "other",
                "start_byte": 0,
                "end_byte": 3,
                "expected_slice_sha256": sha256(options["body"].encode()[:3]).hexdigest(),
            }
        )
        return request.model_copy(update={"spans": [*request.spans, other]})

    monkeypatch.setattr(extension_fixture, "_request", two_spans)
    db, _, root, writer, _ = _ready(isolated, "converted")
    seed, sibling = [binding.evidence_ref_id for binding in root.bindings]
    keys = frozenset({seed, sibling} if include_seed else {sibling})
    pin = RecordAdmissionSelection(
        root.space_id,
        root.published_revision_id,
        root.source_authority_epoch,
        root.admission_id,
        seed,
        root.source_artifact_id,
        root.source_revision_id,
        writer.request.expected_body_sha256,
    )
    use = RecordDocumentUse(pin, keys, lambda _, choice, refs: choice == pin and refs == keys)
    read = record_converted_passage._read_native_record
    execute = Connection.execute
    bodies = []
    intervals = []

    def count(conn, space, admission, **options):
        result = read(conn, space, admission, **options)
        if options.get("include_body"):
            bodies.append((space, admission))
        return result

    def inspect(conn, query, *args, **kwargs):
        params = args[0] if args else kwargs.get("params", ())
        if (
            "kind='evidence' AND record_id=ANY(%s) AND start_at >= %s AND start_at <= %s"
            in " ".join(str(query).split())
        ):
            intervals.append(set(params[1]))
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(record_converted_passage, "_read_native_record", count)
    monkeypatch.setattr(Connection, "execute", inspect)
    prepared = use.prepare(db)
    assert prepared.admission_id == root.admission_id
    assert bodies == [(root.space_id, root.admission_id)]
    assert intervals == [{seed, sibling}]

    separate = {
        key: record_converted_passage.read_converted_passage(
            db, selection=replace(pin, evidence_ref_id=key), authorize=lambda *_: True
        ).intent.evidence_sha256
        for key in keys
    }
    assert prepared.evidence_sha256 == canonical_sha256(separate)


@pytest.mark.parametrize("selected", ["record"], indirect=True)
def test_document_preparation_reads_the_original_companion_once(selected, monkeypatch):
    db, _, root, edit = selected
    read = record_admission._load_source_companion
    calls = []

    def count(conn, space_id, admission_id):
        calls.append((space_id, admission_id))
        return read(conn, space_id, admission_id)

    monkeypatch.setattr(record_admission, "_load_source_companion", count)
    command = _group(db, root, edit)
    assert command.source_intent.admission_id == root.publication_receipt.publication_id
    assert calls == [(root.publication_receipt.space_id, root.publication_receipt.publication_id)]


@pytest.mark.parametrize("selected", ["record"], indirect=True)
def test_document_reuses_one_checked_registered_head(selected, monkeypatch):
    db, _, root, edit = selected
    read = record_head._registered_header
    calls = []

    def count(conn, space_id, expected):
        result = read(conn, space_id, expected)
        calls.append((result[0].space_id, result[0].revision_id))
        return result

    monkeypatch.setattr(record_head, "_registered_header", count)
    command = _group(db, root, edit)
    assert calls == [(command.source.selection.space_id, command.source_intent.parent_revision_id)]


@pytest.mark.parametrize("selected", ["record"], indirect=True)
def test_document_prepare_preserves_source_error_before_stale_head(selected):
    db, _, root, edit = selected
    command = _group(db, root, edit)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    assert command.read(db, intent).published_revision_id == intent.expected_published_revision_id

    source = command.source
    with pytest.raises(KnowledgeStaleParentRevisionError):
        source.prepare(db)
    bad = replace(
        source,
        selection=replace(source.selection, source_artifact_id="other"),
        authorize=lambda *_: True,
    )
    with pytest.raises(PersistenceIntegrityError, match="admitted source identity differs"):
        bad.prepare(db)


@pytest.mark.parametrize("sent", [False, True])
def test_original_and_extension_are_one_reviewed_selection(selected, monkeypatch, sent):
    db, repo, root, edit = selected
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    command = _group(db, root, edit)
    pin = command.source.selection
    keys = command.source.evidence_ref_ids
    prepared = _read(db, command, evidence_ref_ids=keys)
    assert {item.evidence_ref_id for item in prepared.dependencies.evidence} == keys
    with pytest.raises(PermissionError):
        _read(db, command, evidence_ref_ids={pin.evidence_ref_id})
    with pytest.raises(PermissionError):
        replace(command, contribution=edit.contribution).prepare(db)
    intent = command.prepare(db)
    with pytest.raises(PermissionError):
        replace(command, source=replace(command.source, authorize=lambda *_: 1)).dispatch(
            db, intent
        )
    for field in ("evidence_sha256", "parent_envelope_sha256", "admission_sha256"):
        with pytest.raises(PersistenceIntegrityError):
            replace(
                command, source_intent=replace(command.source_intent, **{field: "f" * 64})
            ).dispatch(db, intent)
    before = _counts(db)
    if sent:
        command.dispatch(db, intent)
        command.dispatch(db, intent)
        result = command.read(db, intent)
        assert result.published_revision_id == intent.expected_published_revision_id
    after = _counts(db)
    assert after["events"] == before["events"] + int(sent)
    assert after["epoch"] == before["epoch"]
    repo.withdraw_native_source(
        space_id=pin.space_id,
        source_artifact_id=pin.source_artifact_id,
        source_revision_id=pin.source_revision_id,
    )
    with pytest.raises(PermissionError):
        command.dispatch(db, intent)
    with pytest.raises(PermissionError):
        command.read_withdrawn_commit(db, source_receipt=root)
    recovery = replace(
        command, source=replace(command.source, authorize_recovery=command.source.authorize)
    )
    outcome = recovery.read_withdrawn_commit(db, source_receipt=root)
    if sent:
        assert outcome.result == result and outcome.publication == intent
    else:
        assert outcome is None


def test_only_saved_publication_may_recover_after_epoch_advance(selected):
    db, _, root, edit = selected
    command = _group(db, root, edit)
    intent = command.prepare(db)
    rival = replace(
        command,
        publication_id="other",
        publication=replace(command.publication, operation_ids=("other",)),
    )
    other = rival.prepare(db)
    command.dispatch(db, intent)
    result = command.read(db, intent)
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        conn.execute("UPDATE dungeonmind.knowledge_native_source_authority SET epoch=epoch+1")
    with pytest.raises(PermissionError):
        rival.dispatch(db, other)
    command.dispatch(db, intent)
    assert command.read(db, intent) == result


def test_reuse_governed_passage_with_original_after_conversion(isolated):
    from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
    from dungeonmind.infrastructure.postgres.record_add import RecordAddCommand
    from dungeonmind.infrastructure.postgres.record_admission import RecordAdmissionSelection
    from tests.integration.record_conversion import convert_fixture
    from tests.unit.test_vnext_native_source_admission import BODY
    from tests.unit.test_vnext_native_source_publication import exercise_success
    from tests.unit.test_vnext_prospective_publication import _publication

    db = isolated
    repo = PostgresNativeSourceEvidenceRepository(db)
    domain, profile, root, request, saved = exercise_success(repo, "new_intervals")
    rid = saved.publication_receipt.published_revision_id
    space = root.space_id
    convert_fixture(db, repo.get_revision(space, rid).revision)
    seed = root.bindings[0].evidence_ref_id
    keys = frozenset({seed, saved.bindings[0].evidence_ref_id})
    pin = RecordAdmissionSelection(
        space,
        rid,
        saved.source_authority_epoch_after,
        root.admission_id,
        seed,
        root.source_artifact_id,
        root.source_revision_id,
        sha256(BODY.encode()).hexdigest(),
    )

    def allowed(conn, selected, ids):
        return selected == pin and ids == keys

    use = RecordDocumentUse(pin, keys, allowed, allowed)
    contribution = request.contribution.model_copy(deep=True)
    contribution.items[1].metadata.evidence_ref_ids = sorted(keys)
    command = RecordAddCommand(
        contribution=contribution,
        dispositions=tuple(request.dispositions[:2]),
        publication=replace(_publication(rid), operation_ids=("reuse",)),
        publication_id="reuse",
        domain_contract=domain,
        semantic_profile=profile,
        source=use,
        source_intent=use.prepare(db),
        authorize=lambda *_: True,
    )
    intent = command.prepare(db)
    command.dispatch(db, intent)
    command.dispatch(db, intent)
    result = command.read(db, intent)
    assert result.published_revision_id == intent.expected_published_revision_id
    repo.withdraw_native_source(
        space_id=space,
        source_artifact_id=pin.source_artifact_id,
        source_revision_id=pin.source_revision_id,
    )
    with pytest.raises(PermissionError):
        command.read(db, intent)
    assert command.read_withdrawn_commit(db, source_receipt=root).result == result


def _two_documents(db, root, edit):
    from dungeonmind.infrastructure.postgres.record_append import _header
    from tests.integration.test_postgres_record_source import _operation

    single = _group(db, root, edit)
    pin = single.source.selection
    with db.transaction() as conn:
        parent, _ = _header(conn, pin.space_id, pin.revision_id)
    body = "Map — wharfs"
    admission = _operation(
        parent,
        dict(domain_contract=edit.domain_contract, semantic_profile=edit.semantic_profile),
        key="source:other",
        body=body,
    )
    admission.request.origin.object_id = "other"
    prepared = admission.prepare(db)
    admission.dispatch(db, prepared)
    other = admission.read(db, prepared)
    pin = replace(
        pin,
        revision_id=other.publication_receipt.published_revision_id,
        source_epoch=other.source_authority_epoch,
    )
    sibling = RecordAdmissionSelection(
        pin.space_id,
        pin.revision_id,
        pin.source_epoch,
        other.publication_receipt.publication_id,
        other.bindings[0].evidence_ref_id,
        other.source_artifact_id,
        other.source_revision_id,
        sha256(body.encode()).hexdigest(),
    )
    companion = frozenset({sibling.evidence_ref_id})
    keys = single.source.evidence_ref_ids | companion
    grants = ((pin, single.source.evidence_ref_ids), (sibling, companion))
    source = RecordDocumentUse(pin, keys, lambda _, p, k: (p, k) in grants, companions=(grants[1],))
    single.contribution.items[1].metadata.evidence_ref_ids = sorted(keys)
    return replace(
        single,
        source=source,
        source_intent=source.prepare(db),
        publication=replace(single.publication, expected_parent_revision_id=pin.revision_id),
    )


def test_companion_document_proves_complete_edit_and_retry(selected):
    db, repo, root, edit = selected
    command = _two_documents(db, root, edit)
    source = command.source
    ((second, other),) = source.companions
    keys = source.evidence_ref_ids
    prepared = _read(db, command, evidence_ref_ids=keys)
    assert {ref.evidence_ref_id for ref in prepared.dependencies.evidence} == keys
    with pytest.raises(PermissionError):
        _read(db, command, evidence_ref_ids=keys - other)
    intent = command.prepare(db)
    denied = replace(source, authorize=lambda _, p, k: p == source.selection)
    with pytest.raises(PermissionError):
        replace(command, source=denied).dispatch(db, intent)
    command.dispatch(db, intent)
    result = command.read(db, intent)
    assert result is not None
    command.dispatch(db, intent)
    assert command.read(db, intent) == result
    with pytest.raises(KnowledgeStaleParentRevisionError):
        source.prepare(db)
    repo.withdraw_native_source(
        space_id=second.space_id,
        source_artifact_id=second.source_artifact_id,
        source_revision_id=second.source_revision_id,
    )
    with pytest.raises(PermissionError):
        command.dispatch(db, intent)
    with pytest.raises(PermissionError):
        replace(
            command, source=replace(source, authorize_recovery=lambda *_: True)
        ).read_withdrawn_commit(db, source_receipt=root)


def test_document_partition_never_expands_a_grant(selected):
    db, _, root, edit = selected
    source = replace(_two_documents(db, root, edit).source, authorize=lambda *_: True)
    ((second, keys),) = source.companions
    for invalid in (
        replace(second, space_id="space:elsewhere"),
        replace(second, revision_id="rev:other"),
        replace(second, source_epoch=second.source_epoch + 1),
        replace(second, source_artifact_id=source.selection.source_artifact_id),
        replace(second, admission_id=source.selection.admission_id),
    ):
        with pytest.raises(PermissionError):
            replace(source, companions=((invalid, keys),)).prepare(db)
    for part in (frozenset(), source.evidence_ref_ids, frozenset({"unknown"})):
        with pytest.raises(PermissionError):
            replace(source, companions=((second, part),)).prepare(db)
    with pytest.raises(PermissionError):
        replace(source, companions=source.companions * 2).prepare(db)
    with pytest.raises(PersistenceIntegrityError):
        replace(
            source, companions=((second, frozenset({source.selection.evidence_ref_id})),)
        ).prepare(db)
