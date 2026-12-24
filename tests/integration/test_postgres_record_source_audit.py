"""A protected source is verified from storage even after all client context is gone."""

from datetime import timedelta, timezone

import pytest

from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_import import import_record_history
from dungeonmind.infrastructure.postgres.vnext_deletion import _source_proofs
from tests.integration.test_postgres_record_append import isolated, seed
from tests.integration.test_postgres_record_source import _operation
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["isolated", "seed"]
pytestmark = pytest.mark.integration


def _audit(db, space, *, lock=False):
    with db.transaction() as conn:
        if not lock:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return _source_proofs(conn, space, lock=lock)


def test_mixed_source_proofs_survive_withdrawal_and_fresh_connections(seed):
    db, parent, pins = seed
    repo = PostgresNativeSourceEvidenceRepository(db)
    space = parent.space_id
    old = publish_native_text_source_evidence(
        repository=repo,
        request=_request(space_id=space, parent_revision_id=parent.revision_id),
        **pins,
    )
    import_record_history(db, space_id=space, expected_head_revision_id=old.published_revision_id)
    prior = repo.get_revision(space, old.published_revision_id)
    command = _operation(prior.revision, pins)
    req = command.request
    req.created_at = req.created_at.astimezone(timezone(timedelta(hours=-7)))
    req.foreign_refs = ["other:one", "other:two"]
    pin = command.prepare(db)
    command.dispatch(db, pin)
    receipt = command.read(db, pin)
    expected = {old.published_revision_id, receipt.publication_receipt.published_revision_id}
    assert _audit(db, space) == expected
    assert _audit(db, space, lock=True) == expected
    assert _audit(db, "space:other") == set()
    repo.withdraw_native_source(
        space_id=space,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    assert command.read(db, pin) is None
    assert _audit(db, space) == expected


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM dungeonmind.knowledge_native_source_spans",
        "UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes='wrong'",
        "UPDATE dungeonmind.knowledge_native_source_admissions SET span_proofs='[]'",
        "UPDATE dungeonmind.knowledge_native_source_authority SET epoch=0",
        "DELETE FROM dungeonmind.knowledge_record_versions WHERE kind='evidence'",
        "UPDATE dungeonmind.knowledge_publication_receipts SET record_fingerprint=repeat('0',64)",
    ],
)
def test_corruption_fails_the_protection_audit(seed, statement):
    db, parent, pins = seed
    command = _operation(parent, pins)
    command.dispatch(db, command.prepare(db))
    with db.transaction() as conn:
        assert conn.execute(statement).rowcount
    with pytest.raises(PersistenceIntegrityError):
        _audit(db, parent.space_id)


def test_removing_the_entire_admission_cannot_hide_a_source_introduction(seed):
    db, parent, pins = seed
    command = _operation(parent, pins)
    command.dispatch(db, command.prepare(db))
    with db.transaction() as conn:
        conn.execute("DELETE FROM dungeonmind.knowledge_native_span_terms")
        conn.execute("DELETE FROM dungeonmind.knowledge_native_source_spans")
        conn.execute("DELETE FROM dungeonmind.knowledge_native_source_admissions")
    with pytest.raises(PersistenceIntegrityError, match="source introduction"):
        _audit(db, parent.space_id)


def test_resealed_origin_must_still_match_the_historical_command(seed):
    db, parent, pins = seed
    command = _operation(parent, pins)
    command.dispatch(db, command.prepare(db))
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM dungeonmind.knowledge_native_source_admissions"
        ).fetchone()
        receipt = dict(row["receipt_payload"], origin=None)
        digest = canonical_sha256(
            {
                "artifact": row["source_artifact"],
                "revision": row["source_revision"],
                "body_sha256": row["source_revision"]["content_sha256"],
                "proofs": row["span_proofs"],
                "origin": None,
                "receipt": receipt,
            }
        )
        assert (
            conn.execute(
                """UPDATE dungeonmind.knowledge_native_source_admissions
               SET origin=NULL,receipt_payload=jsonb_set(receipt_payload,'{origin}','null'),
                   record_fingerprint=%s""",
                (digest,),
            ).rowcount
            == 1
        )
    with pytest.raises(PersistenceIntegrityError, match="source publication request mismatch"):
        _audit(db, parent.space_id)
