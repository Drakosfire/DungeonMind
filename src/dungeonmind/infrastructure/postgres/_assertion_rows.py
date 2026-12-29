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

    def load(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            key, body = row["record_id"], row["body"]
            if key in self._seals:
                raise PersistenceIntegrityError("duplicate assertion record")
            # The search policy fallback must examine decoded terms before
            # selecting which rows to seal. Its matches already have a body.
            wire = body if isinstance(body, bytes) else dumps(
                body, ensure_ascii=False, allow_nan=False
            ).encode()
            self._seals[key] = sha256(wire).hexdigest()
            self._sizes[key] = len(wire)
        hits = self._cache._read(self._pin, self._family, tuple(self._seals), self._seals)
        for row in rows:
            key = row["record_id"]
            hit = hits.get(key)
            if hit is None:
                if isinstance(row["body"], bytes):
                    row["body"] = loads(row["body"])
            elif not isinstance(hit, ParsedAssertion) or hit.assertion_id != key:
                raise PersistenceIntegrityError("cached assertion identity drift")
            else:
                row["body"] = hit

    def remember(self, parsed: dict[str, ParsedAssertion]) -> None:
        self._cache._remember(
            self._pin,
            self._family,
            {key: (fact, self._sizes[key]) for key, fact in parsed.items()},
            self._seals,
        )
