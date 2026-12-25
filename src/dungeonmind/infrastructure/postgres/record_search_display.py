"""Admit search seeds and exact hits before loading the host's display selection."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.entity_reads import (
    CompleteEntityLookupResult,
    EntityLookupResult,
    EntityReadService,
)
from dungeonmind.application.vnext.ports import KnowledgeSourceReader
from dungeonmind.application.vnext.search import SearchCompleteness, SearchHit, SearchReadIdentity
from dungeonmind.contracts.vnext.projection import ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_assertion import RecordAssertionProjection, _retained_selection
from .record_entity import _context
from .record_head import RecordHead
from .record_neighborhood import _read_snapshot
from .record_search import _search_at
from .record_traversal import _layer
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView


@dataclass(frozen=True, slots=True)
class RecordSearchMatches:
    identity: SearchReadIdentity
    normalized_query: str
    limit: int
    hits: tuple[SearchHit, ...]
    completeness: SearchCompleteness
    visible_seeds: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RecordSearchDisplay:
    matches: RecordSearchMatches
    complete: tuple[CompleteEntityLookupResult, ...]
    subjects: tuple[EntityLookupResult, ...]
    source_reader: KnowledgeSourceReader


@contextmanager
def open_record_search_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    query: str,
    limit: int,
    seed_ids: tuple[str, ...],
    authorize: Callable[[Connection[Any], str, str, str, int, tuple[str, ...]], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
    select_display: Callable[[RecordSearchMatches], tuple[str, ...]],
) -> Iterator[RecordSearchDisplay | None]:
    """Only admitted matches and independently visible seeds can supply display rows."""
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, query, limit, seed_ids) is not True:
            raise PermissionError("record search access denied")
        selection = _retained_selection(conn, space_id, revision_id, project, source_projection)
        if selection is None:
            yield None
            return
        _, event, pin, projection = selection
        audience = isinstance(projection.request, ProjectionRequestV2)
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), space_id, pin.source_epoch, source_projection
        )
        result = _search_at(conn, pin, event, projection, view, query, limit)
        reader = EntityReadService()
        proven = {hit.entity.entity_id for hit in result.hits if hit.admitted_match_assertions}
        # Exact identity or an alias alone cannot grant visibility. A seed with
        # only incoming admitted links is visible but owns no subject claims.
        requested = set(seed_ids).union(hit.entity.entity_id for hit in result.hits)
        proof = tuple(sorted(key for key in requested - proven if "\x00" not in key))
        if proof:
            facts = _layer(conn, pin, event, proof, audience)
            claims = reader.get_entity_claims(_context(facts, projection, view), proof)
            proven.update(row.identity.entity_id for row in claims if row.assertions)
        matches = RecordSearchMatches(
            result.identity,
            result.normalized_query,
            result.limit,
            tuple(hit for hit in result.hits if hit.entity.entity_id in proven),
            result.completeness,
            tuple(sorted(proven.intersection(seed_ids))),
        )
        display = tuple(select_display(matches))
        if len(set(display)) != len(display) or not set(display) <= proven:
            raise PermissionError("invalid search display selection")
        if not display:
            yield RecordSearchDisplay(matches, (), (), view)
            return
        facts = _layer(conn, pin, event, display, audience, include_aliases=True)
        context = _context(facts, projection, view)
        complete = reader.get_complete_entities(context, display)
        if any(not row.assertions for row in complete):
            raise PersistenceIntegrityError("search display lost admitted claims")
        yield RecordSearchDisplay(matches, complete, reader.get_entities(context, display), view)
