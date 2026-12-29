"""Internal search candidates. A match confers no visibility or authority."""

import unicodedata
from hashlib import sha256
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.records import (
    ParsedAssertion,
    ParsedLiteralValue,
    ParsedTermRefValue,
)
from dungeonmind.application.vnext.search_normalize import tokenize_search_text

from ._assertion_rows import _AssertionRowCache, _fetch_assertion_rows

_POLICY = f"python-lower-ascii-v1/{unicodedata.unidata_version}"
_INTERVAL = """
    WHERE space_id=%(space)s AND start_at<=%(event)s AND (end_at IS NULL OR end_at>%(event)s)
"""
_SEARCH = """
    WITH candidates AS MATERIALIZED (
        SELECT space_id, record_id, body
        FROM dungeonmind.knowledge_record_versions
        WHERE kind='assertions' AND start_at<=%(event)s AND (end_at IS NULL OR end_at>%(event)s)
          AND dungeonmind.record_search_keys(space_id, body) && %(keys)s::bytea[]
    )
    SELECT record_id, body FROM candidates WHERE space_id=%(space)s
"""


def _keys(space: str, terms: set[str]) -> list[bytes]:
    prefix = sha256(space.encode()).digest()
    return sorted(sha256(prefix + term.encode()).digest() for term in terms)


def _terms(body: dict[str, Any] | ParsedAssertion) -> set[str]:
    if isinstance(body, ParsedAssertion):
        terms = {"p" + body.predicate}
        if isinstance(body.value, ParsedTermRefValue):
            terms.add("t" + body.value.term)
        elif isinstance(body.value, ParsedLiteralValue) and isinstance(body.value.value, str):
            terms.update("w" + token for token in tokenize_search_text(body.value.value))
        return terms
    terms = {"p" + body["predicate"]}
    value = body["value"]
    if value["kind"] == "term_ref":
        terms.add("t" + value["term"])
    elif value["kind"] == "literal" and isinstance(value["value"], str):
        terms.update("w" + token for token in tokenize_search_text(value["value"]))
    return terms


def _search_terms(normalized: str) -> set[str]:
    return {"p" + normalized, "t" + normalized} | {
        "w" + token for token in tokenize_search_text(normalized)
    }


def _match_candidate_rows(
    rows: list[dict[str, Any]], terms: set[str],
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]]:
    candidates: list[dict[str, Any]] = []
    matches: dict[str, list[str]] = {}
    for row in rows:
        row_terms = _terms(row["body"])
        if terms.isdisjoint(row_terms):
            continue
        candidates.append(row)
        for term in row_terms:
            matches.setdefault(term, []).append(row["record_id"])
    return candidates, {term: tuple(sorted(ids)) for term, ids in matches.items()}


def _search_candidates(
    conn: Connection[Any],
    space: str,
    event: int,
    normalized: str,
    *,
    assertion_cache: _AssertionRowCache | None = None,
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]]:
    """Return exact candidates and their lookup terms. A match grants no access."""
    terms = _search_terms(normalized)
    params = dict(space=space, event=event)
    policy = conn.execute("SELECT dungeonmind.record_search_policy() AS policy").fetchone()
    wire = assertion_cache is not None
    indexed = policy["policy"] == _POLICY
    if indexed:
        rows = _fetch_assertion_rows(
            conn, _SEARCH, {**params, "keys": _keys(space, terms)}, wire=wire
        )
        if assertion_cache is not None:
            assertion_cache.load(rows)
    else:
        # Preserve exact matching across interpreter upgrades until index rebuild.
        rows = _fetch_assertion_rows(
            conn,
            "SELECT record_id,body FROM dungeonmind.knowledge_record_versions "
            + _INTERVAL
            + " AND kind='assertions'",
            params,
        )
    candidates, matches = _match_candidate_rows(rows, terms)
    if not indexed and assertion_cache is not None:
        assertion_cache.load(candidates)
    return candidates, matches
