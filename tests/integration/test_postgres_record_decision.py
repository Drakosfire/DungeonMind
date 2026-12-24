"""Verify independent checkpoint ledger evidence inside rollback-only transactions."""

import pytest
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.record_checkpoint import deletion_checkpoint
from dungeonmind.domain.canonical import canonical_sha256, sha256_text
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_checkpoint import _verify_checkpoint_decision
from dungeonmind.infrastructure.postgres.vnext_deletion import _proof as cancellation
from dungeonmind.infrastructure.postgres.vnext_deletion import _read_receipt
from tests.integration.test_postgres_record_append import isolated
from tests.unit.test_vnext_record_checkpoint import _add, _prepare, _proof

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def checkpoint():
    parent, graph, ids = _add()
    args = _prepare(parent, graph, "entity", ids["entity"])
    child = deletion_checkpoint(**args).revision
    return args["request"], _proof(args, child)


def _insert(conn, proof, damage=None, *, checkpoint=False):
    receipt = proof["receipt"].model_dump(mode="json")
    record = dict(
        receipt=receipt,
        space_key=sha256_text(proof["child"].space_id),
        target_kind=proof["target_kind"],
        target_key=proof["target_key"],
        allocation_key=None,
        artifact_key=None,
    )
    if damage == "child":
        receipt["result_revision_id"] = proof["parent"].revision_id
    if damage == "preview":
        receipt["preview_sha256"] = "f" * 64
    if damage == "target":
        record["target_key"] = "a" * 64
    if damage == "auxiliary":
        record["artifact_key"] = "1" * 64
    if damage == "scope":
        record["space_key"] = sha256_text("another")
    if damage == "format":
        receipt.pop("counts")
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_deletion_receipts
           (operation_id,purge_id,space_key,target_kind,target_key,allocation_key,artifact_key,
            receipt,fingerprint,checkpoint_parent_revision_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            proof["operation_id"],
            receipt["purge_id"],
            record["space_key"],
            record["target_kind"],
            record["target_key"],
            record["allocation_key"],
            record["artifact_key"],
            Jsonb(record),
            "0" * 64 if damage == "fingerprint" else canonical_sha256(record),
            proof["parent"].revision_id if checkpoint else None,
        ),
    )


def test_legacy_receipt_can_replay_but_cannot_prove_checkpoint_parent(isolated, checkpoint):
    request, proof = checkpoint
    parent, child, saved = proof["parent"], proof["child"], proof["receipt"]
    with isolated.connect() as conn, conn.transaction(force_rollback=True):
        with pytest.raises(PersistenceIntegrityError, match="checkpoint decision"):
            _verify_checkpoint_decision(conn, parent, child)
        _insert(conn, proof)
        with pytest.raises(PersistenceIntegrityError, match="decision parent"):
            _verify_checkpoint_decision(conn, parent, child)
        recovered = _read_receipt(conn, request, saved.preview_sha256, saved.purge_id)
        assert recovered == saved.model_dump(mode="json")
        conn.execute(
            """ALTER TABLE dungeonmind.deletion_decision
               DISABLE TRIGGER protect_deletion_decision"""
        )
        with pytest.raises(PersistenceIntegrityError, match="guards unavailable"):
            _verify_checkpoint_decision(conn, parent, child)
    with isolated.transaction() as conn:
        assert _read_receipt(conn, request, saved.preview_sha256, saved.purge_id) is None


@pytest.mark.parametrize(
    ("damage", "error"),
    [
        ("child", "checkpoint link"),
        ("preview", "checkpoint link"),
        ("target", "checkpoint link"),
        ("auxiliary", "checkpoint decision"),
        ("scope", "checkpoint decision"),
        ("format", "invalid checkpoint receipt"),
        ("fingerprint", "receipt integrity"),
    ],
)
def test_resealed_or_corrupt_receipt_cannot_authenticate_checkpoint(
    isolated, checkpoint, damage, error
):
    _, proof = checkpoint
    with isolated.connect() as conn, conn.transaction(force_rollback=True):
        _insert(conn, proof, damage)
        with pytest.raises(PersistenceIntegrityError, match=error):
            _verify_checkpoint_decision(conn, proof["parent"], proof["child"])


def test_cancellation_and_missing_receipt_never_authenticate_a_checkpoint(isolated, checkpoint):
    request, proof = checkpoint
    receipt = proof["receipt"]
    cancelled = cancellation(request, receipt.purge_id, receipt.preview_sha256)
    with isolated.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute(
            """INSERT INTO dungeonmind.deletion_decision
               (operation_id,purge_id,cancellation,fingerprint) VALUES (%s,%s,%s,%s)""",
            (request.operation_id, receipt.purge_id, Jsonb(cancelled), canonical_sha256(cancelled)),
        )
        with pytest.raises(PersistenceIntegrityError, match="checkpoint decision"):
            _verify_checkpoint_decision(conn, proof["parent"], proof["child"])
    with isolated.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute(
            """INSERT INTO dungeonmind.deletion_decision
               (operation_id,purge_id,committed) VALUES (%s,%s,true)""",
            (request.operation_id, receipt.purge_id),
        )
        with pytest.raises(PersistenceIntegrityError, match="identity drift"):
            _verify_checkpoint_decision(conn, proof["parent"], proof["child"])
