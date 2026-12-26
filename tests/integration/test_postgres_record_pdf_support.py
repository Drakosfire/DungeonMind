"""Reviewed region support, alone or with converted and new text admissions."""

from dataclasses import replace
from hashlib import sha256

import pytest

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import vnext_knowledge
from dungeonmind.infrastructure.postgres.record_append import _header
from dungeonmind.infrastructure.postgres.record_pdf_region import register_record_pdf_region
from dungeonmind.infrastructure.postgres.record_pdf_support import PdfSupportSelection, RecordPdfUse
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension_dependent import selected
from tests.integration.test_postgres_record_pdf_region import _args, _head
from tests.integration.test_postgres_record_preparation import _read
from tests.integration.test_postgres_record_source import _counts, _operation
from tests.integration.test_postgres_vnext_pdf_deletion import _upload
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["isolated", "selected"]
pytestmark = pytest.mark.integration


def _review(selected, mixed=True):
    db, repo, root, edit = selected
    _, _, revision = _upload(repo)
    registration = register_record_pdf_region(db, **_args(db, revision))
    if mixed:
        with db.transaction() as conn:
            parent, _ = _header(conn, SPACE, registration.revision_id)
        other = _operation(
            parent,
            dict(domain_contract=edit.domain_contract, semantic_profile=edit.semantic_profile),
            key="fixture:extraction",
            body="Harbor region",
        )
        intent = other.prepare(db)
        other.dispatch(db, intent)
        second = other.read(db, intent)
    head = _head(db)
    rid = head.revision_id
    seed = root.bindings[0].evidence_ref_id
    passage = replace(
        edit.source.selection._root(root.publication_receipt.publication_id, seed),
        revision_id=rid,
        source_epoch=head.source_epoch,
    )
    passages = ()
    if mixed:
        companion = replace(
            passage,
            admission_id=second.publication_receipt.publication_id,
            evidence_ref_id=second.bindings[0].evidence_ref_id,
            source_artifact_id=second.source_artifact_id,
            source_revision_id=second.source_revision_id,
            body_sha256=sha256(b"Harbor region").hexdigest(),
        )
        passages = (passage, companion)
    pin = PdfSupportSelection(
        SPACE,
        rid,
        head.source_epoch,
        (registration.evidence.source_locator,),
        passages,
    )
    keys = {registration.evidence.evidence_ref_id}
    if mixed:
        keys.update(item.evidence_ref_id for item in passages)
    source = RecordPdfUse(pin, lambda _, value: value == pin)
    contribution = edit.contribution.model_copy(deep=True)
    contribution.items[1].metadata.evidence_ref_ids = sorted(keys)
    command = replace(
        edit,
        contribution=contribution,
        source=source,
        source_intent=source.prepare(db),
        publication=replace(edit.publication, expected_parent_revision_id=rid),
        expected_parent_header_sha256=None,
    )
    return command, revision, keys


@pytest.mark.parametrize("mixed", [True, False])
def test_exact_support_and_recovery(selected, mixed, monkeypatch):
    db, repo, root, _ = selected
    command, revision, keys = _review(selected, mixed)
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    dependencies = _read(db, command, evidence_ref_ids=keys).dependencies
    assert {e.evidence_ref_id for e in dependencies.evidence} == keys
    with pytest.raises(PersistenceIntegrityError):
        _read(db, command, evidence_ref_ids=set())
    prepared = command.prepare(db)
    before = _counts(db)
    with pytest.raises(PermissionError):
        replace(command, source=replace(command.source, authorize=lambda *_: False)).dispatch(
            db, prepared
        )
    for name in ("selection_sha256", "evidence_sha256", "parent_envelope_sha256"):
        forged = replace(command.source_intent, **{name: "f" * 64})
        with pytest.raises(PersistenceIntegrityError):
            replace(command, source_intent=forged).dispatch(db, prepared)
    assert _counts(db) == before
    command.dispatch(db, prepared)
    result = command.read(db, prepared)
    assert result.published_revision_id == prepared.expected_published_revision_id
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        conn.execute("UPDATE dungeonmind.knowledge_native_source_authority SET epoch=epoch+1")
    command.dispatch(db, prepared)
    assert command.read(db, prepared) == result
    assert _counts(db)["events"] == before["events"] + 1
    target = root if mixed else revision
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=target.source_artifact_id,
        source_revision_id=target.source_revision_id,
    )
    with pytest.raises(PermissionError):
        command.read(db, prepared)
    with pytest.raises(PermissionError):
        command.dispatch(db, prepared)


def test_unregistered_region_and_substituted_text_denied(selected):
    from dungeonmind.contracts.vnext.pdf_region import NativePdfRegionV1

    db, repo, _, _ = selected
    command, revision, _ = _review(selected)
    pin = command.source.selection
    region = NativePdfRegionV1.model_validate_json(pin.locators[0])
    region.right = 0.5
    for forged in (
        replace(pin, locators=(region.model_dump_json(),)),
        replace(pin, locators=pin.locators * 2),
        replace(pin, passages=(replace(pin.passages[0], body_sha256="0" * 64),)),
    ):
        with pytest.raises(PersistenceIntegrityError):
            RecordPdfUse(forged, lambda *_: True).prepare(db)
    prepared = command.prepare(db)
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=revision.source_artifact_id,
        source_revision_id=revision.source_revision_id,
    )
    before = _counts(db)
    with pytest.raises(PermissionError):
        command.dispatch(db, prepared)
    assert _counts(db) == before
