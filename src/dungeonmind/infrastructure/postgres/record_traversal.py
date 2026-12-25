"""Read admitted one- and two-hop neighborhoods at retained publication events."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from psycopg import Connection

from dungeonmind.application.vnext.entity_reads import EntityLookupResult, EntityReadService
from dungeonmind.application.vnext.neighborhood import (
    NeighborhoodReadService,
    NeighborhoodResult,
    _normalize_depth,
    _normalize_seeds,
)
from dungeonmind.application.vnext.ports import KnowledgeSourceReader
from dungeonmind.application.vnext.records import ParsedEntityRefValue
from dungeonmind.contracts.vnext.domain import Entity
from dungeonmind.contracts.vnext.projection import ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_assertion import RecordAssertionProjection, _retained_selection
from .record_entity import _context, _EntityFacts, _validated_aliases, _with_entities
from .record_entity_history import _INTERVAL, _RELATED, _related_subjects
from .record_head import RecordHead
from .record_neighborhood import _candidate_facts, _read_snapshot
from .record_object import _Facts
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView

_INCOMING = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE kind='assertions' AND body#>>'{value,kind}'='entity_ref'
      AND (body#>>'{value,entity_id}') COLLATE "C"=ANY(%(ids)s::text[])
      AND ((body->>'subject_entity_id') COLLATE "C"=ANY(%(ids)s::text[])) IS NOT TRUE
"""
_LINKS = _RELATED + """ AND body#>>'{value,kind}'='entity_ref' """


@dataclass(frozen=True, slots=True)
class RecordNeighborhoodRead:
    result: NeighborhoodResult
    display: tuple[EntityLookupResult, ...]
    source_reader: KnowledgeSourceReader


def _layer(
    conn: Connection[Any],
    pin: RecordHead,
    event: int,
    ids: tuple[str, ...],
    audience: bool,
    *,
    first: _EntityFacts | None = None,
    include_aliases: bool = False,
) -> _EntityFacts:
    # Only seeds can establish presence through non-link assertions.
    params = dict(space=pin.space_id, event=event, ids=list(ids))
    rows = conn.execute((_RELATED if first is None else _LINKS) + _INTERVAL, params).fetchall()
    rows.extend(conn.execute(_INCOMING + _INTERVAL, params).fetchall())
    if first is not None:
        rows = [row for row in rows if row["record_id"] not in first.assertions]
    aliases = ()
    if include_aliases:
        names = conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
               WHERE kind='aliases' AND (body->>'entity_id') COLLATE "C"=ANY(%(ids)s::text[])"""
            + _INTERVAL,
            params,
        ).fetchall()
        aliases = _validated_aliases(names, frozenset(ids), audience)
    facts = _candidate_facts(
        conn,
        pin,
        rows,
        event=event,
        audience=audience,
        extra_evidence=frozenset(ref for a in aliases for ref in a.evidence_ref_ids),
    )
    present = {row.subject_entity_id for row in facts.assertions.values()}
    present.update(
        row.value.entity_id
        for row in facts.assertions.values()
        if isinstance(row.value, ParsedEntityRefValue)
    )
    if first is not None:
        present.update(first.entity_ids)
        facts = _Facts(
            facts.space_id,
            facts.revision_id,
            facts.domain_contract_ref,
            facts.semantic_profile_ref,
            {**first.assertions, **facts.assertions},
            {**first.evidence, **facts.evidence},
        )
    elif missing := set(ids) - present:
        for row in conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
               WHERE kind='entities' AND record_id=ANY(%(ids)s::text[])"""
            + _INTERVAL,
            dict(params, ids=sorted(missing)),
        ).fetchall():
            if Entity.model_validate(row["body"]).entity_id != row["record_id"]:
                raise PersistenceIntegrityError("neighborhood seed identity drift")
            present.add(row["record_id"])
    if any(alias.entity_id not in present for alias in aliases):
        raise PersistenceIntegrityError("missing alias owner")
    return _with_entities(facts, frozenset(present), aliases)


@contextmanager
def open_record_neighborhood_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    seed_ids: tuple[str, ...],
    depth: Literal[1, 2],
    authorize: Callable[[Connection[Any], str, str, tuple[str, ...], int], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
    select_display: Callable[[NeighborhoodResult], tuple[str, ...]],
) -> Iterator[RecordNeighborhoodRead | None]:
    """The host can narrow display reads to returned nodes, never widen the traversal."""
    seeds = _normalize_seeds(seed_ids)
    _normalize_depth(depth)
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, seed_ids, depth) is not True:
            raise PermissionError("record neighborhood access denied")
        selection = _retained_selection(conn, space_id, revision_id, project, source_projection)
        if selection is None:
            yield None
            return
        _, event, pin, projection = selection
        audience = isinstance(projection.request, ProjectionRequestV2)
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), space_id, pin.source_epoch, source_projection
        )
        facts = _layer(conn, pin, event, seeds, audience)
        context = _context(facts, projection, view)
        if depth == 2:
            # Discover the next frontier only through admitted links. The generic
            # traversal below still owns final admission, depths, and evidence.
            links = tuple(
                sorted(
                    key
                    for key, row in facts.assertions.items()
                    if isinstance(row.value, ParsedEntityRefValue)
                )
            )
            frontier = set()
            if links:
                for key in context.admit_candidates(links).admitted_assertion_ids:
                    row = facts.assertions[key]
                    if isinstance(row.value, ParsedEntityRefValue):
                        frontier.update((row.subject_entity_id, row.value.entity_id))
            frontier.difference_update(seeds)
            if frontier:
                facts = _layer(conn, pin, event, tuple(sorted(frontier)), audience, first=facts)
                context = _context(facts, projection, view)

        result = NeighborhoodReadService().get_neighborhood(
            context, seed_ids, depth, require_admitted_seeds=True
        )
        display = tuple(select_display(result))
        if len(set(display)) != len(display) or not set(display) <= {
            entity.entity_id for entity in result.entities
        }:
            raise PermissionError("invalid neighborhood display selection")
        subjects = _related_subjects(conn, space_id, event, display)
        selected = _candidate_facts(conn, pin, subjects, audience=audience, event=event)
        nodes = EntityReadService().get_entities(
            _context(_with_entities(selected, frozenset(display)), projection, view), display
        )
        yield RecordNeighborhoodRead(result, nodes, view)
