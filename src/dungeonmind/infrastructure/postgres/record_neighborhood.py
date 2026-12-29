"""Internal candidate selection. Neither row presence nor a match confers visibility."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.admission import (
    AlwaysAdmitPolicy,
    ClaimModeFilterPolicy,
    DomainAdmissionPolicy,
    ExcludeByAssertionIdPolicy,
    project_assertion_evidence,
)
from dungeonmind.application.vnext.builder import (
    NATIVE_AUDIENCE_GRAPH_SCHEMA,
    _parse_assertion_rows,
    _parse_evidence,
)
from dungeonmind.application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.record_add import AddLookup, RecordAdd, RecordLinkAdmissionDenied
from dungeonmind.application.vnext.records import ParsedAssertion, ParsedEntityRefValue
from dungeonmind.contracts.vnext.domain import (
    Assertion,
    AssertionMetadata,
    AssertionMetadataV2,
    AssertionV2,
    DomainContractDescriptor,
    Entity,
    EntityRefValue,
    SemanticProfileDescriptorV2,
)
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.errors import PersistenceIntegrityError

from ._record_validation import _validate_assertion_row
from ._selective_fact_cache import SelectiveFactCache
from .database import PostgresDatabase, _ScopedReadTransactions
from .record_connected import ConnectedCreation
from .record_head import RecordHead, _read_record_head
from .record_literal import _literal_candidates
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


def _endpoint_witness_assertions(
    conn: Connection[Any], space_id: str, ids: frozenset[str], predicate: str
) -> list[dict[str, Any]]:
    """Read explicit visibility witnesses and every directed link within the selection."""
    return conn.execute(
        """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%(space)s AND kind='assertions' AND end_at IS NULL
             AND (body->>'subject_entity_id') COLLATE "C" = ANY(%(ids)s::text[])
             AND ((body->>'predicate') COLLATE "C" = %(predicate)s
                  OR (body#>>'{value,kind}'='entity_ref'
                      AND (body#>>'{value,entity_id}') COLLATE "C" = ANY(%(ids)s::text[])))""",
        {"space": space_id, "ids": sorted(ids), "predicate": predicate},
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


def _candidate_facts(
    conn: Connection[Any],
    head: RecordHead,
    rows: list[dict[str, Any]],
    *,
    audience: bool,
    event: int | None = None,
    extra_evidence: frozenset[str] = frozenset(),
    fact_cache: SelectiveFactCache | None = None,
) -> _Facts:
    model = AssertionV2 if audience else Assertion
    claims = []
    entities = set()
    refs = set(extra_evidence)
    pin = (head.space_id, head.revision_id)
    family = "record-assertion-v2" if audience else "record-assertion-v1"
    seals: dict[str, str] = {}
    sizes: dict[str, int] = {}
    reused: dict[str, ParsedAssertion] = {}
    if fact_cache is not None:
        # Seal the actual returned body, never just the ID or publication.
        for row in rows:
            key = row["record_id"]
            if key in seals:
                raise PersistenceIntegrityError("duplicate assertion record")
            wire = json.dumps(row["body"], ensure_ascii=False, allow_nan=False).encode()
            seals[key] = sha256(wire).hexdigest()
            sizes[key] = len(wire)
        hits = fact_cache._read(pin, family, tuple(seals), seals)
        for key, hit in hits.items():
            if not isinstance(hit, ParsedAssertion) or hit.assertion_id != key:
                raise PersistenceIntegrityError("cached assertion identity drift")
            reused[key] = hit
            entities.add(hit.subject_entity_id)
            if isinstance(hit.value, ParsedEntityRefValue):
                entities.add(hit.value.entity_id)
            refs.update(hit.metadata.evidence_ref_ids)
    metadata: dict[str, AssertionMetadata | AssertionMetadataV2] = {}
    for row in rows:
        if row["record_id"] in reused:
            continue
        claim = _validate_assertion_row(model, row["body"], metadata)
        if claim.assertion_id != row["record_id"]:
            raise PersistenceIntegrityError("incident assertion identity drift")
        claims.append(claim)
        entities.add(claim.subject_entity_id)
        if isinstance(claim.value, EntityRefValue):
            entities.add(claim.value.entity_id)
        refs.update(claim.metadata.evidence_ref_ids)

    def dependencies(kind: str, keys: set[str]) -> list[dict[str, Any]]:
        if not keys:
            return []
        if event is not None:
            return conn.execute(
                """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind=%s AND record_id=ANY(%s::text[])
                     AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
                (head.space_id, kind, sorted(keys), event, event),
            ).fetchall()
        return conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind=%s AND end_at IS NULL AND record_id=ANY(%s::text[])""",
            (head.space_id, kind, sorted(keys)),
        ).fetchall()

    present = set()
    for row in dependencies("entities", entities):
        entity = Entity.model_validate(row["body"])
        if entity.entity_id != row["record_id"]:
            raise PersistenceIntegrityError("endpoint identity drift")
        present.add(entity.entity_id)
    evidence = {}
    for row in dependencies("evidence", refs):
        ref = EvidenceRefV3.model_validate(row["body"])
        if ref.evidence_ref_id != row["record_id"]:
            raise PersistenceIntegrityError("endpoint evidence identity drift")
        evidence[ref.evidence_ref_id] = _parse_evidence(ref)
    if entities != present or refs != evidence.keys():
        raise PersistenceIntegrityError("incomplete endpoint dependencies")
    # Check current dependencies even on a hit, including support roles.
    for hit in reused.values():
        for group in hit.metadata.evidence_groups or ():
            if not any(evidence[ref].evidence_role == "support" for ref in group):
                raise PersistenceIntegrityError("independent group without support evidence")
    parsed = _parse_assertion_rows(claims, present, evidence, audience_schema=audience)
    if fact_cache is not None:
        fact_cache._remember(
            pin, family, {key: (fact, sizes[key]) for key, fact in parsed.items()}, seals
        )
        parsed.update(reused)
        parsed = {row["record_id"]: parsed[row["record_id"]] for row in rows}
    return _Facts(
        head.space_id,
        head.revision_id,
        head.domain_contract_ref,
        head.semantic_profile_ref,
        parsed,
        evidence,
    )


_Projection = ProjectionRequest | ProjectionRequestV2


@contextmanager
def _read_snapshot(database: PostgresDatabase) -> Iterator[Connection[Any]]:
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield conn


def _require_local_policy(
    domain_policy: DomainAdmissionPolicy, source_projection: NativeSourceReadProjection
) -> None:
    # A custom policy can inspect the entire provenance snapshot. A subset
    # could then change its answer and expose an otherwise hidden endpoint.
    if type(domain_policy) not in (
        AlwaysAdmitPolicy,
        ExcludeByAssertionIdPolicy,
        ClaimModeFilterPolicy,
    ):
        raise ValueError("selection requires an assertion-local policy")
    if not callable(source_projection):
        raise ValueError("source projection required")


def _selection_head(conn: Connection[Any], projection: _Projection) -> RecordHead:
    head = _read_record_head(conn, projection.space_id, projection.revision_id)
    audience = isinstance(projection, ProjectionRequestV2)
    if head.graph_schema != (
        NATIVE_AUDIENCE_GRAPH_SCHEMA if audience else NATIVE_VNEXT_GRAPH_SCHEMA
    ):
        raise PersistenceIntegrityError("record projection schema mismatch")
    return head


@contextmanager
def _candidate_snapshot(
    transaction: AbstractContextManager[Connection[Any]],
    *,
    authorize: Callable[[Connection[Any], _Projection], bool],
    request: _Projection,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
) -> Iterator[tuple[Connection[Any], RecordHead, _Projection]]:
    projection = type(request).model_validate(request.model_dump(mode="json"))
    if not projection.revision_id:
        raise ValueError("expected pinned selection")
    _require_local_policy(domain_policy, source_projection)
    with transaction as conn:
        if authorize(conn, projection.model_copy(deep=True)) is not True:
            raise PermissionError("record selection denied")
        yield conn, _selection_head(conn, projection), projection


def _admitted_candidates(
    transaction: AbstractContextManager[Connection[Any]],
    *,
    select: Callable[[Connection[Any], str], list[dict[str, Any]]],
    authorize: Callable[[Connection[Any], _Projection], bool],
    request: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
) -> tuple[RecordHead, tuple[ParsedAssertion, ...]]:
    with _candidate_snapshot(
        transaction,
        authorize=authorize,
        request=request,
        domain_policy=domain_policy,
        source_projection=source_projection,
    ) as (conn, head, projection):
        return head, _admit_rows(
            conn,
            head,
            select(conn, head.space_id),
            projection,
            domain_contract,
            semantic_profile,
            domain_policy,
            source_projection,
        )


def _admit_rows(
    conn: Connection[Any],
    head: RecordHead,
    rows: list[dict[str, Any]],
    projection: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
) -> tuple[ParsedAssertion, ...]:
    """The caller owns the authorized snapshot and checks policy locality."""
    audience = isinstance(projection, ProjectionRequestV2)
    facts = _candidate_facts(conn, head, rows, audience=audience)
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
    evidence = dict(admitted.independent_evidence)
    return tuple(
        project_assertion_evidence(facts.assertions[key], evidence)
        for key in admitted.admitted_assertion_ids
    )


@dataclass(frozen=True, slots=True)
class VisibleRecordLiteral:
    head: RecordHead
    matched: bool


def read_visible_record_literal(
    database: PostgresDatabase,
    *,
    predicate: str,
    value: str,
    request: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], str, str, _Projection], bool],
) -> VisibleRecordLiteral:
    """Match a trimmed spelling against admitted string literals at a pinned current head."""
    if any(not isinstance(x, str) or not x.strip() or x != x.strip() for x in (predicate, value)):
        raise ValueError("expected a predicate and trimmed literal")
    head, claims = _admitted_candidates(
        _read_snapshot(database),
        select=lambda conn, space: _literal_candidates(conn, space, predicate, value),
        authorize=lambda conn, projection: authorize(conn, predicate, value, projection),
        request=request,
        domain_contract=domain_contract,
        semantic_profile=semantic_profile,
        domain_policy=domain_policy,
        source_projection=source_projection,
    )
    return VisibleRecordLiteral(head, bool(claims))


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
    visibility_witness_predicate: str | None = None,
) -> VisibleRecordEndpoints:
    """Return requested visible IDs and admitted links wholly inside the selection.

    A host with a source projection that treats each source independently
    of the rest of the batch may provide a predicate as a visibility hint.
    Unproven membership falls back to complete incident admission.
    """
    return _selected_endpoints(
        _read_snapshot(database),
        entity_ids=entity_ids,
        request=request,
        domain_contract=domain_contract,
        semantic_profile=semantic_profile,
        domain_policy=domain_policy,
        source_projection=source_projection,
        authorize=authorize,
        visibility_witness_predicate=visibility_witness_predicate,
    )


def _selected_endpoints(
    transaction: AbstractContextManager[Connection[Any]],
    *,
    entity_ids: frozenset[str],
    request: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], frozenset[str], _Projection], bool],
    visibility_witness_predicate: str | None,
) -> VisibleRecordEndpoints:
    ids = frozenset(entity_ids)
    if not ids or any(not isinstance(x, str) or not x.strip() for x in ids):
        raise ValueError("expected pinned endpoint selection")
    if visibility_witness_predicate is not None and (
        not visibility_witness_predicate
        or visibility_witness_predicate != visibility_witness_predicate.strip()
    ):
        raise ValueError("expected a nonempty visibility witness predicate")

    with _candidate_snapshot(
        transaction,
        authorize=lambda conn, projection: authorize(conn, ids, projection),
        request=request,
        domain_policy=domain_policy,
        source_projection=source_projection,
    ) as (conn, head, projection):
        def admit_endpoints(rows: list[dict[str, Any]]) -> VisibleRecordEndpoints:
            claims = _admit_rows(
                conn, head, rows, projection, domain_contract, semantic_profile, domain_policy,
                source_projection,
            )
            return _visible_endpoints(head, ids, claims)

        if visibility_witness_predicate is not None:
            rows = _endpoint_witness_assertions(
                conn, head.space_id, ids, visibility_witness_predicate
            )
            witnesses = admit_endpoints(rows)
            if witnesses.entity_ids == ids:
                return witnesses
        return admit_endpoints(_incident_assertions(conn, head.space_id, ids))


def _visible_endpoints(
    head: RecordHead, ids: frozenset[str], claims: tuple[ParsedAssertion, ...]
) -> VisibleRecordEndpoints:
    visible = set()
    links = []
    for assertion in claims:
        subject = assertion.subject_entity_id
        if subject in ids:
            visible.add(subject)
        if isinstance(assertion.value, ParsedEntityRefValue):
            target = assertion.value.entity_id
            if target in ids:
                visible.add(target)
                if subject in ids:
                    links.append(
                        DirectedRecordLink(
                            assertion.assertion_id, subject, assertion.predicate, target
                        )
                    )
    return VisibleRecordEndpoints(head, frozenset(visible), tuple(links))


@dataclass(frozen=True, slots=True)
class RecordLinkAdmission:
    """Host scope and duplicate policy for a single new directed relationship."""

    request: _Projection
    domain_policy: DomainAdmissionPolicy
    source_projection: NativeSourceReadProjection
    authorize: Callable[[Connection[Any], frozenset[str], _Projection], bool]
    allow_links: Callable[[tuple[DirectedRecordLink, ...]], bool]
    # Only for a source projection that treats each source independently.
    visibility_witness_predicate: str | None = None

    def check_locked(
        self,
        conn: Connection[Any],
        plan: RecordAdd,
        domain: DomainContractDescriptor,
        profile: SemanticProfileDescriptorV2,
    ) -> None:
        """Only called for an absent publication under the epoch and space locks."""
        revision = plan.revision
        if (
            self.request.space_id != revision.space_id
            or self.request.revision_id != revision.parent_revision_id
            or len(plan.rows) != 1
            or plan.rows[0][0] != "assertions"
        ):
            raise ValueError("expected one link at the reviewed parent")
        model = AssertionV2 if revision.graph_schema == NATIVE_AUDIENCE_GRAPH_SCHEMA else Assertion
        claim = model.model_validate_json(plan.rows[0][2])
        if not isinstance(claim.value, EntityRefValue):
            raise ValueError("expected a directed link")
        ids = frozenset((claim.subject_entity_id, claim.value.entity_id))
        selected = _selected_endpoints(
            nullcontext(conn),
            entity_ids=ids,
            request=self.request,
            domain_contract=domain,
            semantic_profile=profile,
            domain_policy=self.domain_policy,
            source_projection=self.source_projection,
            authorize=self.authorize,
            visibility_witness_predicate=self.visibility_witness_predicate,
        )
        if selected.entity_ids != ids or self.allow_links(selected.links) is not True:
            raise RecordLinkAdmissionDenied("record link no longer admitted")


@dataclass(frozen=True, slots=True)
class RecordConnectedAdmission:
    """Admit the one existing endpoint of a reviewed creation under the writer locks."""

    intent: ConnectedCreation
    request: _Projection
    domain_policy: DomainAdmissionPolicy
    source_projection: NativeSourceReadProjection
    authorize: Callable[[Connection[Any], frozenset[str], _Projection], bool]
    # Only for a source projection that treats each source independently.
    visibility_witness_predicate: str | None = None

    def check_locked(
        self,
        conn: Connection[Any],
        plan: RecordAdd,
        domain: DomainContractDescriptor,
        profile: SemanticProfileDescriptorV2,
    ) -> None:
        revision = plan.revision
        if (
            self.request.space_id != revision.space_id
            or self.request.revision_id != revision.parent_revision_id
        ):
            raise ValueError("expected connected creation at the reviewed parent")
        model = AssertionV2 if revision.graph_schema == NATIVE_AUDIENCE_GRAPH_SCHEMA else Assertion
        entities = [key for kind, key, _ in plan.rows if kind == "entities"]
        claims = [
            model.model_validate_json(body) for kind, _, body in plan.rows if kind == "assertions"
        ]
        if len(entities) != 1 or len(claims) + 1 != len(plan.rows):
            raise PersistenceIntegrityError("expected one new object and its claims")
        self.intent.verify(entities[0], claims)
        ids = frozenset({self.intent.existing_id})
        selected = _selected_endpoints(
            nullcontext(conn),
            entity_ids=ids,
            request=self.request,
            domain_contract=domain,
            semantic_profile=profile,
            domain_policy=self.domain_policy,
            source_projection=self.source_projection,
            authorize=self.authorize,
            visibility_witness_predicate=self.visibility_witness_predicate,
        )
        if selected.entity_ids != ids:
            raise RecordLinkAdmissionDenied("record link no longer admitted")


@dataclass(frozen=True, slots=True)
class RecordTargetAdmission:
    """One new object with reviewed outbound links to independently supported targets."""

    targets: frozenset[tuple[str, str]]  # (relationship predicate, existing target ID)
    required_predicate: str
    request: _Projection
    domain_policy: DomainAdmissionPolicy
    source_projection: NativeSourceReadProjection
    authorize: Callable[[Connection[Any], frozenset[tuple[str, str]], str, _Projection], bool]

    def _check(
        self,
        conn: Connection[Any],
        space: str,
        revision: str,
        ids: frozenset[str],
        domain: DomainContractDescriptor,
        profile: SemanticProfileDescriptorV2,
    ) -> None:
        targets = frozenset(self.targets)
        predicate = self.required_predicate
        if (
            self.request.space_id != space
            or self.request.revision_id != revision
            or not predicate.strip()
            or not targets
            or any(not edge.strip() or not key.strip() for edge, key in targets)
            or ids != {key for _, key in targets}
        ):
            raise ValueError("target selection differs from reviewed parent or endpoints")

        def select(current: Connection[Any], selected_space: str) -> list[dict[str, Any]]:
            return current.execute(
                """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
                     AND (body->>'subject_entity_id') COLLATE "C" = ANY(%s::text[])
                     AND (body->>'predicate') COLLATE "C" = %s""",
                (selected_space, sorted(ids), predicate),
            ).fetchall()

        _, admitted = _admitted_candidates(
            nullcontext(conn),
            select=select,
            authorize=lambda current, scope: self.authorize(current, targets, predicate, scope),
            request=self.request,
            domain_contract=domain,
            semantic_profile=profile,
            domain_policy=self.domain_policy,
            source_projection=self.source_projection,
        )
        if {row.subject_entity_id for row in admitted if row.predicate == predicate} != ids:
            raise RecordLinkAdmissionDenied("required target support unavailable")

    def check_selection(
        self,
        conn: Connection[Any],
        lookup: AddLookup,
        domain: DomainContractDescriptor,
        profile: SemanticProfileDescriptorV2,
    ) -> None:
        """Call inside the host's authorized preparation lookup on the same snapshot."""
        self._check(conn, lookup.space_id, lookup.revision_id, lookup.entity_ids, domain, profile)

    def check_locked(
        self,
        conn: Connection[Any],
        plan: RecordAdd,
        domain: DomainContractDescriptor,
        profile: SemanticProfileDescriptorV2,
    ) -> None:
        """Check every changed row and the entire set of targets before insertion."""
        revision = plan.revision
        model = AssertionV2 if revision.graph_schema == NATIVE_AUDIENCE_GRAPH_SCHEMA else Assertion
        created = [key for kind, key, _ in plan.rows if kind == "entities"]
        claims = [
            model.model_validate_json(body) for kind, _, body in plan.rows if kind == "assertions"
        ]
        if (
            len(created) != 1
            or len(claims) + 1 != len(plan.rows)
            or any(claim.subject_entity_id != created[0] for claim in claims)
        ):
            raise PersistenceIntegrityError("expected one new subject and its claims")
        edges = [
            (claim.predicate, claim.value.entity_id)
            for claim in claims
            if isinstance(claim.value, EntityRefValue)
        ]
        ids = frozenset(target for _, target in edges)
        if (
            created[0] in ids
            or len(edges) >= len(claims)
            or len(edges) != len(self.targets)
            or frozenset(edges) != self.targets
        ):
            raise PersistenceIntegrityError("outbound links differ from reviewed targets")
        self._check(conn, revision.space_id, revision.parent_revision_id, ids, domain, profile)
