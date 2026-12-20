"""Storage exclusion below the provider. Synthetic rows are not provider receipts."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from time import monotonic, sleep
from uuid import uuid4

import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

pytestmark = pytest.mark.integration


def _key(space):
    return sha256(space.encode()).hexdigest()


def _insert(conn, space, retire, **overrides):
    if not retire:
        conn.execute(
            "INSERT INTO dungeonmind.knowledge_spaces VALUES (%s, now()) ON CONFLICT DO NOTHING",
            (space,),
        )
        return
    key = _key(space)
    record = dict(space_key=key, target_key=key, target_kind="world",
                  receipt=dict(purge_id="test:" + key))
    record.update(overrides)
    conn.execute(
        """
        INSERT INTO dungeonmind.knowledge_deletion_receipts
            (operation_id,purge_id,space_key,target_kind,target_key,receipt,fingerprint)
        VALUES (%s,%s,%s,'world',%s,%s,%s)
        """,
        (uuid4(), "test:" + key, key, key, Jsonb(record), "0" * 64),
    )


def _state(conn, space):
    return conn.execute(
        """
        SELECT EXISTS (SELECT FROM dungeonmind.knowledge_spaces WHERE space_id=%s) AS live,
               EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts
                       WHERE space_key=%s AND target_kind='world') AS retired,
               (SELECT retired FROM dungeonmind.world_identity_claim
                WHERE space_key=%s AND NOT legacy) AS claim
        """,
        (space, _key(space), _key(space)),
    ).fetchone()


@pytest.mark.parametrize("retire", [False, True])
@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("repeatable", [False, True])
def test_competing_first_writers(pg, retire, rollback, repeatable):
    space = "reservation"
    connect = pg.database.connect
    with connect() as first, connect() as second, connect() as other, ThreadPoolExecutor(1) as pool:
        if repeatable:
            second.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        second.execute("SET LOCAL statement_timeout='8s'")
        assert _state(second, space) == dict(live=False, retired=False, claim=None)
        _insert(first, space, retire)
        queued = pool.submit(_insert, second, space, not retire)
        deadline = monotonic() + 4
        while not other.execute(
            "SELECT %s = ANY(pg_blocking_pids(%s)) AS waiting",
            (first.info.backend_pid, second.info.backend_pid),
        ).fetchone()["waiting"]:
            if queued.done():
                queued.result()
                pytest.fail("both writers proceeded")
            assert monotonic() < deadline
            sleep(0.01)
        other.execute("SET LOCAL statement_timeout='2s'")
        _insert(other, "sibling", False)
        other.commit()
        if rollback:
            first.rollback()
            queued.result()
            second.commit()
        else:
            first.commit()
            with pytest.raises(errors.UniqueViolation, match="world_identity_claim_pkey"):
                queued.result()
            second.rollback()
        retired = retire != rollback
        assert _state(other, space) == dict(live=not retired, retired=retired, claim=retired)
        assert _state(other, "sibling") == dict(live=True, retired=False, claim=False)


@pytest.mark.parametrize("retire", [False, True])
def test_prior_snapshot_cannot_reuse_a_committed_identity(pg, retire):
    with pg.database.connect() as old, pg.database.connect() as fresh:
        old.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert _state(old, "reserved")["claim"] is None
        _insert(fresh, "reserved", retire)
        fresh.commit()
        with pytest.raises(errors.UniqueViolation, match="world_identity_claim_pkey"):
            _insert(old, "reserved", not retire)
        old.rollback()
        assert _state(fresh, "reserved") == dict(live=not retire, retired=retire, claim=retire)


def test_identity_update_and_owner_stripped_restore_fail_closed(pg):
    with pg.database.connect() as conn:
        _insert(conn, "live", False)
        _insert(conn, "retired", True)
        with pytest.raises(errors.UniqueViolation), conn.transaction():
            conn.execute("UPDATE dungeonmind.knowledge_spaces SET space_id='retired'")
        assert _state(conn, "live") == dict(live=True, retired=False, claim=False)
        with (
            pytest.raises(errors.RaiseException, match="invalid space identity guard"),
            conn.transaction(),
        ):
            conn.execute("ALTER FUNCTION dungeonmind.claim_space_identity() OWNER TO CURRENT_USER")
            _insert(conn, "new", False)


@pytest.mark.parametrize("field", ["space_key", "target_kind", "target_key"])
def test_mismatched_receipt_cannot_retire_either_identity(pg, field):
    with pg.database.connect() as conn:
        value = "entity" if field == "target_kind" else _key("other")
        with pytest.raises(errors.RaiseException, match="identity drift"), conn.transaction():
            _insert(conn, "reserved", True, **{field: value})
        for space in ("reserved", "other"):
            assert _state(conn, space) == dict(live=False, retired=False, claim=None)
        row = conn.execute("SELECT 1 FROM dungeonmind.knowledge_deletion_receipts").fetchone()
        assert row is None


@pytest.mark.parametrize("retire", [False, True])
def test_legacy_writer_and_retirement_cannot_both_commit(pg, retire):
    def write(conn, retirement):
        if retirement:
            _insert(conn, "shared", True)
        else:
            conn.execute("INSERT INTO dungeonmind.worlds VALUES ('shared', now())")

    with pg.database.connect() as old, pg.database.connect() as fresh:
        old.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert _state(old, "shared")["claim"] is None
        write(fresh, retire)
        fresh.commit()
        with pytest.raises(errors.UniqueViolation, match="world_identity_claim_pkey"):
            write(old, not retire)
        old.rollback()
        assert _state(fresh, "shared")["retired"] == retire
        if not retire:
            # Both namespaces can be live. Removing only one cannot retire the other.
            _insert(fresh, "shared", False)
            fresh.execute("DELETE FROM dungeonmind.knowledge_spaces WHERE space_id='shared'")
            with pytest.raises(errors.UniqueViolation), fresh.transaction():
                _insert(fresh, "shared", True)
            fresh.execute("DELETE FROM dungeonmind.worlds WHERE world_id='shared'")
            _insert(fresh, "shared", True)
