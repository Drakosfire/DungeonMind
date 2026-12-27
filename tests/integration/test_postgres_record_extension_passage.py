"""Resolve an authorized extension at one exact revision without the save request."""

from dataclasses import replace
from hashlib import sha256

import pytest
from psycopg import Connection

from dungeonmind.contracts.vnext.native_source import NativeSourceAdmissionReceiptV2
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_converted_passage import ConvertedPassage
from dungeonmind.infrastructure.postgres.record_extension_passage import (
    RecordExtensionLookup,
    RecordExtensionPassage,
    read_record_extension_passage,
)
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension import _change
from tests.integration.test_postgres_record_extension_view import _setup, extended

__all__ = ["extended", "isolated"]
pytestmark = pytest.mark.integration


def _lookup(extension):
    return RecordExtensionLookup(
        extension.space_id,
        extension.publication_receipt.published_revision_id,
        extension.source_authority_epoch,
        extension.extension_id,
        extension.bindings[0].evidence_ref_id,
        extension.source_artifact_id,
        extension.source_revision_id,
        sha256("Map — harbor".encode()).hexdigest(),
    )


def _read(db, pin):
    def permit(conn, selected):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return selected == pin

    return read_record_extension_passage(db, selection=pin, authorize=permit)


def test_exact_selection_and_legacy_routing(extended, monkeypatch):
    db, _, _, root, legacy, extension = extended
    pin = _lookup(extension)
    execute = Connection.execute
    root_id = root.publication_receipt.publication_id
    root_reads = []
    extension_receipt_reads = []
    retained_selection_reads = []

    def check(conn, query, *args, **kwargs):
        sql = " ".join(str(query).lower().split())
        assert "graph_payload" not in sql.replace("graph_payload_sha256", "").replace(
            "graph_payload is not null", ""
        )
        assert "jsonb_agg" not in sql
        params = args[0] if args else kwargs.get("params", ())
        if "graph_payload is not null as has_snapshot" in sql and params == (
            pin.space_id,
            pin.revision_id,
        ):
            retained_selection_reads.append(params)
        if (
            "from dungeonmind.knowledge_native_source_admissions a" in sql
            and root_id in (params or ())
            and ("body_bytes" in sql or "select a.*" in sql)
        ):
            root_reads.append(params)
        if (
            "from dungeonmind.knowledge_publication_receipts" in sql
            and len(params or ()) == 2
            and params[1] in (extension.extension_id, [extension.extension_id])
        ):
            extension_receipt_reads.append(params[1])
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", check)
    found = _read(db, pin)
    assert isinstance(found, RecordExtensionPassage)
    assert found.receipt == root and found.extension == extension
    assert found.intent.publication_id == pin.extension_id
    assert found.intent.expected_published_revision_id == pin.revision_id
    assert extension_receipt_reads == [extension.extension_id]
    if isinstance(root, NativeSourceAdmissionReceiptV2):
        assert root_reads == [(pin.space_id, root_id)]
        assert retained_selection_reads == [(pin.space_id, pin.revision_id)]
    if legacy:
        selection = replace(
            _lookup(legacy), revision_id=pin.revision_id, source_epoch=pin.source_epoch
        )
        old = _read(db, selection)
        assert isinstance(old, ConvertedPassage)
        assert old.receipt == root and old.extension == legacy
        with pytest.raises(PersistenceIntegrityError):
            _read(db, replace(pin, extension_id=legacy.extension_id))


def test_reject_wrong_history_identity_and_withdrawal(extended):
    db, repo, _, root, _, extension = extended
    pin = _lookup(extension)
    with pytest.raises(PermissionError):
        read_record_extension_passage(db, selection=pin, authorize=lambda *_: 1)
    for fields in (
        dict(revision_id=extension.publication_receipt.expected_parent_revision_id),
        dict(extension_id=root.publication_receipt.publication_id),
        dict(evidence_ref_id=root.bindings[0].evidence_ref_id),
        dict(source_artifact_id="other"),
        dict(source_revision_id="other"),
        dict(body_sha256="0" * 64),
    ):
        with pytest.raises(PersistenceIntegrityError):
            _read(db, replace(pin, **fields))
    for epoch in (True, pin.source_epoch - 1, pin.source_epoch + 1):
        with pytest.raises(PermissionError):
            _read(db, replace(pin, source_epoch=epoch))
    repo.withdraw_native_source(
        space_id=pin.space_id,
        source_artifact_id=pin.source_artifact_id,
        source_revision_id=pin.source_revision_id,
    )
    for epoch in (pin.source_epoch, repo.open_native_source_view(pin.space_id).epoch):
        with pytest.raises(PermissionError):
            _read(db, replace(pin, source_epoch=epoch))


@pytest.mark.parametrize("kind", ["converted", "record"])
def test_later_extension_cannot_substitute_its_receipt(isolated, kind):
    db, _, _, _, _, command = _setup(isolated, kind)
    first = command.prepare(db)
    command.dispatch(db, first)
    extension = command.read(db, first)
    pin = _lookup(extension)
    other = _change(command, "another", 8, 12)
    other.request.expected_parent_revision_id = pin.revision_id
    other.request.expected_source_authority_epoch = pin.source_epoch
    second = other.prepare(db)
    other.dispatch(db, second)
    later = _lookup(other.read(db, second))
    retained = replace(pin, source_epoch=later.source_epoch)
    assert _read(db, retained).intent == first
    current = replace(retained, revision_id=later.revision_id)
    assert _read(db, current).intent == first
    assert _read(db, later).intent == second
    with pytest.raises(PersistenceIntegrityError):
        _read(db, replace(current, extension_id=later.extension_id))
    with pytest.raises(PersistenceIntegrityError):
        _read(db, replace(later, revision_id=pin.revision_id))


@pytest.mark.parametrize("damage", ["original", "extension"])
def test_reverify_both_publications(extended, damage):
    db, _, _, root, _, extension = extended
    pin = _lookup(extension)
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        publication = (
            pin.extension_id if damage == "extension" else root.publication_receipt.publication_id
        )
        result = conn.execute(
            """UPDATE dungeonmind.knowledge_publication_receipts SET record_fingerprint=%s
               WHERE space_id=%s AND publication_id=%s""",
            ("a" * 64, pin.space_id, publication),
        )
        assert result.rowcount == 1
    with pytest.raises(PersistenceIntegrityError):
        _read(db, pin)


def test_changed_endpoint_returned_by_storage(extended, monkeypatch):
    db, _, _, _, _, extension = extended
    pin = _lookup(extension)
    execute = Connection.execute
    altered = []

    def corrupt(conn, query, *args, **kwargs):
        result = execute(conn, query, *args, **kwargs)
        if "AS opening" not in str(query):
            return result
        rows = result.fetchall()
        for row in rows:
            if row["record_id"] == pin.evidence_ref_id:
                row["body"]["evidence_role"] = "context"
                altered.append(row["record_id"])
        return rows

    # Record versions are immutable. Inject a corrupt read without disabling the database guard.
    monkeypatch.setattr(Connection, "execute", corrupt)
    with pytest.raises(PersistenceIntegrityError):
        _read(db, pin)
    assert altered == [pin.evidence_ref_id]
