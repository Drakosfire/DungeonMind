"""Authorized operation lookup keeps the exact receipt type across conversion."""

from dataclasses import replace

import pytest

from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceiptV2
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_allocation as adapter
from dungeonmind.infrastructure.postgres import vnext_knowledge
from dungeonmind.infrastructure.postgres.record_conversion import restore_snapshot_history
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_converted_result import _read as converted_read
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_search_publication import converted
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "converted", "isolated"]
pytestmark = pytest.mark.integration


def _read(db, pin, authorize=lambda *_: True):
    return adapter.read_record_allocation_if_active(db, selection=pin, authorize=authorize)


def _selection(result):
    entity = next(row for row in result.results if row.result_kind == "entity")
    return adapter.RecordAllocationSelection(
        SPACE,
        result.published_revision_id,
        result.publication_id,
        entity.client_op_id,
        entity.durable_id,
    )


def test_converted_and_snapshot_keep_original_receipt(converted):
    db, result = converted
    pin = _selection(result)
    original = converted_read(db, result)
    found = _read(db, pin).publication
    assert found.publication_receipt == original.publication_receipt
    assert found.prospective_result == original.prospective_result
    assert _read(db, replace(pin, entity_id=None)).publication == found
    restore_snapshot_history(db, space_id=SPACE, expected_head_revision_id=pin.revision_id)
    assert _read(db, pin) is None


def test_native_recovery_then_exact_correspondence_after_later_edit(admitted, monkeypatch):
    db, source, make = admitted
    parent = source.publication_receipt.published_revision_id
    request = adapter.RecordAllocationSelection(SPACE, parent, "person", "entity-op")
    assert _read(db, request).publication is None
    with pytest.raises(PersistenceIntegrityError, match="missing publication"):
        _read(db, replace(request, entity_id="selected"))
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    command = make("person", parent)
    intent = command.prepare(db)
    saved = _publish(db, command)
    later = _publish(db, make("later", saved.published_revision_id))
    pin = _selection(saved)
    assert pin == replace(request, revision_id=saved.published_revision_id, entity_id=pin.entity_id)
    with pytest.raises(PersistenceIntegrityError, match="after selected"):
        _read(db, request)
    recovered = _read(db, replace(pin, entity_id=None)).publication
    assert recovered.prospective_result == saved
    receipt = recovered.publication_receipt
    assert isinstance(receipt, KnowledgePublicationReceiptV2)
    assert receipt.command_sha256 == intent.command_sha256
    assert receipt.header_sha256 == intent.header_sha256
    assert receipt.published_revision_id == saved.published_revision_id
    assert _read(db, replace(pin, revision_id=later.published_revision_id)).publication == recovered
    for wrong in (
        replace(pin, client_op_id="Scout", entity_id=None),
        replace(pin, client_op_id="wrong"),
        replace(pin, entity_id=_selection(later).entity_id),
        replace(pin, revision_id=later.published_revision_id, publication_id="later"),
    ):
        with pytest.raises(PersistenceIntegrityError, match="does not bind"):
            _read(db, wrong)


def test_authorize_exact_pin_before_access(admitted):
    db, _, _ = admitted
    pin = adapter.RecordAllocationSelection("unknown", "revision", "publication", "entity-op")

    def deny(conn, selection):
        assert selection == pin
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        assert (
            conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
            == "repeatable read"
        )
        return 1

    with pytest.raises(PermissionError):
        _read(db, pin, deny)


def test_damaged_result_never_looks_absent(admitted, monkeypatch):
    db, source, make = admitted
    parent = source.publication_receipt.published_revision_id
    result = _publish(db, make("person", parent))
    pin = replace(_selection(result), entity_id=None)
    with monkeypatch.context() as patch:
        patch.setattr(adapter, "_checked_allocation", lambda *_: None)
        with pytest.raises(PersistenceIntegrityError, match="orphaned"):
            _read(db, pin)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_prospective_publication_results "
            "SET record_fingerprint=%s "
            "WHERE space_id=%s AND publication_id=%s",
            ("0" * 64, SPACE, pin.publication_id),
        )
    with pytest.raises(PersistenceIntegrityError, match="fingerprint"):
        _read(db, pin)
    with pytest.raises(PersistenceIntegrityError, match="missing search publication companion"):
        _read(db, replace(pin, publication_id=source.publication_receipt.publication_id))
