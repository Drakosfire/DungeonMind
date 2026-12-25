"""Recover the outcome of an exact publication without reviving its source."""

from dataclasses import replace

import pytest
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _withdraw(db, receipt):
    return PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )


def test_withdrawn_person_and_link_at_later_head(admitted, monkeypatch):
    db, receipt, make = admitted
    parent = receipt.publication_receipt.published_revision_id
    person = replace(
        make("person", parent),
        expected_parent_header_sha256=receipt.publication_receipt.header_sha256,
    )
    first = person.prepare(db)
    person.dispatch(db, first)
    original = person.read(db, first)
    entity = next(row.durable_id for row in original.results if row.result_kind == "entity")
    link = make("link", original.published_revision_id, entity)
    second = link.prepare(db)
    link.dispatch(db, second)  # Lose the reply. The coordinator has no saved change receipt.
    with pytest.raises(PermissionError, match="still active"):
        person.read_withdrawn_commit(db, source_receipt=receipt)
    epoch = _withdraw(db, receipt)
    assert _withdraw(db, receipt) == epoch
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))

    checks = []

    def authorize(conn, item):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        assert (
            conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
            == "repeatable read"
        )
        checks.append((conn, item))
        return True

    scoped = replace(
        person, authorize=authorize, source=replace(person.source, authorize=authorize)
    )
    recovered = scoped.read_withdrawn_commit(db, source_receipt=receipt)
    altered = person.contribution.model_copy(deep=True)
    altered.items[1].value.value = "Different"
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        replace(person, contribution=altered).read_withdrawn_commit(db, source_receipt=receipt)
    assert recovered.publication == first
    assert recovered.result == original and recovered.withdrawal_epoch == epoch
    assert [entry[1] for entry in checks] == [person.contribution, person.source.request]
    assert checks[0][0] is checks[1][0]
    follow = link.read_withdrawn_commit(db, source_receipt=receipt)
    assert follow.publication == second and follow.withdrawal_epoch == epoch
    assert follow.result.published_revision_id == second.expected_published_revision_id
    assert len(follow.result.results) == 1
    assert follow.result.results[0].result_kind == "assertion"
    assert link.read_withdrawn_commit(db, source_receipt=receipt) == follow
    assert person.source.read(db, person.source_intent) is None
    for command, pin in [(person, first), (link, second)]:
        with pytest.raises(PermissionError, match="unavailable"):
            command.prepare(db)
        with pytest.raises(PermissionError, match="unavailable"):
            command.dispatch(db, pin)
        with pytest.raises(PermissionError, match="unavailable"):
            command.read(db, pin)


def test_no_publication_or_unverified_source_cannot_prove_commit(admitted):
    db, receipt, make = admitted
    command = make("never-sent", receipt.publication_receipt.published_revision_id)
    _withdraw(db, receipt)
    assert command.read_withdrawn_commit(db, source_receipt=receipt) is None
    unsent = replace(
        command.source,
        request=command.source.request.model_copy(update={"admission_id": "never-published"}),
    )
    missing = replace(command, source=unsent, source_intent=unsent.prepare(db))
    with pytest.raises(PersistenceIntegrityError, match="missing source publication"):
        missing.read_withdrawn_commit(db, source_receipt=receipt)
    for denied in (
        replace(command, authorize=lambda *_: False),
        replace(command, source=replace(command.source, authorize=lambda *_: False)),
    ):
        with pytest.raises(PermissionError, match="denied"):
            denied.read_withdrawn_commit(db, source_receipt=receipt)
    with pytest.raises(PersistenceIntegrityError, match="differs from journal"):
        command.read_withdrawn_commit(
            db, source_receipt=receipt.model_copy(update={"source_authority_epoch": 77})
        )
    with pytest.raises(PersistenceIntegrityError, match="parent header"):
        replace(command, expected_parent_header_sha256="0" * 64).read_withdrawn_commit(
            db, source_receipt=receipt
        )


@pytest.mark.parametrize("damage", ["source", "spans", "result", "epoch", "missing"])
def test_withdrawal_does_not_mask_corrupt_history(admitted, damage):
    db, receipt, make = admitted
    person = make("person", receipt.publication_receipt.published_revision_id)
    pin = person.prepare(db)
    person.dispatch(db, pin)
    original = person.read(db, pin)
    _withdraw(db, receipt)
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        if damage == "result":
            first, second = original.results[:2]
            assert first.result_kind == second.result_kind == "assertion"
            first.durable_id, second.durable_id = second.durable_id, first.durable_id
            data = original.model_dump(mode="json")
            conn.execute(
                """UPDATE dungeonmind.knowledge_prospective_publication_results
                   SET result_bindings=%s,record_fingerprint=%s""",
                (Jsonb(data["results"]), canonical_sha256(data)),
            )
        elif damage == "source":
            conn.execute("UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes='x'")
        elif damage == "spans":
            conn.execute("DELETE FROM dungeonmind.knowledge_native_source_spans")
        elif damage == "epoch":
            conn.execute(
                "UPDATE dungeonmind.knowledge_native_source_withdrawals "
                "SET source_authority_epoch=%s",
                (receipt.source_authority_epoch,),
            )
        else:
            conn.execute("DELETE FROM dungeonmind.knowledge_prospective_publication_results")
    with pytest.raises(PersistenceIntegrityError):
        person.read_withdrawn_commit(db, source_receipt=receipt)
