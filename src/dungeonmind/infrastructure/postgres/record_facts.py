"""Pinned fact selection for projections over typed roots and their endpoints."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from psycopg import Connection
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.admission import DomainAdmissionPolicy
from dungeonmind.application.vnext.records import ParsedAssertion, ParsedEntityRefValue
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_head import RecordHead
from .record_neighborhood import _admit_rows, _candidate_snapshot, _read_snapshot
from .vnext_sources import NativeSourceReadProjection

_Projection = ProjectionRequest | ProjectionRequestV2
_MAX_RECENT_RELATIONSHIP_DETAILS = 256
_ROOT_FACT_ROWS = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind='assertions' AND end_at IS NULL
      AND ((body->>'predicate') COLLATE "C"=ANY(%(predicates)s::text[])
        OR ((body->>'predicate') COLLATE "C"=%(term_predicate)s
            AND body#>>'{value,kind}'='term_ref'
            AND (body#>>'{value,term}') COLLATE "C"=ANY(%(terms)s::text[])))
"""
_ROOT_METADATA_FILTER = " AND body#>'{metadata,domain_metadata}' @> %(metadata)s::jsonb"


@dataclass(frozen=True, slots=True)
class RecordFactQuery:
    predicates: frozenset[str]
    term_predicate: str
    terms: frozenset[str]
    details: frozenset[str]
    subjects: frozenset[str]
    scope_axis: str
    scope_output: Literal["inventory", "multiple_scope_details"] = "inventory"
    root_metadata_schema: str | None = None


@dataclass(frozen=True, slots=True)
class VisibleRecordFacts:
    head: RecordHead
    assertions: tuple[ParsedAssertion, ...]
    scopes: frozenset[str]


def read_visible_record_facts(
    database: PostgresDatabase,
    *,
    query: RecordFactQuery,
    request: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], RecordFactQuery, _Projection], bool],
) -> VisibleRecordFacts:
    """Return all visible roots, direct details and active single-axis scope values.

    Roots match any requested predicate or an exact predicate/term pair. An
    optional metadata schema limits those roots before admission. Only
    admitted roots expand the authorized subjects. Scope discovery includes
    even scopes with no visible roots, without returning unrelated details.
    The multiple-scope detail mode returns admitted details with more than
    one scope binding, even for an unselected subject, instead of discovering
    scope values. A catalog can check whether it can represent all applicable
    detail scopes without materializing every unrelated detail.
    """
    groups = (query.predicates, query.terms, query.details, query.subjects)
    if (
        type(query) is not RecordFactQuery
        or any(type(group) is not frozenset for group in groups)
        or query.scope_output not in ("inventory", "multiple_scope_details")
        or any(
            type(value) is not str or not value.strip()
            for value in (query.term_predicate, query.scope_axis, *set().union(*groups))
        )
    ):
        raise ValueError("expected exact fact selectors")
    root_schema = query.root_metadata_schema
    if root_schema is not None and (
        type(root_schema) is not str or not root_schema or root_schema != root_schema.strip()
    ):
        raise ValueError("expected an exact root metadata schema")
    with _candidate_snapshot(
        _read_snapshot(database),
        authorize=lambda conn, selected: authorize(conn, query, selected),
        request=request,
        domain_policy=domain_policy,
        source_projection=source_projection,
    ) as (conn, head, projection):
        scopes: set[str] = set()

        def admit(rows: list[dict[str, Any]]) -> tuple[ParsedAssertion, ...]:
            admitted = _admit_rows(
                conn,
                head,
                rows,
                projection,
                domain_contract,
                semantic_profile,
                domain_policy,
                source_projection,
            )
            if query.scope_output == "inventory":
                for claim in admitted:
                    scope = claim.metadata.scope
                    if (
                        claim.metadata.lifecycle != "retracted"
                        and len(scope) == 1
                        and scope[0].axis == query.scope_axis
                    ):
                        scopes.add(scope[0].value)
            return admitted

        root_parameters = {
            "space": head.space_id,
            "predicates": sorted(query.predicates),
            "term_predicate": query.term_predicate,
            "terms": sorted(query.terms),
        }
        if root_schema is None:
            root_rows = conn.execute(_ROOT_FACT_ROWS, root_parameters).fetchall()
        else:
            # Canonical records serialize DomainMetadataEntry.schema_term as "schema".
            root_rows = conn.execute(
                _ROOT_FACT_ROWS + _ROOT_METADATA_FILTER,
                {**root_parameters, "metadata": Jsonb([{"schema": root_schema}])},
            ).fetchall()

        roots = admit(root_rows)
        subjects = set(query.subjects)
        details: tuple[ParsedAssertion, ...] = ()
        if query.details:
            for claim in roots:
                subjects.add(claim.subject_entity_id)
                if isinstance(claim.value, ParsedEntityRefValue):
                    subjects.add(claim.value.entity_id)
            details = admit(
                conn.execute(
                    """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                       WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
                         AND (body->>'subject_entity_id') COLLATE "C"=ANY(%s::text[])
                         AND (body->>'predicate') COLLATE "C"=ANY(%s::text[])""",
                    (head.space_id, sorted(subjects), sorted(query.details)),
                ).fetchall()
            )
        if query.scope_output == "inventory":
            # The scope selector must agree with a full admitted listing, even
            # for a scope whose only visible claim is an unrelated label.
            predicates = query.predicates | query.details | {query.term_predicate}
            admit(
                conn.execute(
                    """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
                     AND (body->>'predicate') COLLATE "C"=ANY(%s::text[])
                     AND (body#>>'{metadata,scope,0,axis}') COLLATE "C"=%s
                     AND (body#>>'{metadata,scope,0,value}') COLLATE "C"<>ALL(%s::text[])
                     AND jsonb_array_length(body#>'{metadata,scope}')=1""",
                    (head.space_id, sorted(predicates), query.scope_axis, sorted(scopes)),
                ).fetchall()
            )
        elif query.details:
            details += admit(
                conn.execute(
                    """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
                     AND (body->>'subject_entity_id') COLLATE "C"<>ALL(%s::text[])
                     AND (body->>'predicate') COLLATE "C"=ANY(%s::text[])
                     AND jsonb_array_length(body#>'{metadata,scope}')>1""",
                    (head.space_id, sorted(subjects), sorted(query.details)),
                ).fetchall()
            )
        claims = {a.assertion_id: a for a in (*roots, *details)}
        return VisibleRecordFacts(head, tuple(claims[k] for k in sorted(claims)), frozenset(scopes))


@dataclass(frozen=True, slots=True)
class RecentRecordRelationshipQuery:
    candidate_limit: int
    detail_predicates: frozenset[str]


@dataclass(frozen=True, slots=True)
class VisibleRecentRecordRelationships:
    head: RecordHead
    relationships: tuple[ParsedAssertion, ...]
    details: tuple[ParsedAssertion, ...]


def read_visible_recent_record_relationships(
    database: PostgresDatabase,
    *,
    query: RecentRecordRelationshipQuery,
    request: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], RecentRecordRelationshipQuery, _Projection], bool],
) -> VisibleRecentRecordRelationships | None:
    """Admit a bounded sample of recently published relationships at the current pin.

    The newest 256 active assertion intervals supply at most 24 relationship
    candidates. Omitted or inadmissible rows confer no visibility. Fetch the
    requested endpoint details only for admitted links. Return None if complete
    endpoint details exceed the budget so callers never label from an arbitrary
    prefix of names or classifications.
    """
    if (
        type(query) is not RecentRecordRelationshipQuery
        or type(query.candidate_limit) is not int
        or not 1 <= query.candidate_limit <= 24
        or type(query.detail_predicates) is not frozenset
        or not 1 <= len(query.detail_predicates) <= 8
        or any(type(value) is not str or not value.strip() for value in query.detail_predicates)
    ):
        raise ValueError("expected bounded relationship and detail selectors")
    with _candidate_snapshot(
        _read_snapshot(database),
        authorize=lambda conn, selected: authorize(conn, query, selected),
        request=request,
        domain_policy=domain_policy,
        source_projection=source_projection,
    ) as (conn, head, projection):

        def admit(rows: list[dict[str, Any]]) -> tuple[ParsedAssertion, ...]:
            return _admit_rows(
                conn, head, rows, projection, domain_contract, semantic_profile,
                domain_policy, source_projection,
            )

        candidates = conn.execute(
            """WITH recent AS MATERIALIZED (
                SELECT record_id, body, start_at FROM dungeonmind.knowledge_record_versions
                WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
                ORDER BY start_at DESC, record_id LIMIT 256
            )
            SELECT record_id, body FROM recent
            WHERE body#>>'{value,kind}'='entity_ref'
            ORDER BY start_at DESC, record_id LIMIT %s""",
            (head.space_id, query.candidate_limit),
        ).fetchall()
        admitted = {claim.assertion_id: claim for claim in admit(candidates)}
        ids = (row["record_id"] for row in candidates)
        relationships = tuple(admitted[key] for key in ids if key in admitted)
        if not relationships:
            return VisibleRecentRecordRelationships(head, (), ())

        endpoints: set[str] = set()
        for claim in relationships:
            if not isinstance(claim.value, ParsedEntityRefValue):
                raise PersistenceIntegrityError("selected relationship lacks an entity endpoint")
            endpoints.update((claim.subject_entity_id, claim.value.entity_id))
        details = conn.execute(
            """SELECT record_id, body FROM dungeonmind.knowledge_record_versions
            WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
              AND (body->>'subject_entity_id') COLLATE "C"=ANY(%s::text[])
              AND (body->>'predicate') COLLATE "C"=ANY(%s::text[])
            LIMIT %s""",
            (head.space_id, sorted(endpoints), sorted(query.detail_predicates),
             _MAX_RECENT_RELATIONSHIP_DETAILS + 1),
        ).fetchall()
        if len(details) > _MAX_RECENT_RELATIONSHIP_DETAILS:
            return None
        return VisibleRecentRecordRelationships(head, relationships, admit(details))
