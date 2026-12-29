"""Upper bounds for retained search candidates before source admission."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.search import (
    RANK_CLASS_EXACT_ID,
    RANK_CLASS_LEXICAL,
    RANK_CLASS_PREDICATE_OR_TERM,
    SCORE_ADMITTED_ASSERTION,
    SCORE_LEXICAL_TOKEN,
)
from dungeonmind.application.vnext.search_normalize import tokenize_search_text

from .record_search_index import _POLICY, _SEARCH, _keys, _search_terms

_RANK_FIELDS = f"""
    SELECT record_id, body->>'subject_entity_id' AS subject, body->>'predicate' AS predicate,
           body #>> '{{value,kind}}' AS kind,
           CASE
             WHEN body #>> '{{value,kind}}'='term_ref' THEN body #>> '{{value,term}}'
             WHEN body #>> '{{value,kind}}'='literal'
                 AND jsonb_typeof(body #> '{{value,value}}')='string'
               THEN body #>> '{{value,value}}'
           END AS text,
           (body->>'assertion_id'=record_id
              AND jsonb_typeof(body->'subject_entity_id')='string'
              AND jsonb_typeof(body->'predicate')='string'
              AND body #>> '{{value,kind}}' IN ('literal', 'term_ref', 'entity_ref')
              AND (body #>> '{{value,kind}}'<>'term_ref'
                   OR jsonb_typeof(body #> '{{value,term}}')='string')) IS TRUE AS valid
    FROM ({_SEARCH}) selected
"""

# Evaluate a small margin of extra subjects in the first admission batch.
_INITIAL_MARGIN = 8


@dataclass(frozen=True, slots=True)
class _SearchWindow:
    assertion_ids: tuple[str, ...]
    next_rank_bound: tuple[int, int, str] | None


def _search_window(
    conn: Connection[Any],
    space: str,
    event: int,
    raw: str,
    normalized: str,
    limit: int,
) -> _SearchWindow | None:
    """Select likely winners or use the full reader for an unsupported projection."""
    policy = conn.execute("SELECT dungeonmind.record_search_policy() AS policy").fetchone()
    if policy["policy"] != _POLICY:
        return None
    words = set(tokenize_search_text(normalized))
    rows = conn.execute(
        _RANK_FIELDS, dict(space=space, event=event, keys=_keys(space, _search_terms(normalized)))
    )
    groups: dict[str, list[str]] = defaultdict(list)
    witnessed_words: dict[str, set[str]] = defaultdict(set)
    rank_classes: dict[str, int] = {}
    for row in rows:
        if not row["valid"]:
            return None
        subject = row["subject"]
        exact_term = row["predicate"] == normalized or (
            row["kind"] == "term_ref" and row["text"] == normalized
        )
        matching_words = (
            words.intersection(tokenize_search_text(row["text"]))
            if row["kind"] == "literal" and row["text"] is not None else set()
        )
        if not exact_term and not matching_words:
            continue
        groups[subject].append(row["record_id"])
        witnessed_words[subject].update(matching_words)
        if exact_term:
            rank_classes[subject] = RANK_CLASS_PREDICATE_OR_TERM

    # The renderer also checks an exact ID outside the lexical candidate set.
    if raw in groups:
        rank_classes[raw] = RANK_CLASS_EXACT_ID
    # Admission can remove witnesses and therefore only worsen this sort key.
    ranks = sorted(
        (
            rank_classes.get(subject, RANK_CLASS_LEXICAL),
            -(SCORE_LEXICAL_TOKEN * len(witnessed_words[subject])
              + SCORE_ADMITTED_ASSERTION * len(keys)),
            subject,
        )
        for subject, keys in groups.items()
    )
    count = limit + _INITIAL_MARGIN
    return _SearchWindow(
        assertion_ids=tuple(sorted(
            key for _, _, subject in ranks[:count] for key in groups[subject]
        )),
        next_rank_bound=ranks[count] if len(ranks) > count else None,
    )
