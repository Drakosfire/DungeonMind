"""Internal candidate selection. Neither row presence nor a match confers visibility."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.admission import (
    AlwaysAdmitPolicy,
    ClaimModeFilterPolicy,
    DomainAdmissionPolicy,
    ExcludeByAssertionIdPolicy,
)
from dungeonmind.application.vnext.builder import (
    NATIVE_AUDIENCE_GRAPH_SCHEMA,
    _parse_assertion_rows,
    _parse_evidence,
)
from dungeonmind.application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.records import ParsedEntityRefValue
from dungeonmind.contracts.vnext.domain import (
    Assertion,
    AssertionV2,
    DomainContractDescriptor,
    Entity,
    EntityRefValue,
    SemanticProfileDescriptorV2,
)
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_head import RecordHead, _read_record_head
from .record_object import _Facts
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView

# Separate probes let PostgreSQL use the two partial indexes even for a generic
# prepared plan. Omit incoming hits already selected by subject, including loops.
_INCIDENT_ASSERTIONS = """
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind='assertions' AND end_at IS NULL
      AND (body->>'subject_entity_id') COLLATE "C" = ANY(%(ids)s::text[])
    UNION ALL
    SELECT record_id,body FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind='assertions' AND end_at IS NULL
      AND body#>>'{value,kind}'='entity_ref'
      AND (body#>>'{value,entity_id}') COLLATE "C" = ANY(%(ids)s::text[])
      AND ((body->>'subject_entity_id') COLLATE "C" = ANY(%(ids)s::text[])) IS NOT TRUE
"""


def _incident_assertions(
    conn: Connection[Any], space_id: str, entity_ids: frozenset[str]
) -> list[dict[str, Any]]:
    """Caller owns the authorized, pinned current read and must validate and admit these rows."""
    if not entity_ids:
        return []
    return conn.execute(
        _INCIDENT_ASSERTIONS, {"space": space_id, "ids": sorted(entity_ids)}
    ).fetchall()


@dataclass(frozen=True, slots=True)
class DirectedRecordLink:
    assertion_id: str
    source_id: str
    predicate: str
    target_id: str


@dataclass(frozen=True, slots=True)
class VisibleRecordEndpoints:
    head: RecordHead
    entity_ids: frozenset[str]
    links: tuple[DirectedRecordLink, ...]


def _endpoint_facts(
    conn: Connection[Any], head: RecordHead, ids: frozenset[str], *, audience: bool
) -> _Facts:
    model = AssertionV2 if audience else Assertion
    claims = []
    entities = set()
    refs = set()
    for row in _incident_assertions(conn, head.space_id, ids):
        claim = model.model_validate(row["body"])
        if claim.assertion_id != row["record_id"]:
            raise PersistenceIntegrityError("incident assertion identity drift")
        claims.append(claim)
        entities.add(claim.subject_entity_id)
        if isinstance(claim.value, EntityRefValue):
            entities.add(claim.value.entity_id)
        refs.update(claim.metadata.evidence_ref_ids)

    def current(kind: str, keys: set[str]) -> list[dict[str, Any]]:
        if not keys:
            return []
        return conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind=%s AND end_at IS NULL AND record_id=ANY(%s::text[])""",
            (head.space_id, kind, sorted(keys)),
        ).fetchall()

    present = set()
    for row in current("entities", entities):
        entity = Entity.model_validate(row["body"])
        if entity.entity_id != row["record_id"]:
            raise PersistenceIntegrityError("endpoint identity drift")
        present.add(entity.entity_id)
    evidence = {}
    for row in current("evidence", refs):
        ref = EvidenceRefV3.model_validate(row["body"])
        if ref.evidence_ref_id != row["record_id"]:
            raise PersistenceIntegrityError("endpoint evidence identity drift")
        evidence[ref.evidence_ref_id] = _parse_evidence(ref)
    if entities != present or refs != evidence.keys():
        raise PersistenceIntegrityError("incomplete endpoint dependencies")
    return _Facts(
        head.space_id,
        head.revision_id,
        head.domain_contract_ref,
        head.semantic_profile_ref,
        _parse_assertion_rows(claims, present, evidence, audience_schema=audience),
        evidence,
    )


_Projection = ProjectionRequest | ProjectionRequestV2


def read_visible_record_endpoints(
    database: PostgresDatabase,
    *,
    entity_ids: frozenset[str],
    request: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], frozenset[str], _Projection], bool],
) -> VisibleRecordEndpoints:
    """Return only requested visible IDs and admitted links wholly inside the selection."""
    ids = frozenset(entity_ids)
    projection = type(request).model_validate(request.model_dump(mode="json"))
    if (
        not projection.revision_id
        or not ids
        or any(not isinstance(x, str) or not x.strip() for x in ids)
    ):
        raise ValueError("expected pinned endpoint selection")
    # A custom policy can inspect the entire provenance snapshot. A subset
    # could then change its answer and expose an otherwise hidden endpoint.
    if type(domain_policy) not in (
        AlwaysAdmitPolicy,
        ExcludeByAssertionIdPolicy,
        ClaimModeFilterPolicy,
    ):
        raise ValueError("endpoint selection requires an assertion-local policy")
    if not callable(source_projection):
        raise ValueError("source projection required")
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, ids, projection.model_copy(deep=True)) is not True:
            raise PermissionError("endpoint selection denied")
        head = _read_record_head(conn, projection.space_id, projection.revision_id)
        audience = isinstance(projection, ProjectionRequestV2)
        if head.graph_schema != (
            NATIVE_AUDIENCE_GRAPH_SCHEMA if audience else NATIVE_VNEXT_GRAPH_SCHEMA
        ):
            raise PersistenceIntegrityError("endpoint projection schema mismatch")
        facts = _endpoint_facts(conn, head, ids, audience=audience)
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), head.space_id, head.source_epoch, source_projection
        )
        context = KnowledgeReadContext(
            parsed=facts,
            request=projection,
            domain_contract=domain_contract,
            semantic_profile=semantic_profile,
            domain_policy=domain_policy,
            source_reader=view,
        )
        admitted = context.admit_candidates(tuple(facts.assertions))
        visible = set()
        links = []
        for key in admitted.admitted_assertion_ids:
            assertion = facts.assertions[key]
            subject = assertion.subject_entity_id
            if subject in ids:
                visible.add(subject)
            if isinstance(assertion.value, ParsedEntityRefValue):
                target = assertion.value.entity_id
                if target in ids:
                    visible.add(target)
                    if subject in ids:
                        links.append(DirectedRecordLink(key, subject, assertion.predicate, target))
        return VisibleRecordEndpoints(head, frozenset(visible), tuple(links))
