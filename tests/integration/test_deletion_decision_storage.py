"""Storage-level exclusion under stale snapshots, including older receipt writers."""

from uuid import uuid4

import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

from dungeonmind.domain.canonical import canonical_sha256
from tests.integration.test_world_identity_claim import _insert, _key, _state

pytestmark = pytest.mark.integration


def _cancel(conn, operation, purge):
    proof = {
        "schema_version": "dm_deletion_cancellation_v1",
        "operation_id": str(operation),
        "purge_id": purge,
        "request_sha256": "a" * 64,
        "preview_sha256": "b" * 64,
    }
    conn.execute(
        """INSERT INTO dungeonmind.deletion_decision
            (operation_id,purge_id,cancellation,fingerprint) VALUES (%s,%s,%s,%s)""",
        (operation, purge, Jsonb(proof), canonical_sha256(proof)),
    )


def _legacy_commit(conn, operation, purge):
    key = _key("reserved")
    record = dict(space_key=key, target_key=key, target_kind="world",
                  receipt=dict(purge_id=purge))
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_deletion_receipts
            (operation_id,purge_id,space_key,target_kind,target_key,receipt,fingerprint)
            VALUES (%s,%s,%s,'world',%s,%s,%s)""",
        (operation, purge, key, key, Jsonb(record), "0" * 64),
    )


@pytest.mark.parametrize("cancel_first", [True, False])
@pytest.mark.parametrize("collision", ["operation", "purge", "both"])
def test_prior_snapshot_cannot_commit_the_opposite_decision(pg, cancel_first, collision):
    operation = uuid4()
    purge = "purge:" + "a" * 64
    first, second = (_cancel, _legacy_commit) if cancel_first else (_legacy_commit, _cancel)
    with pg.database.connect() as old, pg.database.connect() as fresh:
        old.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert not old.execute("SELECT FROM dungeonmind.deletion_decision").fetchall()
        old.execute("INSERT INTO dungeonmind.worlds VALUES ('must-rollback', now())")
        first(fresh, operation, purge)
        fresh.commit()
        with pytest.raises(errors.UniqueViolation, match="deletion_decision"):
            second(
                old,
                uuid4() if collision == "purge" else operation,
                "purge:" + "b" * 64 if collision == "operation" else purge,
            )
        old.rollback()
        assert not fresh.execute("SELECT FROM dungeonmind.worlds").fetchall()
        assert fresh.execute(
            "SELECT operation_id,purge_id,committed FROM dungeonmind.deletion_decision"
        ).fetchall() == [dict(operation_id=operation, purge_id=purge, committed=not cancel_first)]
        assert _state(fresh, "reserved")["retired"] == (not cancel_first)
        if cancel_first:
            fresh.execute("INSERT INTO dungeonmind.knowledge_spaces VALUES ('reserved', now())")


def test_proof_cannot_be_replaced_or_mistaken_for_success(pg):
    with pg.database.connect() as conn:
        _cancel(conn, uuid4(), "purge:" + "a" * 64)
        for statement in ("DELETE FROM", "UPDATE"):
            suffix = " SET committed=true" if statement == "UPDATE" else ""
            with pytest.raises(errors.RaiseException, match="append-only"), conn.transaction():
                conn.execute(f"{statement} dungeonmind.deletion_decision{suffix}")
        with pytest.raises(errors.CheckViolation), conn.transaction():
            conn.execute(
                """INSERT INTO dungeonmind.deletion_decision(operation_id,purge_id)
                   VALUES (gen_random_uuid(),'no-proof')"""
            )
        with (
            pytest.raises(errors.RaiseException, match="invalid deletion decision guard"),
            conn.transaction(),
        ):
            conn.execute(
                "ALTER FUNCTION dungeonmind.commit_deletion_decision() OWNER TO CURRENT_USER"
            )
            _legacy_commit(conn, uuid4(), "purge:" + "b" * 64)
        assert not conn.execute("SELECT FROM dungeonmind.knowledge_deletion_receipts").fetchall()


@pytest.mark.parametrize("receipt", [{}, {"purge_id": None}, {"purge_id": "wrong"}])
def test_lookup_mismatch_cannot_retire_world(pg, receipt):
    with pg.database.connect() as conn:
        with (
            pytest.raises(errors.CheckViolation, match="receipt_purge_identity"),
            conn.transaction(),
        ):
            _insert(conn, "reserved", True, receipt=receipt)
        assert not conn.execute("SELECT FROM dungeonmind.deletion_decision").fetchall()
        assert _state(conn, "reserved") == dict(live=False, retired=False, claim=None)
