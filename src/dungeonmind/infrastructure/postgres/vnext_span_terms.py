"""Publication-derived, proof-bound literal term data for native passages."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Sequence
from typing import Any

from psycopg import Connection

from dungeonmind.contracts.vnext.native_source import (
    MAX_NATIVE_TEXT_PASSAGE_BYTES,
    NativeUtf8SpanProofV1,
)
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import jsonb

_POLICY = f"literal-word-casefold-v1/{unicodedata.unidata_version}"
# A query word can have 64 characters, each expanding to at most three.
_MAX_FOLDED_TERM = 192


def span_term_binding(
    artifact_id: str, content_sha256: str, proof: NativeUtf8SpanProofV1, body_size: int,
) -> str:
    return canonical_sha256(
        [artifact_id, content_sha256, proof.model_dump(mode="json"), body_size],
    )


def store_native_span_terms(
    conn: Connection[Any],
    *,
    space_id: str,
    admission_id: str,
    artifact_id: str,
    content_sha256: str,
    body: bytes,
    proofs: Sequence[NativeUtf8SpanProofV1],
) -> None:
    """Derive once from publication-verified source bytes and span proofs."""
    span_ids, bindings, term_arrays, fingerprints = [], [], [], []
    for proof in proofs:
        width = proof.end_byte - proof.start_byte
        if width >= len(body) or width > MAX_NATIVE_TEXT_PASSAGE_BYTES:
            continue
        text = body[proof.start_byte:proof.end_byte].decode("utf-8")
        terms = sorted({
            folded for word in re.findall(r"\w+", text)
            if len(folded := word.casefold()) <= _MAX_FOLDED_TERM
        })
        binding = span_term_binding(artifact_id, content_sha256, proof, len(body))
        payload = "\n".join((binding, _POLICY, canonical_json(terms)))
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        span_ids.append(proof.span_id)
        bindings.append(binding)
        term_arrays.append(terms)
        fingerprints.append(fingerprint)

    if span_ids:
        # A JSON array per row permits different term counts in one insert.
        conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_native_span_terms AS existing (
                space_id, admission_id, span_id, policy, binding_sha256, terms, fingerprint
            )
            SELECT %s, %s, incoming.span_id, %s, incoming.binding,
                   ARRAY(SELECT jsonb_array_elements_text(incoming.terms)), incoming.fingerprint
            FROM unnest(%s::text[], %s::text[], %s::jsonb[], %s::text[])
                AS incoming(span_id, binding, terms, fingerprint)
            ON CONFLICT (space_id, span_id) DO UPDATE
            SET policy = excluded.policy, binding_sha256 = excluded.binding_sha256,
                terms = excluded.terms, fingerprint = excluded.fingerprint
            WHERE (existing.policy, existing.binding_sha256, existing.terms, existing.fingerprint)
                IS DISTINCT FROM
                (excluded.policy, excluded.binding_sha256, excluded.terms, excluded.fingerprint)
            """,
            (space_id, admission_id, _POLICY, span_ids, bindings,
             [jsonb(terms) for terms in term_arrays], fingerprints),
        )


def match_native_span_terms(
    conn: Connection[Any],
    *,
    space_id: str,
    candidates: Sequence[tuple[str, str]],
    terms: tuple[str, ...],
) -> tuple[tuple[str, ...] | None, ...]:
    """Read only requested term hits, in qualified candidate order."""
    if not candidates:
        return ()
    rows = conn.execute(
        """
        SELECT requested.position,
               stored.binding_sha256 IS NOT NULL AS present,
               stored.binding_sha256 = requested.binding
                 AND stored.fingerprint = encode(sha256(convert_to(
                     stored.binding_sha256 || chr(10) || stored.policy || chr(10)
                       || array_to_json(stored.terms)::text, 'UTF8'
                 )), 'hex') AS verified,
               ARRAY(SELECT term FROM unnest(%s::text[]) AS query(term)
                     WHERE term COLLATE "C" = ANY(stored.terms)) AS matched_terms
        FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY
            AS requested(span_id, binding, position)
        LEFT JOIN dungeonmind.knowledge_native_span_terms AS stored
          ON stored.space_id = %s AND stored.span_id = requested.span_id AND stored.policy = %s
        ORDER BY requested.position
        """,
        (list(terms), [key for key, _ in candidates], [binding for _, binding in candidates],
         space_id, _POLICY),
    ).fetchall()
    if len(rows) != len(candidates) or any(
        row["present"] and row["verified"] is not True for row in rows
    ):
        raise PersistenceIntegrityError("native span term fingerprint drift")
    return tuple(tuple(row["matched_terms"]) if row["present"] else None for row in rows)
