"""Rank admitted witnesses from one authorized retained graph event."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.records import ParsedEntity
from dungeonmind.application.vnext.search import (
    SearchReadService,
    SearchResult,
    _require_limit,
    _require_query,
)
from dungeonmind.contracts.vnext.domain import Entity
from dungeonmind.contracts.vnext.projection import ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from ._assertion_rows import _AssertionRowCache
from ._selective_fact_cache import SelectiveFactCache
from .database import PostgresDatabase, _ScopedReadTransactions
from .record_assertion import RecordAssertionProjection, _retained_selection
from .record_head import RecordHead
from .record_neighborhood import _candidate_facts, _read_snapshot
from .record_object import _Facts
from .record_search_index import _search_candidates
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView


@dataclass(frozen=True, slots=True)
class _SearchFacts(_Facts):
    entities: frozenset[str]
    matches: Mapping[str, tuple[str, ...]]

    def get_entity(self, entity_id: str) -> ParsedEntity | None:
        return ParsedEntity(entity_id) if entity_id in self.entities else None

    def lookup_lexical_assertions(self, token: str) -> tuple[str, ...]:
        return self.matches.get("w" + token, ())

    def lookup_term_ref_assertions(self, term: str) -> tuple[str, ...]:
        return self.matches.get("t" + term, ())

    def lookup_predicate_assertions(self, predicate: str) -> tuple[str, ...]:
        return self.matches.get("p" + predicate, ())


def _search_at(
    conn: Connection[Any],
    pin: RecordHead,
    event: int,
    projection: RecordAssertionProjection,
    view: _PostgresNativeTextSourceView,
    query: str,
    limit: int,
    fact_cache: SelectiveFactCache | None = None,
) -> SearchResult:
    raw, normalized = _require_query(query)
    _require_limit(limit)
    audience = isinstance(projection.request, ProjectionRequestV2)
    assertion_cache = (
        _AssertionRowCache(fact_cache, (pin.space_id, pin.revision_id), audience=audience)
        if fact_cache is not None else None
    )
    rows, matches = _search_candidates(
        conn, pin.space_id, event, normalized, assertion_cache=assertion_cache
    )
    facts = _candidate_facts(
        conn,
        pin,
        rows,
        event=event,
        audience=audience,
        assertion_cache=assertion_cache,
    )
    entities = {item.subject_entity_id for item in facts.assertions.values()}
    # Opaque ID lookup is separate from normalizing lexical matches. A NUL
    # cannot occur in a PostgreSQL text ID but may separate search tokens.
    if raw not in entities and "\x00" not in raw:
        exact = conn.execute(
            """SELECT body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='entities' AND record_id=%s
                 AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
            (pin.space_id, raw, event, event),
        ).fetchone()
        if exact is not None:
            if Entity.model_validate(exact["body"]).entity_id != raw:
                raise PersistenceIntegrityError("search entity identity drift")
            entities.add(raw)

    selected = _SearchFacts(
        facts.space_id,
        facts.revision_id,
        facts.domain_contract_ref,
        facts.semantic_profile_ref,
        facts.assertions,
        facts.evidence,
        frozenset(entities),
        matches,
    )
    context = KnowledgeReadContext(
        parsed=selected,
        request=projection.request,
        domain_contract=projection.domain_contract,
        semantic_profile=projection.semantic_profile,
        domain_policy=projection.domain_policy,
        source_reader=view,
    )
    return SearchReadService().search_entities(context, query, limit=limit)


def read_record_search_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    query: str,
    limit: int,
    authorize: Callable[[Connection[Any], str, str, str, int], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
    fact_cache: SelectiveFactCache | None = None,
) -> SearchResult | None:
    """Internal Core results only. An exact ID alone does not authorize display."""
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, query, limit) is not True:
            raise PermissionError("record search access denied")
        selection = _retained_selection(conn, space_id, revision_id, project, source_projection)
        if selection is None:
            return None
        _, event, pin, projection = selection
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), space_id, pin.source_epoch, source_projection
        )
        return _search_at(conn, pin, event, projection, view, query, limit, fact_cache)
