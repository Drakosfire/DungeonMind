"""An original passage retains its own receipt on both sides of the first record edit."""

import re
from dataclasses import replace
from hashlib import sha256

import pytest
from psycopg import Connection

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_admission import RecordAdmissionSelection
from dungeonmind.infrastructure.postgres.record_converted_passage import read_converted_passage
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_source_view import mixed
from tests.unit.test_vnext_native_source_admission import BODY

__all__ = ["isolated", "mixed"]
pytestmark = pytest.mark.integration


def _selection(receipts):
    old, _, current = receipts
    return RecordAdmissionSelection(
        old.space_id,
        current.publication_receipt.published_revision_id,
        current.source_authority_epoch,
        old.admission_id,
        old.bindings[0].evidence_ref_id,
        old.source_artifact_id,
        old.source_revision_id,
        sha256(BODY.encode()).hexdigest(),
    )


def _read(db, pin, allow=lambda *_: True):
    return read_converted_passage(db, selection=pin, authorize=allow)


def test_original_admission_across_parent_versions(mixed, monkeypatch):
    db, _, _, receipts = mixed
    old, first, _ = receipts
    pin = _selection(receipts)
    execute = Connection.execute

    def inspect(conn, query, *args, **kwargs):
        assert not re.search(r"\bgraph_payload\b(?! IS NOT NULL)|jsonb_agg", str(query), re.I)
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", inspect)
    reviewed = _read(db, pin, lambda _, selected: selected == pin)
    assert reviewed.receipt == old
    assert reviewed.intent.evidence_ref_id == pin.evidence_ref_id
    assert reviewed.intent.parent_revision_id == pin.revision_id
    for revision in (old.published_revision_id, first.publication_receipt.published_revision_id):
        prior = _read(db, replace(pin, revision_id=revision))
        assert prior.receipt == old
        assert prior.intent.admission_sha256 == reviewed.intent.admission_sha256
        assert prior.intent.parent_envelope_sha256 != reviewed.intent.parent_envelope_sha256


def test_converted_mismatch_and_authority(mixed):
    db, space, _, receipts = mixed
    old, first, _ = receipts
    pin = _selection(receipts)
    with pytest.raises(PermissionError):
        _read(db, replace(pin, space_id="absent"), lambda *_: 1)
    for changes in (
        dict(admission_id="unknown"),
        dict(revision_id=old.publication_receipt.expected_parent_revision_id),
        dict(source_revision_id="other"),
        dict(source_artifact_id="other"),
        dict(evidence_ref_id=first.bindings[0].evidence_ref_id),
        dict(body_sha256="0" * 64),
        dict(admission_id=first.publication_receipt.publication_id),
    ):
        with pytest.raises(PersistenceIntegrityError):
            _read(db, replace(pin, **changes))
    with pytest.raises(PermissionError):
        _read(db, replace(pin, source_epoch=True))
    repo = PostgresNativeSourceEvidenceRepository(db)
    repo.withdraw_native_source(
        space_id=space,
        source_artifact_id=pin.source_artifact_id,
        source_revision_id=pin.source_revision_id,
    )
    with pytest.raises(PermissionError, match="authority changed"):
        _read(db, pin)
    with pytest.raises(PermissionError, match="withdrawn"):
        _read(db, replace(pin, source_epoch=repo.open_native_source_view(space).epoch))


@pytest.mark.parametrize("damage", ["bytes", "span", "interval"])
def test_damaged_original_passage_cannot_authorize_use(mixed, damage):
    db, space, _, receipts = mixed
    pin = _selection(receipts)
    with db.transaction() as conn:
        if damage == "bytes":
            result = conn.execute(
                """UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes='bad'
                   WHERE space_id=%s AND admission_id=%s""",
                (space, pin.admission_id),
            )
        elif damage == "span":
            result = conn.execute(
                """DELETE FROM dungeonmind.knowledge_native_source_spans
                   WHERE space_id=%s AND evidence_ref_id=%s""",
                (space, pin.evidence_ref_id),
            )
        else:
            # Simulate a later close in the owned throwaway fixture only.
            assert conn.info.dbname.startswith("append_")
            table = "ALTER TABLE dungeonmind.knowledge_record_versions"
            conn.execute(table + " DISABLE TRIGGER check_record_import")
            result = conn.execute(
                """UPDATE dungeonmind.knowledge_record_versions
                   SET end_at=(SELECT event_id FROM dungeonmind.knowledge_head_events
                               WHERE space_id=%s AND target_revision_id=%s)
                   WHERE space_id=%s AND kind='evidence' AND record_id=%s""",
                (space, pin.revision_id, space, pin.evidence_ref_id),
            )
            conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
            conn.execute(table + " ENABLE TRIGGER check_record_import")
        assert result.rowcount == 1
    if damage == "interval":
        earlier = receipts[1].publication_receipt.published_revision_id
        assert _read(db, replace(pin, revision_id=earlier)).receipt == receipts[0]
    with pytest.raises(PersistenceIntegrityError):
        _read(db, pin)
