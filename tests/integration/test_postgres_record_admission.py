"""Reopen one admitted source without acquiring snapshot or publication authority."""

import re
from dataclasses import replace
from hashlib import sha256

import pytest
from psycopg import Connection

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_admission,
    record_append,
)
from dungeonmind.infrastructure.postgres.record_admission import (
    RecordAdmissionSelection,
    read_record_admission_if_active,
)
from tests.integration.test_postgres_record_append import _snapshot_seed, isolated
from tests.integration.test_postgres_record_source_view import mixed

__all__ = ["isolated", "mixed"]
pytestmark = pytest.mark.integration


def _selection(receipts):
    _, first, second = receipts
    return RecordAdmissionSelection(
        space_id=first.publication_receipt.space_id,
        revision_id=second.publication_receipt.published_revision_id,
        source_epoch=second.source_authority_epoch,
        admission_id=first.publication_receipt.publication_id,
        evidence_ref_id=first.bindings[0].evidence_ref_id,
        source_artifact_id=first.source_artifact_id,
        source_revision_id=first.source_revision_id,
        body_sha256=sha256("Harbor — 0".encode()).hexdigest(),
    )


def _read(db, selection, authorize=lambda *_: True):
    return read_record_admission_if_active(db, selection=selection, authorize=authorize)


def test_exact_admission_current_and_historical_without_snapshot(mixed, monkeypatch):
    db, space, _, receipts = mixed
    old, first, _ = receipts
    selection = _selection(receipts)
    execution = Connection.execute
    queries = []
    child = first.publication_receipt.published_revision_id
    headers = []

    def track_header(read):
        def record_header(conn, space_id, revision_id):
            if (space_id, revision_id) == (space, child):
                headers.append(revision_id)
            return read(conn, space_id, revision_id)

        return record_header

    def record(conn, query, *args, **kwargs):
        queries.append(str(query))
        return execution(conn, query, *args, **kwargs)

    def allow(conn, pin):
        assert pin == selection
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return True

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", record)
        patch.setattr(record_admission, "_header", track_header(record_admission._header))
        patch.setattr(record_append, "_header", track_header(record_append._header))
        assert _read(db, selection, allow) == first
        assert headers == [child]
        companions = [
            q for q in queries if "FROM dungeonmind.knowledge_native_source_admissions" in q
        ]
        assert len(companions) == 1 and "body_bytes" in companions[0]
        assert not any(
            re.search(r"\bgraph_payload\b(?! IS NOT NULL)|jsonb_agg", q, re.I) for q in queries
        )
    assert _read(db, replace(selection, revision_id=child)) == first
    assert _read(db, replace(selection, evidence_ref_id=first.bindings[1].evidence_ref_id)) == first
    assert _read(db, replace(selection, admission_id=old.admission_id)) is None
    repo = PostgresNativeSourceEvidenceRepository(db)
    with pytest.raises(PersistenceIntegrityError):
        repo.get_native_source_admission_receipt(space, selection.admission_id)


def test_snapshot_delegates_only_after_authorization(isolated):
    db, parent, _ = _snapshot_seed(isolated)
    pin = RecordAdmissionSelection(parent.space_id, parent.revision_id, 0, "a", "e", "s", "r", "h")
    assert _read(db, pin) is None
    with pytest.raises(PermissionError):
        _read(db, replace(pin, space_id="missing"), lambda *_: 1)


def test_rejects_future_foreign_and_substituted_proofs(mixed):
    db, _, _, receipts = mixed
    old, _, other = receipts
    pin = _selection(receipts)
    for changed in (
        dict(revision_id=old.published_revision_id),
        dict(space_id="other"),
        dict(admission_id="missing"),
        dict(evidence_ref_id=other.bindings[0].evidence_ref_id),
        dict(source_artifact_id=other.source_artifact_id),
        dict(source_revision_id=other.source_revision_id),
        dict(body_sha256="0" * 64),
    ):
        with pytest.raises(PersistenceIntegrityError):
            _read(db, replace(pin, **changed))


def test_withdrawal_invalidates_prior_epoch_and_refuses_current(mixed):
    db, space, _, receipts = mixed
    pin = _selection(receipts)
    epoch = PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=space,
        source_artifact_id=pin.source_artifact_id,
        source_revision_id=pin.source_revision_id,
    )
    with pytest.raises(PermissionError, match="authority changed"):
        _read(db, pin)
    with pytest.raises(PermissionError, match="unavailable"):
        _read(db, replace(pin, source_epoch=epoch))


@pytest.mark.parametrize("damage", ["bytes", "span", "interval"])
def test_damaged_admission_never_delegates(mixed, damage):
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
        assert _read(db, replace(pin, revision_id=earlier)) == receipts[1]
    with pytest.raises(PersistenceIntegrityError):
        _read(db, pin)
