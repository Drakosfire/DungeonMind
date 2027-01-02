"""Pinned fact selection for projections over typed roots and their endpoints."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal

from psycopg import Connection
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, DomainAdmissionPolicy
from dungeonmind.application.vnext.records import (
    ParsedAssertion,
    ParsedEntityRefValue,
    ParsedLiteralValue,
)
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_display import _display_projection_readable, _parse_display_rows
from .record_head import RecordHead
from .record_neighborhood import _admit_rows, _candidate_snapshot, _read_snapshot
from .vnext_sources import NativeSourceReadProjection

_Projection = ProjectionRequest | ProjectionRequestV2
_MAX_RECENT_RELATIONSHIP_DETAILS = 256
_ROOT_FACT_FILTER = """
    WHERE record.space_id=%(space)s AND record.kind='assertions' AND record.end_at IS NULL
      AND ((record.body->>'predicate') COLLATE "C"=ANY(%(predicates)s::text[])
        OR ((record.body->>'predicate') COLLATE "C"=%(term_predicate)s
            AND record.body#>>'{value,kind}'='term_ref'
            AND (record.body#>>'{value,term}') COLLATE "C"=ANY(%(terms)s::text[])))
"""
_ROOT_METADATA_FILTER = " AND record.body#>'{metadata,domain_metadata}' @> %(metadata)s::jsonb"
_ROOT_FACT_ROWS = """
    SELECT record.record_id, record.body FROM dungeonmind.knowledge_record_versions AS record
"""
_ROOT_FACT_TEXT_ROWS = """
    SELECT record.record_id,
           CASE WHEN display.record_id IS NULL THEN record.body END AS body,
           display.projection - 'metadata' AS projection,
           CASE WHEN display.record_id IS NOT NULL
             THEN record.body->>'metadata' END AS metadata_text,
           CASE WHEN display.projection->>'predicate'=ANY(%(text_predicates)s::text[])
             THEN display.literal_text END AS label
      FROM dungeonmind.knowledge_record_versions AS record
      LEFT JOIN dungeonmind.knowledge_assertion_display_versions AS display
        ON display.space_id=record.space_id AND display.kind=record.kind
       AND display.record_id=record.record_id AND display.start_at=record.start_at
       AND display.projection_version=1
"""
_OMITTED_LITERAL = ParsedLiteralValue(value=None, canonical_json_text="null")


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
    literal_text_predicates: frozenset[str] | None = None
    root_subjects: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class VisibleRecordFacts:
    head: RecordHead
    assertions: tuple[ParsedAssertion, ...]
    scopes: frozenset[str]


def _fact_root_rows(
    conn: Connection[Any],
    head: RecordHead,
    query: RecordFactQuery,
    policy: DomainAdmissionPolicy,
    *,
    audience: bool,
) -> list[dict[str, Any]]:
    parameters: dict[str, Any] = {
        "space": head.space_id,
        "predicates": sorted(query.predicates),
        "term_predicate": query.term_predicate,
        "terms": sorted(query.terms),
    }
    where = _ROOT_FACT_FILTER
    if query.root_subjects is not None:
        if not query.root_subjects:
            return []
        parameters["root_subjects"] = sorted(query.root_subjects)
        where += """
          AND (record.body->>'subject_entity_id') COLLATE "C"=ANY(%(root_subjects)s::text[])
        """
    if query.root_metadata_schema is not None:
        # Canonical records serialize DomainMetadataEntry.schema_term as "schema".
        parameters["metadata"] = Jsonb([{"schema": query.root_metadata_schema}])
        where += _ROOT_METADATA_FILTER
    if (
        query.literal_text_predicates is None
        or type(policy) is not AlwaysAdmitPolicy
        or not _display_projection_readable(conn)
    ):
        return conn.execute(_ROOT_FACT_ROWS + where, parameters).fetchall()
    parameters["text_predicates"] = sorted(query.literal_text_predicates)
    rows = conn.execute(_ROOT_FACT_TEXT_ROWS + where, parameters).fetchall()
    # The projection narrows only the value. Keep exact canonical metadata for fact consumers.
    _parse_display_rows(rows, audience=audience, defer_payload_hash=True)
    return rows


def _project_fact_text(
    claims: tuple[ParsedAssertion, ...], predicates: frozenset[str]
) -> tuple[ParsedAssertion, ...]:
    # Canonical fallbacks and details pass full values through admission before projection.
    return tuple(
        replace(claim, value=_OMITTED_LITERAL)
        if isinstance(claim.value, ParsedLiteralValue) and claim.value.value is not None
        and (claim.predicate not in predicates or not isinstance(claim.value.value, str))
        else claim
        for claim in claims
    )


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
    optional metadata schema and exact subject set limit roots before
    admission. An empty root subject set selects no roots. The separate
    detail selector and scope discovery keep their existing behavior. Only
    admitted roots expand the authorized subjects. Scope discovery includes
    even scopes with no visible roots, without returning unrelated details.
    The multiple-scope detail mode returns admitted details with more than
    one scope binding, even for an unselected subject, instead of discovering
    scope values. A catalog can check whether it can represent all applicable
    detail scopes without materializing every unrelated detail.
    An explicit literal text selection retains strings for those predicates.
    Other literals retain their kind with a null value. Metadata, entity and
    term references are complete. The default returns all literal values.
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
    text_predicates = query.literal_text_predicates
    if text_predicates is not None and (
        type(text_predicates) is not frozenset
        or any(
            type(term) is not str or not term or term != term.strip() for term in text_predicates
        )
    ):
        raise ValueError("expected exact literal text predicates")
    root_schema = query.root_metadata_schema
    if root_schema is not None and (
        type(root_schema) is not str or not root_schema or root_schema != root_schema.strip()
    ):
        raise ValueError("expected an exact root metadata schema")
    root_subjects = query.root_subjects
    if root_subjects is not None and (
        type(root_subjects) is not frozenset
        or any(
            type(subject) is not str or not subject or subject != subject.strip()
            for subject in root_subjects
        )
    ):
        raise ValueError("expected exact root subjects")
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

        roots = admit(_fact_root_rows(
            conn, head, query, domain_policy, audience=isinstance(projection, ProjectionRequestV2),
        ))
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
        ordered = tuple(claims[k] for k in sorted(claims))
        if text_predicates is not None:
            ordered = _project_fact_text(ordered, text_predicates)
        return VisibleRecordFacts(head, ordered, frozenset(scopes))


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
