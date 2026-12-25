"""Offline operator command for one pinned native graph history.

Read private target pins from stdin. The normal application DSN is never selected.
See Docs/Runbooks/RUNBOOK-relational-history-rehearsal.md before running.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import asdict
from typing import Any

from psycopg import Connection
from psycopg.conninfo import conninfo_to_dict
from psycopg.errors import CheckViolation

from dungeonmind.infrastructure.postgres.database import PostgresDatabase
from dungeonmind.infrastructure.postgres.record_conversion import (
    _convert,
    _lock_storage,
    _restore,
    history_storage,
)
from dungeonmind.infrastructure.postgres.record_conversion_audit import (
    ConversionAudit,
    _audit,
    audit_record_conversion,
)
from dungeonmind.infrastructure.postgres.record_import import import_record_history

_USAGE = "record_history.py {status|stage|verify|convert|restore} < private-pins.json"
_TARGET = {"database", "system_identifier", "database_oid", "space_id", "expected_head_revision_id"}


class _Refused(Exception):
    """A fixed, safe diagnostic. Never pass server messages or input values."""


class _OfflineDatabase(PostgresDatabase):
    def __init__(self, pins: dict[str, str]) -> None:
        dsn = os.environ.get("DUNGEONMIND_OFFLINE_DATABASE_URL")
        if not dsn:
            raise _Refused("missing_offline_database")
        if conninfo_to_dict(dsn).get("dbname") != pins["database"]:
            raise _Refused("database_mismatch")
        super().__init__(dsn)
        self.pins = pins

    def connect(self) -> Connection[Any]:
        conn = super().connect()
        try:
            with conn.transaction():
                row = conn.execute(
                    """SELECT d.datname AS database, d.oid::text AS database_oid,
                              c.system_identifier::text AS system_identifier
                       FROM pg_catalog.pg_database d CROSS JOIN pg_catalog.pg_control_system() c
                       WHERE d.datname=pg_catalog.current_database()"""
                ).fetchone()
                if not row or any(row[k] != self.pins[k] for k in row):
                    raise _Refused("database_mismatch")
                # Never accept a partial view of history, including during staging.
                conn.execute("SET row_security = off")
            return conn
        except BaseException:
            conn.close()
            raise


def _unique(pairs: list[tuple[str, str]]) -> dict[str, str]:
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError
    return result


def _read_pins(action: str) -> dict[str, str]:
    value = json.load(sys.stdin, object_pairs_hook=_unique)
    required = _TARGET.copy()
    if action in {"verify", "convert", "restore"}:
        required.add("history_sha256")
    if action == "verify":
        required.add("storage")
    if (
        not isinstance(value, dict)
        or set(value) != required
        or not all(isinstance(v, str) and v.strip() and "\x00" not in v for v in value.values())
        or ("history_sha256" in value and not re.fullmatch("[a-f0-9]{64}", value["history_sha256"]))
        or ("storage" in value and value["storage"] not in {"snapshots", "records"})
    ):
        raise ValueError
    return value


def _check(audit: ConversionAudit, storage: str, expected: str) -> None:
    if audit.storage != storage:
        raise _Refused("unexpected_storage")
    if audit.history_sha256 != expected:
        raise _Refused("history_mismatch")


def _transition(
    db: _OfflineDatabase, pin: dict[str, str], *, restoring: bool, expected: str
) -> ConversionAudit:
    source, target = ("records", "snapshots") if restoring else ("snapshots", "records")
    space, head = pin["space_id"], pin["expected_head_revision_id"]
    with db.transaction() as conn:
        # Match the transition functions. Take the space lock first so
        # subsequent reads see the winner if publication was in flight.
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        if _lock_storage(conn, space, head) != restoring:
            raise _Refused("unexpected_storage")
        before = _audit(conn, space, head)
        _check(before, source, expected)
        action = _restore if restoring else _convert
        report = action(conn, space_id=space, expected_head_revision_id=head)
        after = _audit(conn, space, head)
        _check(after, target, expected)
        if before.history != report or after.history != report:
            raise _Refused("history_mismatch")
    return after


def _execute(action: str, inputs: dict[str, str]) -> dict[str, Any]:
    db = _OfflineDatabase(inputs)
    pin = {k: inputs[k] for k in ("space_id", "expected_head_revision_id")}
    if action == "status":
        return {"status": "registered", "storage": history_storage(db, **pin)}
    if action == "verify":
        result = audit_record_conversion(db, **pin)
        _check(result, inputs["storage"], inputs["history_sha256"])
    else:
        if action == "stage":
            if history_storage(db, **pin) != "snapshots":
                raise _Refused("unexpected_storage")
            report = import_record_history(db, **pin)
            committed = None
        else:
            committed = _transition(
                db, pin, restoring=action == "restore", expected=inputs["history_sha256"]
            )
            report = committed.history
        # A successful commit followed by failed readback is not a rollback.
        try:
            result = audit_record_conversion(db, **pin)
            if result.history != report:
                raise ValueError
            if committed is None and result.storage != "snapshots":
                raise ValueError
            if committed is not None and result != committed:
                raise ValueError
        except Exception as exc:
            raise _Refused("committed_readback_failed") from exc
    return {"status": "verified", **asdict(result)}


def main() -> int:
    if sys.argv[1:] == ["--help"]:
        print(_USAGE)
        return 0
    if len(sys.argv) != 2 or sys.argv[1] not in {"status", "stage", "verify", "convert", "restore"}:
        print(_USAGE, file=sys.stderr)
        return 2
    action = sys.argv[1]
    try:
        inputs = _read_pins(action)
    except (ValueError, TypeError, RecursionError):
        print("invalid_pins", file=sys.stderr)
        return 2
    try:
        result = _execute(action, inputs)
    except _Refused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        cause = exc.__cause__
        if isinstance(cause, CheckViolation) and cause.diag.constraint_name in {
            "graph_storage_activation_pending",
            "native_record_activation_pending",
        }:
            print("activation_fenced", file=sys.stderr)
            return 1
        # Connection failures include ambiguous commit acknowledgement.
        # Do not expose driver diagnostics, target identifiers or graph content.
        print("operation_unverified", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
