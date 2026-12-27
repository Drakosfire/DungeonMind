"""Exact support from several publications of the same saved document."""

from dataclasses import replace

import pytest

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_admission, vnext_knowledge
from dungeonmind.infrastructure.postgres.record_document import RecordDocumentUse
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension_dependent import selected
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
    from hashlib import sha256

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
