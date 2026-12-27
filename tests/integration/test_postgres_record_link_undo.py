"""A connection can retract only its own exclusive support."""

from dataclasses import replace
from functools import partial

import pytest

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_source, vnext_knowledge
from dungeonmind.infrastructure.postgres.record_link_undo import (
    RecordLinkChanged,
    withdraw_record_link,
)
from dungeonmind.infrastructure.postgres.record_object import (
    RecordRelationshipSelection,
    read_admitted_record_relationship,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _projection
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def edge(admitted):
    db, receipt, make = admitted
    original = make("person", receipt.publication_receipt.published_revision_id)
    person = _publish(db, original)
    subject = next(row.durable_id for row in person.results if row.client_op_id == "entity-op")
    source = RecordSourceCommand(
        _request(
            space_id=SPACE,
            admission_id="edge-evidence",
            parent_revision_id=person.published_revision_id,
            body="Reports to Alice",
        ),
        original.domain_contract,
        original.semantic_profile,
        lambda *_: True,
    )
    pin = source.prepare(db)
    source.dispatch(db, pin)
    link_receipt = source.read(db, pin)
    ref = link_receipt.bindings[0].evidence_ref_id
    link = replace(
        make("link", pin.expected_published_revision_id, subject, ref=ref),
        source=source,
        source_intent=pin,
    )
    intent = link.prepare(db)
    link.dispatch(db, intent)
    saved = link.read(db, intent)
    key = RecordRelationshipSelection(
        intent, saved.results[0].durable_id, subject, "lab:reports_to", "ent:alice"
    )

    def allow(conn, selected, scope):
        return key == selected and scope.space_id == SPACE

    read = partial(
        read_admitted_record_relationship,
        db,
        selection=key,
        request=_projection(),
        source=source,
        source_intent=pin,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        authorize=allow,
    )

    def undo(**changes):
        current = read()
        return withdraw_record_link(
            db,
            **(
                read.keywords
                | dict(
                    request=_projection(revision_id=current.current_revision_id),
                    expected_epoch=current.source_epoch,
                )
                | changes
            ),
        )

    return link, link_receipt, read, undo


def test_later_head_and_lost_reply_recover_one_epoch(admitted, edge, monkeypatch):
    db, receipt, make = admitted
    command, source, read, undo = edge
    before = read()
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    another = make("other", before.current_revision_id)
    saved = _publish(db, another)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        undo(request=_projection(revision_id=before.current_revision_id))
    current = read()
    assert current.current_revision_id == saved.published_revision_id
    source_preparations = []
    build = record_source.build_native_source_write_parts

    def observe(*, request):
        source_preparations.append(request.admission_id)
        return build(request=request)

    with monkeypatch.context() as scoped:
        scoped.setattr(record_source, "build_native_source_write_parts", observe)
        epoch = withdraw_record_link(
            db,
            **(
                read.keywords
                | dict(
                    request=_projection(revision_id=current.current_revision_id),
                    expected_epoch=current.source_epoch,
                )
            ),
        )
    assert source_preparations == [command.source_intent.publication_id]
    assert epoch == current.source_epoch + 1
    assert command.source.read(db, command.source_intent) is None
    assert another.source.read(db, another.source_intent) == receipt
    for _ in range(2):
        recovered = command.read_withdrawn_commit(db, source_receipt=source)
        assert recovered.withdrawal_epoch == epoch
        assert recovered.result.published_revision_id == before.child_revision_id
    assert another.read(db, another.prepare(db)) == saved


def test_cannot_withdraw_shared_evidence(admitted, edge):
    db, _, make = admitted
    command, source, read, undo = edge
    initial = read()
    other = replace(
        make("other", initial.current_revision_id, ref=source.bindings[0].evidence_ref_id),
        source=command.source,
        source_intent=command.source_intent,
    )
    _publish(db, other)
    with pytest.raises(RecordLinkChanged, match="exclusive"):
        undo()
    assert read().source_epoch == initial.source_epoch


def test_denial_at_commit_rolls_back_epoch_and_withdrawal(edge):
    _, _, read, undo = edge
    before = read()
    seen = []

    def revoke(conn, selected, scope):
        seen.append(
            conn.execute(
                "SELECT epoch FROM dungeonmind.knowledge_native_source_authority"
            ).fetchone()["epoch"]
        )
        return len(seen) == 1

    with pytest.raises(PermissionError):
        undo(authorize=revoke)
    assert seen == [before.source_epoch, before.source_epoch + 1]
    assert read() == before


def test_mismatched_epoch_direction_or_source_fails_closed(edge):
    command, _, read, undo = edge
    initial = read()
    with pytest.raises(RecordLinkChanged):
        undo(expected_epoch=initial.source_epoch - 1)
    key = read.keywords["selection"]
    with pytest.raises(PersistenceIntegrityError):
        undo(
            selection=replace(key, source_id=key.target_id, target_id=key.source_id),
            authorize=lambda *_: True,
        )
    with pytest.raises(PermissionError):
        undo(source=replace(command.source, authorize=lambda *_: False))
    assert read() == initial


def test_concurrent_undo_only_increments_once_and_loser_can_reconcile(admitted, edge):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    db, _, _ = admitted
    command, source, read, _ = edge
    initial = read()
    ready = Barrier(2)

    def run(_):
        ready.wait(timeout=10)
        try:
            epoch = withdraw_record_link(
                db,
                **(
                    read.keywords
                    | dict(
                        request=_projection(revision_id=initial.current_revision_id),
                        expected_epoch=initial.source_epoch,
                    )
                ),
            )
            return "changed", epoch
        except PermissionError:
            historical = command.read_withdrawn_commit(db, source_receipt=source)
            return "recovered", historical.withdrawal_epoch

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, range(2))) == [
            ("changed", initial.source_epoch + 1),
            ("recovered", initial.source_epoch + 1),
        ]
