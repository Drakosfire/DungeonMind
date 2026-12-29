"""Exact and complete entity reads over one pinned KnowledgeReadContext."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from dungeonmind.contracts.vnext.projection import ProjectionRequest
from dungeonmind.domain.canonical import canonical_sha256

from .admission import (
    AlwaysAdmitPolicy,
    collect_evidence_dependencies,
    collect_evidence_ref_dependencies,
    evidence_refs_pass,
    project_assertion_evidence,
    visibility_visible,
)
from .errors import EntityReadIntegrityError
from .model import _alias_policy_payload
from .provenance import (
    KnowledgeProvenanceSnapshot,
    _batch_provenance_projector,
    validate_provenance_snapshot_integrity,
)
from .read_context import KnowledgeReadContext
from .records import (
    ParsedAssertion,
    ParsedEntity,
    ParsedEntityRefValue,
    ParsedEvidenceRef,
    ParsedIdentityAlias,
    ParsedKnowledgeRevisionIdentity,
)

ENTITY_READ_PARTIAL_REASONS = frozenset({"support_unavailable", "result_truncated"})


def _dedupe_sorted(ids: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted(set(ids)))


@dataclass(frozen=True, slots=True)
class EntityReadIdentity:
    space_id: str
    revision_id: str
    entity_id: str
    domain_contract_id: str
    domain_contract_revision: str
    semantic_profile_id: str
    semantic_profile_revision: str


@dataclass(frozen=True, slots=True)
class EntityReadCompleteness:
    status: Literal["complete", "partial"]
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.status == "complete":
            if self.reason is not None:
                raise EntityReadIntegrityError(
                    "complete entity read cannot carry a partial reason"
                )
            return
        if self.reason is None:
            raise EntityReadIntegrityError("partial entity read requires an explicit reason")
        if self.reason not in ENTITY_READ_PARTIAL_REASONS:
            raise EntityReadIntegrityError(
                f"unknown partial completeness reason: {self.reason}"
            )


@dataclass(frozen=True, slots=True)
class EntityReadWorkCounts:
    entity_lookups: int
    subject_assertion_candidates: int
    incoming_entity_ref_candidates: int
    outgoing_entity_ref_candidates: int
    deduped_candidate_assertions: int
    assertions_evaluated: int
    policy_evaluations: int
    endpoint_entity_lookups: int
    evidence_ids_returned: int
    artifact_ids_requested: int
    revision_ids_requested: int
    provenance_snapshot_calls: int
    alias_candidates: int
    aliases_returned: int
    alias_evidence_ids_consulted: int


@dataclass(frozen=True, slots=True)
class EntityReadSourceArtifact:
    source_artifact_id: str
    status: str
    current_revision_id: str | None
    source_classification: str
    authority: str


@dataclass(frozen=True, slots=True)
class EntityReadSourceRevision:
    source_revision_id: str
    source_artifact_id: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class EntityListResult:
    """All entities with admitted assertion presence in one exact read context.

    Endpoint presence does not admit the endpoint's other facts or aliases.
    Completeness concerns this finite revision/request, never the whole corpus.
    """

    identity: ParsedKnowledgeRevisionIdentity
    request_sha256: str
    entities: tuple[ParsedEntity, ...]
    admitted_assertion_ids: tuple[str, ...]
    completeness: EntityReadCompleteness
    result_digest: str


@dataclass(frozen=True, slots=True)
class EntityListRows:
    """Admitted catalogue rows for a consumer that owns its response format."""

    identity: ParsedKnowledgeRevisionIdentity
    entities: tuple[ParsedEntity, ...]
    admitted_assertion_ids: tuple[str, ...]
    completeness: EntityReadCompleteness
    assertions: tuple[ParsedAssertion, ...]


@dataclass(frozen=True, slots=True)
class EntityListWithSupportResult:
    """Authorized bulk graph membership and its reachable provenance."""

    listing: EntityListResult
    assertions: tuple[ParsedAssertion, ...]
    aliases: tuple[ParsedIdentityAlias, ...]
    evidence: tuple[ParsedEvidenceRef, ...]
    source_artifacts: tuple[EntityReadSourceArtifact, ...]
    source_revisions: tuple[EntityReadSourceRevision, ...]


@dataclass(frozen=True, slots=True)
class EntityLookupResult:
    identity: EntityReadIdentity
    found: bool
    entity: ParsedEntity | None
    assertions: tuple[ParsedAssertion, ...]
    evidence: tuple[ParsedEvidenceRef, ...]
    source_artifacts: tuple[EntityReadSourceArtifact, ...]
    source_revisions: tuple[EntityReadSourceRevision, ...]
    completeness: EntityReadCompleteness
    work: EntityReadWorkCounts
    result_digest: str


@dataclass(frozen=True, slots=True)
class CompleteEntityLookupResult(EntityLookupResult):
    related_entities: tuple[ParsedEntity, ...]
    aliases: tuple[ParsedIdentityAlias, ...]


@dataclass(frozen=True, slots=True)
class EntityClaimsResult:
    """Admitted own and incoming claims for one exact entity."""

    identity: EntityReadIdentity
    found: bool
    assertions: tuple[ParsedAssertion, ...]
    completeness: EntityReadCompleteness


def _identity(context: KnowledgeReadContext, entity_id: str) -> EntityReadIdentity:
    parsed = context.parsed
    return EntityReadIdentity(
        space_id=parsed.space_id,
        revision_id=parsed.revision_id,
        entity_id=entity_id,
        domain_contract_id=parsed.domain_contract_ref.domain_id,
        domain_contract_revision=parsed.domain_contract_ref.domain_revision,
        semantic_profile_id=parsed.semantic_profile_ref.profile_id,
        semantic_profile_revision=parsed.semantic_profile_ref.profile_revision,
    )


def _empty_work(*, entity_lookups: int) -> EntityReadWorkCounts:
    return EntityReadWorkCounts(
        entity_lookups=entity_lookups,
        subject_assertion_candidates=0,
        incoming_entity_ref_candidates=0,
        outgoing_entity_ref_candidates=0,
        deduped_candidate_assertions=0,
        assertions_evaluated=0,
        policy_evaluations=0,
        endpoint_entity_lookups=0,
        evidence_ids_returned=0,
        artifact_ids_requested=0,
        revision_ids_requested=0,
        provenance_snapshot_calls=0,
        alias_candidates=0,
        aliases_returned=0,
        alias_evidence_ids_consulted=0,
    )


def _compute_result_digest(
    *,
    identity: EntityReadIdentity,
    found: bool,
    assertion_ids: tuple[str, ...],
    related_entity_ids: tuple[str, ...],
    aliases: tuple[ParsedIdentityAlias, ...],
    evidence: tuple[ParsedEvidenceRef, ...],
    source_artifacts: tuple[EntityReadSourceArtifact, ...],
    source_revisions: tuple[EntityReadSourceRevision, ...],
    completeness: EntityReadCompleteness,
) -> str:
    payload: dict[str, object] = {
            "space_id": identity.space_id,
            "revision_id": identity.revision_id,
            "entity_id": identity.entity_id,
            "found": found,
            "assertion_ids": list(assertion_ids),
            "related_entity_ids": list(related_entity_ids),
            "evidence": [
                {
                    "evidence_ref_id": item.evidence_ref_id,
                    "source_artifact_id": item.source_artifact_id,
                    "source_revision_id": item.source_revision_id,
                    "evidence_role": item.evidence_role,
                    "locator": item.locator,
                    "uri": item.uri,
                    "source_locator": item.source_locator,
                    "line_ref": item.line_ref,
                    "source_span_ref_id": item.source_span_ref_id,
                }
                for item in evidence
            ],
            "source_artifacts": [
                {
                    "source_artifact_id": item.source_artifact_id,
                    "status": item.status,
                    "current_revision_id": item.current_revision_id,
                    "source_classification": item.source_classification,
                    "authority": item.authority,
                }
                for item in source_artifacts
            ],
            "source_revisions": [
                {
                    "source_revision_id": item.source_revision_id,
                    "source_artifact_id": item.source_artifact_id,
                    "content_sha256": item.content_sha256,
                }
                for item in source_revisions
            ],
            "completeness": {"status": completeness.status, "reason": completeness.reason},
        }
    if aliases:
        payload["aliases"] = [
            {
                "alias_id": item.alias_id,
                "entity_id": item.entity_id,
                "alias_text": item.alias_text,
                **_alias_policy_payload(item),
                "evidence_ref_ids": list(item.evidence_ref_ids),
            }
            for item in aliases
        ]
    return canonical_sha256(payload)


def _as_provenance_snapshots(
    provenance: KnowledgeProvenanceSnapshot
    | Sequence[KnowledgeProvenanceSnapshot]
    | None,
) -> tuple[KnowledgeProvenanceSnapshot, ...]:
    if provenance is None:
        return ()
    if isinstance(provenance, KnowledgeProvenanceSnapshot):
        return (provenance,)
    return tuple(provenance)


def _support_for_evidence_ids(
    *,
    context: KnowledgeReadContext,
    evidence_ids: Sequence[str],
    provenance: KnowledgeProvenanceSnapshot | Sequence[KnowledgeProvenanceSnapshot] | None,
    integrity_error: type[Exception] = EntityReadIntegrityError,
) -> tuple[
    tuple[ParsedEvidenceRef, ...],
    tuple[EntityReadSourceArtifact, ...],
    tuple[EntityReadSourceRevision, ...],
]:
    parsed = context.parsed
    unique_evidence_ids = _dedupe_sorted(evidence_ids)
    evidence: list[ParsedEvidenceRef] = []
    artifact_ids: list[str] = []
    revision_ids: list[str] = []
    for evidence_id in unique_evidence_ids:
        record = parsed.get_evidence(evidence_id)
        if record is None:
            raise integrity_error(
                f"admitted assertion evidence missing from parsed revision: {evidence_id}"
            )
        evidence.append(record)
        artifact_ids.append(record.source_artifact_id)
        if record.source_revision_id is not None:
            revision_ids.append(record.source_revision_id)

    snapshots = _as_provenance_snapshots(provenance)
    artifacts: list[EntityReadSourceArtifact] = []
    revisions: list[EntityReadSourceRevision] = []
    for artifact_id in _dedupe_sorted(artifact_ids):
        artifact = None
        for snapshot in snapshots:
            artifact = snapshot._artifact_facts.get(artifact_id)
            if artifact is not None:
                break
        if artifact is None:
            continue
        artifacts.append(
            EntityReadSourceArtifact(
                source_artifact_id=artifact.source_artifact_id,
                status=artifact.status,
                current_revision_id=artifact.current_revision_id,
                source_classification=artifact.source_classification,
                authority=artifact.authority,
            )
        )
    for revision_id in _dedupe_sorted(revision_ids):
        revision = None
        for snapshot in snapshots:
            revision = snapshot._revision_facts.get(revision_id)
            if revision is not None:
                break
        if revision is None:
            continue
        revisions.append(
            EntityReadSourceRevision(
                source_revision_id=revision.source_revision_id,
                source_artifact_id=revision.source_artifact_id,
                content_sha256=revision.content_sha256,
            )
        )
    return tuple(evidence), tuple(artifacts), tuple(revisions)


def _authorize_aliases(
    *,
    context: KnowledgeReadContext,
    candidates: tuple[ParsedIdentityAlias, ...],
) -> tuple[
    tuple[ParsedIdentityAlias, ...],
    KnowledgeProvenanceSnapshot | None,
    int,
    int,
    int,
    int,
    int,
]:
    parsed = context.parsed
    request = context.request
    audience = frozenset(request.audience_labels)
    domain_contract = context.domain_contract
    declared_labels = frozenset(domain_contract.visibility_labels)
    if isinstance(request, ProjectionRequest):
        standing = frozenset(request.standing_selector)
        eligible = tuple(alias for alias in candidates if alias.standing in standing)
    else:
        eligible = tuple(
            alias for alias in candidates
            if alias.lifecycle == "active"
            and alias.visibility is not None
            and visibility_visible(
                alias.visibility, audience=audience, declared_labels=declared_labels
            )
        )
    evidence_ids = _dedupe_sorted(
        [
            evidence_id
            for alias in eligible
            for evidence_id in alias.evidence_ref_ids
        ]
    )
    _resolved_ids, artifact_ids, revision_ids = collect_evidence_ref_dependencies(
        parsed, evidence_ids
    )
    provenance: KnowledgeProvenanceSnapshot | None = None
    snapshot_calls = 0
    if artifact_ids or revision_ids:
        calls_before = getattr(context.source_reader, "snapshot_call_count", None)
        provenance = context.source_reader.get_provenance_snapshot(
            artifact_ids=artifact_ids,
            revision_ids=revision_ids,
        )
        validate_provenance_snapshot_integrity(
            provenance,
            expected_artifact_ids=artifact_ids,
            expected_revision_ids=revision_ids,
        )
        snapshot_calls = 1
        if calls_before is not None:
            calls_after = getattr(context.source_reader, "snapshot_call_count", 0)
            snapshot_calls = calls_after - calls_before

    admitted: list[ParsedIdentityAlias] = []
    memo: dict[str, str | None] = {}
    for alias in eligible:
        if not alias.evidence_ref_ids:
            admitted.append(alias)
            continue
        assert provenance is not None
        reason = evidence_refs_pass(
            alias.evidence_ref_ids,
            parsed=parsed,
            provenance=provenance,
            audience=audience,
            declared_labels=declared_labels,
            domain_contract=domain_contract,
            memo=memo,
        )
        if reason is None:
            admitted.append(alias)
    return (
        tuple(sorted(admitted, key=lambda item: item.alias_id)),
        provenance,
        len(candidates),
        len(evidence_ids),
        len(artifact_ids),
        len(revision_ids),
        snapshot_calls,
    )


def _opposite_endpoint_id(assertion: ParsedAssertion, selected_entity_id: str) -> str | None:
    if not isinstance(assertion.value, ParsedEntityRefValue):
        return None
    if assertion.subject_entity_id == selected_entity_id:
        other = assertion.value.entity_id
        return None if other == selected_entity_id else other
    if assertion.value.entity_id == selected_entity_id:
        other = assertion.subject_entity_id
        return None if other == selected_entity_id else other
    return None


def _admitted_assertions(
    context: KnowledgeReadContext, assertion_ids: Sequence[str],
    independent_evidence: Mapping[str, tuple[str, ...]],
) -> tuple[ParsedAssertion, ...]:
    assertions = []
    for assertion_id in assertion_ids:
        assertion = context.parsed.get_assertion(assertion_id)
        if assertion is None:
            raise EntityReadIntegrityError(
                f"admitted assertion missing from parsed revision: {assertion_id}"
            )
        assertions.append(project_assertion_evidence(assertion, independent_evidence))
    return tuple(assertions)


def _assemble(
    *,
    context: KnowledgeReadContext,
    entity_id: str,
    include_touching: bool,
    project_provenance: Callable[
        [tuple[str, ...], tuple[str, ...]], KnowledgeProvenanceSnapshot
    ] | None = None,
) -> EntityLookupResult | CompleteEntityLookupResult:
    parsed = context.parsed
    identity = _identity(context, entity_id)
    entity = parsed.get_entity(entity_id)
    if entity is None:
        completeness = EntityReadCompleteness(status="complete", reason=None)
        work = _empty_work(entity_lookups=1)
        digest = _compute_result_digest(
            identity=identity,
            found=False,
            assertion_ids=(),
            related_entity_ids=(),
            aliases=(),
            evidence=(),
            source_artifacts=(),
            source_revisions=(),
            completeness=completeness,
        )
        miss = EntityLookupResult(
            identity=identity,
            found=False,
            entity=None,
            assertions=(),
            evidence=(),
            source_artifacts=(),
            source_revisions=(),
            completeness=completeness,
            work=work,
            result_digest=digest,
        )
        if include_touching:
            return CompleteEntityLookupResult(
                identity=miss.identity,
                found=miss.found,
                entity=miss.entity,
                assertions=miss.assertions,
                evidence=miss.evidence,
                source_artifacts=miss.source_artifacts,
                source_revisions=miss.source_revisions,
                completeness=miss.completeness,
                work=miss.work,
                result_digest=miss.result_digest,
                related_entities=(),
                aliases=(),
            )
        return miss

    subject_ids = tuple(parsed.get_subject_assertion_ids(entity_id))
    outgoing_assertion_ids = tuple(parsed.get_outgoing_entity_ref_assertion_ids(entity_id))
    incoming_assertion_ids = (
        tuple(parsed.get_incoming_entity_ref_assertion_ids(entity_id))
        if include_touching
        else ()
    )
    if include_touching:
        candidate_ids = _dedupe_sorted((*subject_ids, *incoming_assertion_ids))
    else:
        candidate_ids = _dedupe_sorted(subject_ids)
        outgoing_assertion_ids = ()

    if project_provenance is None:
        admission, provenance = context.evaluate_candidates(candidate_ids)
    else:
        admission, provenance = context._evaluate_candidates(
            candidate_ids, project_provenance=project_provenance
        )
    admitted_ids = admission.admitted_assertion_ids
    assertions_tuple = _admitted_assertions(
        context, admitted_ids, dict(admission.independent_evidence),
    )

    related: list[ParsedEntity] = []
    endpoint_lookups = 0
    if include_touching:
        related_ids: list[str] = []
        for assertion in assertions_tuple:
            endpoint_id = _opposite_endpoint_id(assertion, entity_id)
            if endpoint_id is None:
                continue
            endpoint_lookups += 1
            endpoint = parsed.get_entity(endpoint_id)
            if endpoint is None:
                raise EntityReadIntegrityError(
                    f"admitted touching assertion {assertion.assertion_id} has dangling "
                    f"endpoint {endpoint_id}"
                )
            related_ids.append(endpoint_id)
        for related_id in _dedupe_sorted(related_ids):
            related_entity = parsed.get_entity(related_id)
            if related_entity is None:
                raise EntityReadIntegrityError(
                    f"related endpoint missing from parsed revision: {related_id}"
                )
            related.append(related_entity)

    aliases: tuple[ParsedIdentityAlias, ...] = ()
    alias_provenance: KnowledgeProvenanceSnapshot | None = None
    alias_candidates = 0
    alias_evidence_ids_consulted = 0
    alias_artifact_ids_requested = 0
    alias_revision_ids_requested = 0
    alias_snapshot_calls = 0
    if include_touching:
        (
            aliases,
            alias_provenance,
            alias_candidates,
            alias_evidence_ids_consulted,
            alias_artifact_ids_requested,
            alias_revision_ids_requested,
            alias_snapshot_calls,
        ) = _authorize_aliases(context=context, candidates=parsed.get_entity_aliases(entity_id))

    support_evidence_ids = [
        evidence_id
        for assertion in assertions_tuple
        for evidence_id in assertion.metadata.evidence_ref_ids
    ]
    support_evidence_ids.extend(
        evidence_id for alias in aliases for evidence_id in alias.evidence_ref_ids
    )
    evidence, artifacts, revisions = _support_for_evidence_ids(
        context=context,
        evidence_ids=support_evidence_ids,
        provenance=(provenance, alias_provenance) if alias_provenance is not None else provenance,
    )
    completeness = EntityReadCompleteness(status="complete", reason=None)
    work = EntityReadWorkCounts(
        entity_lookups=1,
        subject_assertion_candidates=len(subject_ids),
        incoming_entity_ref_candidates=len(incoming_assertion_ids),
        outgoing_entity_ref_candidates=len(outgoing_assertion_ids),
        deduped_candidate_assertions=len(candidate_ids),
        assertions_evaluated=admission.work.assertions_evaluated,
        policy_evaluations=admission.work.policy_evaluations,
        endpoint_entity_lookups=endpoint_lookups,
        evidence_ids_returned=len(evidence),
        artifact_ids_requested=(
            admission.work.artifact_ids_requested + alias_artifact_ids_requested
        ),
        revision_ids_requested=(
            admission.work.revision_ids_requested + alias_revision_ids_requested
        ),
        provenance_snapshot_calls=(
            admission.work.provenance_snapshot_calls + alias_snapshot_calls
        ),
        alias_candidates=alias_candidates,
        aliases_returned=len(aliases),
        alias_evidence_ids_consulted=alias_evidence_ids_consulted,
    )
    related_tuple = tuple(related)
    digest = _compute_result_digest(
        identity=identity,
        found=True,
        assertion_ids=admitted_ids,
        related_entity_ids=tuple(item.entity_id for item in related_tuple),
        aliases=aliases,
        evidence=evidence,
        source_artifacts=artifacts,
        source_revisions=revisions,
        completeness=completeness,
    )
    if include_touching:
        return CompleteEntityLookupResult(
            identity=identity,
            found=True,
            entity=entity,
            assertions=assertions_tuple,
            evidence=evidence,
            source_artifacts=artifacts,
            source_revisions=revisions,
            completeness=completeness,
            work=work,
            result_digest=digest,
            related_entities=related_tuple,
            aliases=aliases,
        )
    return EntityLookupResult(
        identity=identity,
        found=True,
        entity=entity,
        assertions=assertions_tuple,
        evidence=evidence,
        source_artifacts=artifacts,
        source_revisions=revisions,
        completeness=completeness,
        work=work,
        result_digest=digest,
    )


def _project_batched_assertion_provenance(
    context: KnowledgeReadContext,
    candidates: set[str],
) -> Callable[[tuple[str, ...], tuple[str, ...]], KnowledgeProvenanceSnapshot]:
    _, artifacts, revisions = collect_evidence_dependencies(context.parsed, tuple(candidates))
    union = context.source_reader.get_provenance_snapshot(
        artifact_ids=artifacts, revision_ids=revisions
    )
    validate_provenance_snapshot_integrity(
        union, expected_artifact_ids=artifacts, expected_revision_ids=revisions
    )
    return _batch_provenance_projector(union, error_type=EntityReadIntegrityError)


class EntityReadService:
    """Entity catalogue and exact-ID reads through the same Core admission seam."""

    def list_entities(self, context: KnowledgeReadContext) -> EntityListResult:
        """Enumerate admitted presence once, without search, ranking or a result cap."""
        rows, _ = self._list_entities(context)
        return self._listing_result(context, rows)

    def list_entities_with_assertions(
        self, context: KnowledgeReadContext,
    ) -> tuple[EntityListResult, tuple[ParsedAssertion, ...]]:
        """Return the catalogue and its claims with the same admitted support."""
        rows = self.list_entity_rows(context)
        return self._listing_result(context, rows), rows.assertions

    def list_entity_rows(self, context: KnowledgeReadContext) -> EntityListRows:
        """Return the admitted catalogue facts without encoding a catalogue receipt."""
        rows, _ = self._list_entities(context, include_assertions=True)
        return rows

    def _list_entities(
        self, context: KnowledgeReadContext, *, include_assertions: bool = False,
    ) -> tuple[EntityListRows, KnowledgeProvenanceSnapshot]:
        parsed = context.parsed
        admission, provenance = context.evaluate_candidates(tuple(parsed.assertions_by_id))
        independent_evidence = dict(admission.independent_evidence) if include_assertions else None
        identifiers: set[str] = set()
        assertions = []
        for assertion_id in admission.admitted_assertion_ids:
            assertion = parsed.get_assertion(assertion_id)
            if assertion is None:
                raise EntityReadIntegrityError(
                    f"admitted listing assertion missing from revision: {assertion_id}"
                )
            identifiers.add(assertion.subject_entity_id)
            if isinstance(assertion.value, ParsedEntityRefValue):
                identifiers.add(assertion.value.entity_id)
            if independent_evidence is not None:
                assertions.append(project_assertion_evidence(assertion, independent_evidence))
        entities = []
        for entity_id in sorted(identifiers):
            entity = parsed.get_entity(entity_id)
            if entity is None:
                raise EntityReadIntegrityError(
                    f"admitted listing endpoint missing from revision: {entity_id}"
                )
            entities.append(entity)
        return EntityListRows(
            identity=parsed.identity,
            entities=tuple(entities),
            admitted_assertion_ids=admission.admitted_assertion_ids,
            completeness=EntityReadCompleteness(status="complete"),
            assertions=tuple(assertions),
        ), provenance

    @staticmethod
    def _listing_result(
        context: KnowledgeReadContext, rows: EntityListRows,
    ) -> EntityListResult:
        identity = rows.identity
        request_sha256 = canonical_sha256(context.request.model_dump(mode="json"))
        digest = canonical_sha256({
            "space_id": identity.space_id,
            "revision_id": identity.revision_id,
            "graph_payload_sha256": identity.graph_payload_sha256,
            "domain_contract_ref": asdict(identity.domain_contract_ref),
            "semantic_profile_ref": asdict(identity.semantic_profile_ref),
            "request_sha256": request_sha256,
            "entity_ids": [entity.entity_id for entity in rows.entities],
            "admitted_assertion_ids": list(rows.admitted_assertion_ids),
            "completeness": rows.completeness.status,
        })
        return EntityListResult(
            identity=identity,
            request_sha256=request_sha256,
            entities=rows.entities,
            admitted_assertion_ids=rows.admitted_assertion_ids,
            completeness=rows.completeness,
            result_digest=digest,
        )

    def list_entities_with_aliases(
        self, context: KnowledgeReadContext
    ) -> tuple[EntityListResult, tuple[ParsedIdentityAlias, ...]]:
        """List authorized entities and their authorized aliases in one read context."""
        listing = self.list_entities(context)
        aliases, _ = self._listing_aliases(context, listing)
        return listing, aliases

    def list_entities_with_support(
        self, context: KnowledgeReadContext
    ) -> EntityListWithSupportResult:
        """Assemble authorized support without fetching another provenance snapshot."""
        rows, provenance = self._list_entities(context, include_assertions=True)
        listing = self._listing_result(context, rows)
        assertions = rows.assertions
        aliases, alias_provenance = self._listing_aliases(context, listing)
        evidence_ids = [
            ref for assertion in assertions for ref in assertion.metadata.evidence_ref_ids
        ]
        evidence_ids.extend(
            evidence_id for alias in aliases for evidence_id in alias.evidence_ref_ids
        )
        evidence, artifacts, revisions = _support_for_evidence_ids(
            context=context,
            evidence_ids=evidence_ids,
            provenance=(
                (provenance, alias_provenance) if alias_provenance is not None else provenance
            ),
        )
        return EntityListWithSupportResult(
            listing, assertions, aliases, evidence, artifacts, revisions,
        )

    @staticmethod
    def _listing_aliases(
        context: KnowledgeReadContext, listing: EntityListResult
    ) -> tuple[tuple[ParsedIdentityAlias, ...], KnowledgeProvenanceSnapshot | None]:
        candidates = tuple(
            alias
            for entity in listing.entities
            for alias in context.parsed.get_entity_aliases(entity.entity_id)
        )
        aliases, provenance, *_ = _authorize_aliases(context=context, candidates=candidates)
        return aliases, provenance

    def get_entity(self, context: KnowledgeReadContext, entity_id: str) -> EntityLookupResult:
        result = _assemble(context=context, entity_id=entity_id, include_touching=False)
        if isinstance(result, CompleteEntityLookupResult):
            raise EntityReadIntegrityError("get_entity assembled a complete-entity result")
        return result

    def get_entities(
        self, context: KnowledgeReadContext, entity_ids: Sequence[str]
    ) -> tuple[EntityLookupResult, ...]:
        """Read basic entities in input order using one assertion provenance snapshot.

        Duplicates and misses remain in the output. Each entity runs its own
        admission policy over its exact dependencies. Per-entity work counts
        exclude the shared snapshot.
        """
        candidates = {
            assertion_id
            for entity_id in set(entity_ids)
            for assertion_id in context.parsed.get_subject_assertion_ids(entity_id)
        }
        if not candidates:
            return tuple(self.get_entity(context, entity_id) for entity_id in entity_ids)
        project = _project_batched_assertion_provenance(context, candidates)
        results = []
        for entity_id in entity_ids:
            result = _assemble(
                context=context, entity_id=entity_id, include_touching=False,
                project_provenance=project,
            )
            if isinstance(result, CompleteEntityLookupResult):
                raise EntityReadIntegrityError("Basic batch assembled a complete-entity result")
            results.append(result)
        return tuple(results)

    def get_entity_claims(
        self, context: KnowledgeReadContext, entity_ids: Sequence[str],
    ) -> tuple[EntityClaimsResult, ...]:
        """Project the claim closure with ordinary authorization in request order."""
        parsed = context.parsed
        candidates_by_entity = {
            entity_id: _dedupe_sorted((
                *parsed.get_subject_assertion_ids(entity_id),
                *parsed.get_incoming_entity_ref_assertion_ids(entity_id),
            ))
            for entity_id in dict.fromkeys(entity_ids)
            if parsed.get_entity(entity_id) is not None
        }
        all_candidates = {
            key for candidates in candidates_by_entity.values() for key in candidates
        }

        admitted_ids: set[str] | None = None
        shared_evidence: dict[str, tuple[str, ...]] = {}
        project = None
        if candidates_by_entity:
            if type(context.domain_policy) is AlwaysAdmitPolicy:
                # The built-in policy cannot observe the union provenance. All
                # other gates inspect only the claim and its own dependencies.
                admission = context.admit_candidates(tuple(all_candidates))
                admitted_ids = set(admission.admitted_assertion_ids)
                shared_evidence = dict(admission.independent_evidence)
            else:
                project = _project_batched_assertion_provenance(context, all_candidates)

        completeness = EntityReadCompleteness(status="complete")
        results = []
        for entity_id in entity_ids:
            candidates = candidates_by_entity.get(entity_id)
            independent_evidence = shared_evidence
            if candidates is None:
                visible = ()
            elif admitted_ids is not None:
                visible = tuple(key for key in candidates if key in admitted_ids)
            else:
                admission, _ = context._evaluate_candidates(candidates, project_provenance=project)
                visible = admission.admitted_assertion_ids
                independent_evidence = dict(admission.independent_evidence)
            results.append(EntityClaimsResult(
                identity=_identity(context, entity_id),
                found=candidates is not None,
                assertions=_admitted_assertions(context, visible, independent_evidence),
                completeness=completeness,
            ))
        return tuple(results)

    def get_complete_entity(
        self, context: KnowledgeReadContext, entity_id: str
    ) -> CompleteEntityLookupResult:
        result = _assemble(context=context, entity_id=entity_id, include_touching=True)
        if not isinstance(result, CompleteEntityLookupResult):
            raise EntityReadIntegrityError("get_complete_entity assembled a non-complete result")
        return result

    def get_complete_entities(
        self, context: KnowledgeReadContext, entity_ids: Sequence[str]
    ) -> tuple[CompleteEntityLookupResult, ...]:
        """Read ordered entities using one coherent assertion provenance snapshot.

        Each result still runs its own policies and validates its exact dependency
        set. Its work count excludes the shared read. Alias reads keep their own
        admission scopes.
        """
        if not entity_ids:
            return ()
        parsed = context.parsed
        found_ids = {
            entity_id for entity_id in entity_ids if parsed.get_entity(entity_id) is not None
        }
        if not found_ids:
            return tuple(self.get_complete_entity(context, entity_id) for entity_id in entity_ids)

        candidates = {
            assertion_id
            for entity_id in found_ids
            for assertion_id in (
                *parsed.get_subject_assertion_ids(entity_id),
                *parsed.get_incoming_entity_ref_assertion_ids(entity_id),
            )
        }
        project = _project_batched_assertion_provenance(context, candidates)

        results = []
        for entity_id in entity_ids:
            result = _assemble(
                context=context, entity_id=entity_id, include_touching=True,
                project_provenance=project,
            )
            if not isinstance(result, CompleteEntityLookupResult):
                raise EntityReadIntegrityError("Batch assembled a non-complete result")
            results.append(result)
        return tuple(results)
