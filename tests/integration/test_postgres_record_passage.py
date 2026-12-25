"""Dependent edits can use a selected passage without acquiring a source command."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256

import pytest

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_admission import (
    RecordAdmissionSelection,
    RecordAdmissionUse,
)
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_preparation import _read
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def passage(admitted):
    db, original, make = admitted
    prior = original.publication_receipt.published_revision_id
    request = _request(
        space_id=SPACE, admission_id="two-spans", parent_revision_id=prior, body="East West"
    )
    template = request.spans[0]
    request.spans = [
        template.model_copy(
            update={
                "client_ref": name,
                "start_byte": start,
                "end_byte": start + 4,
                "expected_slice_sha256": sha256(name.encode()).hexdigest(),
            }
        )
        for start, name in [(0, "East"), (5, "West")]
    ]
    source = replace(make("unused", prior).source, request=request)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    receipt = source.read(db, intent)
    first, selected = [b.evidence_ref_id for b in receipt.bindings]
    # An unrelated publication separates the reviewed parent from the admission.
    other = make("other", receipt.publication_receipt.published_revision_id)
    change = other.prepare(db)
    other.dispatch(db, change)
    parent = other.read(db, change).published_revision_id
    selection = RecordAdmissionSelection(
        SPACE,
        parent,
        receipt.source_authority_epoch,
        request.admission_id,
        selected,
        receipt.source_artifact_id,
        receipt.source_revision_id,
        request.expected_body_sha256,
    )
    command = replace(
        make("dependent", parent, ref=selected),
        source=RecordAdmissionUse(selection, lambda _, pin: pin == selection),
        source_intent=intent,
        expected_parent_header_sha256=change.header_sha256,
    )
    return db, receipt, command, first


def test_selected_passage_preparation_commit_and_concurrent_replay(passage, monkeypatch):
    from dungeonmind.infrastructure.postgres import vnext_knowledge
    from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand

    db, receipt, command, sibling = passage
    selected = command.source.selection.evidence_ref_id
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    monkeypatch.setattr(
        RecordSourceCommand, "_pinned_request", lambda *_: pytest.fail("source command")
    )
    read = _read(db, command, evidence_ref_ids={selected})
    assert read.parent.header_sha256 == command.expected_parent_header_sha256
    assert read.parent.revision_id != receipt.publication_receipt.published_revision_id
    assert [item.evidence_ref_id for item in read.dependencies.evidence] == [selected]
    for wrong in (set(), {sibling}, {selected, sibling}):
        with pytest.raises(PermissionError, match="selected passage"):
            _read(db, command, evidence_ref_ids=wrong)
    pin = command.prepare(db)
    assert command.read(db, pin) is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: command.dispatch(db, pin), range(2)))
    saved = command.read(db, pin)
    assert saved is not None and saved.published_revision_id == pin.expected_published_revision_id
    assert command.prepare(db) == pin
    assert command.read(db, pin) == saved
    with db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM dungeonmind.knowledge_head_events "
                "WHERE space_id=%s AND previous_revision_id=%s",
                (SPACE, read.parent.revision_id),
            ).fetchone()["n"]
            == 1
        )


def test_substitutions_denied_at_write_and_replay(passage, admitted):
    db, receipt, command, sibling = passage
    selection = command.source.selection
    parent = selection.revision_id
    _, _, make = admitted
    wrong = make("dependent", parent, ref=sibling)
    with pytest.raises(PermissionError, match="selected passage"):
        replace(command, contribution=wrong.contribution).prepare(db)
    pin = command.prepare(db)
    for altered in (
        replace(command, expected_parent_header_sha256=None),
        replace(command, expected_parent_header_sha256="f" * 64),
        replace(command, source_intent=replace(command.source_intent, command_sha256="e" * 64)),
        replace(command, source_intent=replace(command.source_intent, header_sha256="e" * 64)),
        replace(command, source_intent=replace(command.source_intent, publication_id="another")),
    ):
        with pytest.raises(PersistenceIntegrityError):
            altered.dispatch(db, pin)
    for change in (
        dict(revision_id=receipt.publication_receipt.published_revision_id),
        dict(body_sha256="b" * 64),
        dict(source_revision_id="another"),
        dict(space_id="other"),
        dict(source_epoch=True),
        dict(source_epoch=selection.source_epoch + 1),
    ):
        use = RecordAdmissionUse(replace(selection, **change), lambda *_: True)
        with pytest.raises((PersistenceIntegrityError, PermissionError)):
            replace(command, source=use).dispatch(db, pin)
    denied = replace(command, source=replace(command.source, authorize=lambda *_: 1))
    with pytest.raises(PermissionError, match="use denied"):
        denied.dispatch(db, pin)
    assert command.read(db, pin) is None
    command.dispatch(db, pin)
    with pytest.raises(PermissionError, match="use denied"):
        denied.read(db, pin)
    with pytest.raises(PermissionError, match="use denied"):
        denied.dispatch(db, pin)


@pytest.mark.parametrize("sent", [False, True])
def test_withdrawal_allows_only_separately_authorized_history(passage, sent):
    db, receipt, command, _ = passage
    pin = command.prepare(db)
    recovery = replace(
        command,
        source=replace(
            command.source,
            authorize=lambda *_: False,
            authorize_recovery=lambda *_: True,
        ),
    )
    with pytest.raises(PermissionError, match="still active"):
        recovery.read_withdrawn_commit(db, source_receipt=receipt)
    if sent:
        command.dispatch(db, pin)
        saved = command.read(db, pin)
    repo = PostgresNativeSourceEvidenceRepository(db)
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    head = repo.get_head(SPACE)
    with pytest.raises(PermissionError):
        command.dispatch(db, pin)
    with pytest.raises(PermissionError):
        command.read(db, pin)
    with pytest.raises(PermissionError):
        recovery.dispatch(db, pin)
    with pytest.raises(PermissionError, match="use denied"):
        command.read_withdrawn_commit(db, source_receipt=receipt)
    wrong = receipt.model_copy(update={"source_revision_id": "different"})
    with pytest.raises(PersistenceIntegrityError, match="journal"):
        recovery.read_withdrawn_commit(db, source_receipt=wrong)
    reconciled = recovery.read_withdrawn_commit(db, source_receipt=receipt)
    if sent:
        assert reconciled.publication == pin and reconciled.result == saved
        assert reconciled.withdrawal_epoch > receipt.source_authority_epoch
    else:
        assert reconciled is None
    assert repo.get_head(SPACE) == head
