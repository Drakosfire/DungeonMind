"""Exact current string candidates. The caller must still verify dependencies and admit."""

import unicodedata
from hashlib import sha256
from typing import Any

from psycopg import Connection

_POLICY = f"python-strip-casefold-v1/{unicodedata.unidata_version}"
_STRINGS = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind='assertions' AND end_at IS NULL
      AND body#>>'{value,kind}'='literal'
      AND jsonb_typeof(body#>'{value,value}')='string'
      AND (body->>'predicate') COLLATE "C" = %(predicate)s
"""
_INDEXED = (
    _STRINGS
    + """
      AND dungeonmind.record_literal_key(body->>'predicate', body#>>'{value,value}')=%(key)s
"""
)


def _key(predicate: str, folded: str) -> bytes:
    return sha256(predicate.encode()).digest() + sha256(folded.encode()).digest()


def _literal_candidates(
    conn: Connection[Any], space_id: str, predicate: str, value: str
) -> list[dict[str, Any]]:
    """Within a pinned read, match stripped stored labels against the supplied spelling."""
    folded = value.casefold()
    params = {"space": space_id, "predicate": predicate}
    policy = conn.execute("SELECT dungeonmind.record_literal_policy() AS policy").fetchone()
    if policy["policy"] == _POLICY:
        rows = conn.execute(_INDEXED, {**params, "key": _key(predicate, folded)})
    else:
        # A new interpreter may know additional folds. Avoid false negatives
        # until the immutable database function and index are rebuilt together.
        rows = conn.execute(_STRINGS, params)
    return [row for row in rows if row["body"]["value"]["value"].strip().casefold() == folded]
