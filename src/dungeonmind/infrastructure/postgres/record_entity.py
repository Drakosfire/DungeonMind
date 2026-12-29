"""Read one entity and its admitted dependencies at an exact publication."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.builder import _parse_alias
from dungeonmind.application.vnext.entity_reads import (
    CompleteEntityLookupResult,
    EntityClaimsResult,
    EntityLookupResult,
    EntityReadService,
)
from dungeonmind.application.vnext.frozen_json import FrozenDict
from dungeonmind.application.vnext.native_source_access import (
    NativeTextSourceAccessContext,
    _AdmittedSupportMembership,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.records import (
    ParsedEntity,
    ParsedEntityRefValue,
    ParsedIdentityAlias,
)
from dungeonmind.contracts.vnext.domain import Entity
from dungeonmind.contracts.vnext.knowledge import IdentityAlias, IdentityAliasV2
from dungeonmind.contracts.vnext.projection import ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from ._assertion_rows import _AssertionRowCache, _fetch_assertion_rows
from ._selective_fact_cache import SelectiveFactCache
from .database import PostgresDatabase, _ScopedReadTransactions
from .record_assertion import RecordAssertionProjection, _retained_selection
from .record_entity_history import _entity_candidates, _related_subjects
from .record_head import RecordHead
from .record_neighborhood import _candidate_facts, _read_snapshot
from .record_object import _Facts
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView


@dataclass(frozen=True, slots=True)
class _EntityFacts(_Facts):
    entity_ids: frozenset[str]
    aliases: tuple[ParsedIdentityAlias, ...]
    by_subject: Mapping[str, tuple[str, ...]]
    by_target: Mapping[str, tuple[str, ...]]

    def get_entity(self, entity_id: str) -> ParsedEntity | None:
        return ParsedEntity(entity_id) if entity_id in self.entity_ids else None

    def get_entity_aliases(self, entity_id: str) -> tuple[ParsedIdentityAlias, ...]:
        return tuple(row for row in self.aliases if row.entity_id == entity_id)

    def get_subject_assertion_ids(self, entity_id: str) -> tuple[str, ...]:
        return self.by_subject.get(entity_id, ())

    def get_outgoing_entity_ref_assertion_ids(self, entity_id: str) -> tuple[str, ...]:
        return tuple(
            k
            for k in self.get_subject_assertion_ids(entity_id)
            if isinstance(self.assertions[k].value, ParsedEntityRefValue)
        )

    def get_incoming_entity_ref_assertion_ids(self, entity_id: str) -> tuple[str, ...]:
        return self.by_target.get(entity_id, ())


def _validated_aliases(
    names: list[dict[str, Any]], owners: frozenset[str], audience: bool
) -> tuple[ParsedIdentityAlias, ...]:
    model = IdentityAliasV2 if audience else IdentityAlias
    aliases = {}
    for row in names:
        alias = model.model_validate(row["body"])
        if (
            alias.alias_id != row["record_id"]
            or alias.entity_id not in owners
            or alias.alias_id in aliases
        ):
            raise PersistenceIntegrityError("entity alias identity drift")
        aliases[alias.alias_id] = _parse_alias(alias)
    return tuple(aliases[key] for key in sorted(aliases))


def _entity_facts(
    conn: Connection[Any],
    pin: RecordHead,
    event: int,
    entity_id: str,
    *,
    complete: bool,
    audience: bool,
) -> _EntityFacts:
    claims, names = _entity_candidates(conn, pin.space_id, event, entity_id, complete=complete)
    aliases = _validated_aliases(names, frozenset((entity_id,)), audience)
    facts = _candidate_facts(
        conn,
        pin,
        claims,
        audience=audience,
        event=event,
        extra_evidence=frozenset(ref for a in aliases for ref in a.evidence_ref_ids),
    )
    # Candidate validation already checked every referenced endpoint. Only an
    # isolated entity needs a separate existence check.
    ids = {a.subject_entity_id for a in facts.assertions.values()}
    ids.update(
        a.value.entity_id
        for a in facts.assertions.values()
        if isinstance(a.value, ParsedEntityRefValue)
    )
    if not claims:
        row = conn.execute(
            """SELECT body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='entities' AND record_id=%s
                 AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
            (pin.space_id, entity_id, event, event),
        ).fetchone()
        if row is not None:
            if Entity.model_validate(row["body"]).entity_id != entity_id:
                raise PersistenceIntegrityError("entity identity drift")
            ids.add(entity_id)
        elif aliases:
            raise PersistenceIntegrityError("missing alias owner")

    return _with_entities(facts, frozenset(ids), aliases)


def _with_entities(
    facts: _Facts, ids: frozenset[str], aliases: tuple[ParsedIdentityAlias, ...] = ()
) -> _EntityFacts:
    subjects: dict[str, list[str]] = {}
    targets: dict[str, list[str]] = {}
    for key, claim in facts.assertions.items():
        subjects.setdefault(claim.subject_entity_id, []).append(key)
        if isinstance(claim.value, ParsedEntityRefValue):
            targets.setdefault(claim.value.entity_id, []).append(key)
    return _EntityFacts(
        facts.space_id,
        facts.revision_id,
        facts.domain_contract_ref,
        facts.semantic_profile_ref,
        facts.assertions,
        facts.evidence,
        ids,
        aliases,
        {key: tuple(values) for key, values in subjects.items()},
        {key: tuple(values) for key, values in targets.items()},
    )


def read_record_entity_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    entity_id: str,
    complete: bool,
    authorize: Callable[[Connection[Any], str, str, str], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> EntityLookupResult | None:
    """Delegate only retained snapshots. Complete reads include incoming links and aliases."""
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, entity_id) is not True:
            raise PermissionError("record entity access denied")
        selection = _retained_selection(conn, space_id, revision_id, project, source_projection)
        if selection is None:
            return None
        _, event, pin, projection = selection
        facts = _entity_facts(
            conn,
            pin,
            event,
            entity_id,
            complete=complete,
            audience=isinstance(projection.request, ProjectionRequestV2),
        )
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), space_id, pin.source_epoch, source_projection
        )
        context = _context(facts, projection, view)
        reader = EntityReadService()
        if complete:
            return reader.get_complete_entity(context, entity_id)
        return reader.get_entity(context, entity_id)


def _context(
    facts: _EntityFacts, projection: RecordAssertionProjection, view: _PostgresNativeTextSourceView
) -> KnowledgeReadContext[_EntityFacts]:
    return KnowledgeReadContext(
        parsed=facts,
        request=projection.request,
        domain_contract=projection.domain_contract,
        semantic_profile=projection.semantic_profile,
        domain_policy=projection.domain_policy,
        source_reader=view,
    )


@dataclass(frozen=True, slots=True)
class RecordObjectRead:
    complete: CompleteEntityLookupResult
    related: tuple[EntityLookupResult, ...]
    support: NativeTextSourceAccessContext[_AdmittedSupportMembership]
    subject: EntityLookupResult | None = None


@contextmanager
def open_record_object_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    entity_id: str,
    authorize: Callable[[Connection[Any], str, str, str], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
    expand_related: bool = True,
) -> Iterator[RecordObjectRead | None]:
    """Read one admitted entity and either its neighbors or its own display claims.

    Compact callers need incoming relationships but must not include their
    evidence in the subject's own claims. Both projections use the same facts
    and authority. Open excerpts only inside this scope.
    """
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, entity_id) is not True:
            raise PermissionError("record object access denied")
        selection = _retained_selection(conn, space_id, revision_id, project, source_projection)
        if selection is None:
            yield None
            return
        revision, event, pin, projection = selection
        audience = isinstance(projection.request, ProjectionRequestV2)
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), space_id, pin.source_epoch, source_projection
        )
        facts = _entity_facts(conn, pin, event, entity_id, complete=True, audience=audience)
        context = _context(facts, projection, view)
        reader = EntityReadService()
        complete = reader.get_complete_entity(context, entity_id)
        ids = tuple(item.entity_id for item in complete.related_entities)
        related: tuple[EntityLookupResult, ...] = ()
        subject = None
        if not expand_related:
            subject = reader.get_entity(context, entity_id)
        elif ids:
            # Every endpoint was checked with its incident claim, even if it has
            # no claims of its own. Do not expand any second-hop neighbors.
            rows = _related_subjects(conn, space_id, event, ids)
            subjects = _candidate_facts(conn, pin, rows, audience=audience, event=event)
            related = reader.get_entities(
                _context(_with_entities(subjects, frozenset(ids)), projection, view), ids
            )
        admitted = {
            ref.evidence_ref_id: ref
            for result in (complete, *related)
            if result.found and result.completeness.status == "complete"
            for ref in result.evidence
        }
        domain = context.domain_contract
        yield RecordObjectRead(
            complete,
            related,
            NativeTextSourceAccessContext(
                space_id=space_id,
                revision_id=revision_id,
                parsed=_AdmittedSupportMembership(revision, FrozenDict(list(admitted.items()))),
                source_view=view,
                audience_labels=frozenset(context.request.audience_labels),
                declared_visibility_labels=frozenset(domain.visibility_labels),
                source_annotation_schemas=frozenset(domain.source_annotation_schemas),
            ),
            subject=subject,
        )


def read_record_entity_claims_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    entity_ids: tuple[str, ...],
    authorize: Callable[[Connection[Any], str, str, tuple[str, ...]], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
    fact_cache: SelectiveFactCache | None = None,
) -> tuple[EntityClaimsResult, ...] | None:
    """Read own and incoming claims in request order under one retained snapshot.

    This is the claims-only projection. Alias and neighbor displays still use
    read_record_entity_if_active. No admission survives the snapshot.
    """
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, entity_ids) is not True:
            raise PermissionError("record claims access denied")
        selection = _retained_selection(conn, space_id, revision_id, project, source_projection)
        if selection is None:
            return None
        _, event, pin, projection = selection
        keys = tuple(dict.fromkeys(entity_ids))
        audience = isinstance(projection.request, ProjectionRequestV2)
        assertion_cache = (
            _AssertionRowCache(fact_cache, (space_id, revision_id), audience=audience)
            if fact_cache is not None else None
        )
        rows = _related_subjects(conn, space_id, event, keys, wire=assertion_cache is not None)
        # Internal edges (including self loops) are already in the subject set.
        rows.extend(
            _fetch_assertion_rows(
                conn,
                """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
               WHERE kind='assertions' AND body#>>'{value,kind}'='entity_ref'
                 AND (body#>>'{value,entity_id}') COLLATE "C"=ANY(%(ids)s::text[])
                 AND (body->>'subject_entity_id') COLLATE "C"<>ALL(%(ids)s::text[])
                 AND space_id=%(space)s AND start_at<=%(event)s
                 AND (end_at IS NULL OR end_at>%(event)s)""",
                dict(space=space_id, event=event, ids=list(keys)),
                wire=assertion_cache is not None,
            )
        )
        if assertion_cache is not None:
            assertion_cache.load(rows)
        facts = _candidate_facts(
            conn,
            pin,
            rows,
            audience=audience,
            event=event,
            assertion_cache=assertion_cache,
        )
        # Include isolated entities and distinguish them from missing IDs.
        found = set()
        for row in conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='entities' AND record_id=ANY(%s::text[])
                 AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
            (space_id, list(keys), event, event),
        ):
            key = row["record_id"]
            if Entity.model_validate(row["body"]).entity_id != key or key in found:
                raise PersistenceIntegrityError("entity identity drift")
            found.add(key)
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), space_id, pin.source_epoch, source_projection
        )
        context = _context(_with_entities(facts, frozenset(found)), projection, view)
        return EntityReadService().get_entity_claims(context, entity_ids)
