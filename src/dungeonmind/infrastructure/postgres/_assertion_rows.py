"""Reuse immutable assertion facts by the exact JSON returned by PostgreSQL."""

from collections.abc import Mapping
from hashlib import sha256
from json import dumps, loads
from typing import Any

from psycopg import Connection
from psycopg.types.json import set_json_loads

from dungeonmind.application.vnext.records import ParsedAssertion
from dungeonmind.domain.errors import PersistenceIntegrityError

from ._selective_fact_cache import SelectiveFactCache


def _fetch_assertion_rows(
    conn: Connection[Any], statement: str, params: Mapping[str, Any], *, wire: bool = False
) -> list[dict[str, Any]]:
    if not wire:
        return conn.execute(statement, params).fetchall()
    # Keep JSON as bytes on this cursor only. Dependencies and source reads
    # on the same transaction still use the connection's normal JSON loader.
    with conn.cursor() as cursor:
        set_json_loads(bytes, cursor)
        return cursor.execute(statement, params).fetchall()


class _AssertionRowCache:
    """One retained assertion batch, with each cache hit checked against its returned bytes."""

    def __init__(
        self, cache: SelectiveFactCache, pin: tuple[str, str], *, audience: bool
    ) -> None:
        self._cache = cache
        self._pin = pin
        self._family = "record-assertion-v2" if audience else "record-assertion-v1"
        self._seals: dict[str, str] = {}
        self._sizes: dict[str, int] = {}

    def select(
        self, conn: Connection[Any], statement: str, params: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """Read an authorized selection on the caller's repeatable-read snapshot."""
        if conn.info.encoding != "utf-8" or not self._cache._recently_used(self._pin, self._family):
            rows = _fetch_assertion_rows(conn, statement, params, wire=True)
            self.load(rows)
            return rows

        with conn.cursor(binary=True) as cursor:
            selected = cursor.execute(
                f"""SELECT record_id, sha256(convert_to(body::text, 'UTF8')) AS seal
                    FROM ({statement}) AS assertions""",
                params,
            ).fetchall()
        for row in selected:
            self._seal(row["record_id"], row["seal"].hex())
        bodies: dict[str, Any] = self._hits()
        missing = self._seals.keys() - bodies.keys()
        if missing:
            rows = _fetch_assertion_rows(
                conn,
                """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%(space)s AND kind='assertions' AND record_id=ANY(%(ids)s::text[])
                     AND start_at<=%(event)s AND (end_at IS NULL OR end_at>%(event)s)""",
                dict(space=self._pin[0], ids=sorted(missing), event=params["event"]),
                wire=True,
            )
            for row in rows:
                key, wire = row["record_id"], row["body"]
                if key not in missing or sha256(wire).hexdigest() != self._seals[key]:
                    raise PersistenceIntegrityError("selected assertion body drift")
                missing.remove(key)
                self._sizes[key] = len(wire)
                bodies[key] = loads(wire)
            if missing:
                raise PersistenceIntegrityError("selected assertion body missing")
        return [{"record_id": key, "body": bodies[key]} for key in self._seals]

    def _seal(self, key: str, seal: str) -> None:
        if key in self._seals:
            raise PersistenceIntegrityError("duplicate assertion record")
        self._seals[key] = seal

    def _hits(self) -> dict[str, ParsedAssertion]:
        hits = self._cache._read(self._pin, self._family, tuple(self._seals), self._seals)
        found = {}
        for key, hit in hits.items():
            if not isinstance(hit, ParsedAssertion) or hit.assertion_id != key:
                raise PersistenceIntegrityError("cached assertion identity drift")
            found[key] = hit
        return found

    def load(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            key, body = row["record_id"], row["body"]
            # The search policy fallback must examine decoded terms before
            # selecting which rows to seal. Its matches already have a body.
            wire = body if isinstance(body, bytes) else dumps(
                body, ensure_ascii=False, allow_nan=False
            ).encode()
            self._seal(key, sha256(wire).hexdigest())
            self._sizes[key] = len(wire)
        hits = self._hits()
        for row in rows:
            hit = hits.get(row["record_id"])
            if hit is not None:
                row["body"] = hit
            elif isinstance(row["body"], bytes):
                row["body"] = loads(row["body"])

    def remember(self, parsed: dict[str, ParsedAssertion]) -> None:
        self._cache._remember(
            self._pin,
            self._family,
            {key: (fact, self._sizes[key]) for key, fact in parsed.items()},
            self._seals,
        )
