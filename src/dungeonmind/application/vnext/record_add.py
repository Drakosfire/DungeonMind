"""Plan accepted prospective creations against an already verified native parent."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from dungeonmind.contracts.vnext.contribution import (
    ContributionDisposition,
    ProposeAssertion,
    ProposeAssertionV2,
    ProposeEntity,
)
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.prospective import (
    DurableEntityRef,
    ProspectiveCreateAssertion,
    ProspectiveCreateAssertionV2,
    ProspectiveCreateEntity,
    ProspectiveEntityRefValue,
    ProspectiveKnowledgeContribution,
    ProspectiveKnowledgeContributionV2,
    ProspectiveResultBinding,
)
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.canonical import canonical_json, sha256_text

from .builder import NATIVE_AUDIENCE_GRAPH_SCHEMA, _parse_assertion_rows, _parse_evidence
from .errors import RevisionStructuralIntegrityError
from .materialization import (
    GovernedPublicationIdentity,
    _fail,
    _validate_assertion_vocabulary,
    _validate_preconditions,
)
from .prospective import (
    _ProspectiveMembership,
    _resolve_prospective_contribution,
    allocate_prospective_result_id,
    validate_prospective_result_bindings,
)
from .record_revision import RecordRevision, change_digest

_Contribution = ProspectiveKnowledgeContribution | ProspectiveKnowledgeContributionV2


class RecordLinkAdmissionDenied(PermissionError):
    """No publication existed and the locked endpoint check refused a new link."""


@dataclass(frozen=True, slots=True)
class AddLookup:
    space_id: str
    revision_id: str
    entity_ids: frozenset[str]
    assertion_ids: frozenset[str]
    evidence_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class AddDependencies:
    """Exact matches for one lookup, including any occupied allocation IDs."""

    lookup: AddLookup
    entity_ids: frozenset[str]
    assertion_ids: frozenset[str]
    evidence: tuple[EvidenceRefV3, ...]


@dataclass(frozen=True, slots=True)
class RecordAdd:
    revision: RecordRevision
    bindings: tuple[ProspectiveResultBinding, ...]
    # Collection, durable ID and canonical body. No inherited records.
    rows: tuple[tuple[str, str, str], ...]
    parent: KnowledgeRevision | RecordRevision
    dependencies: AddDependencies


def _lookup(contribution: _Contribution, revision_id: str, publication_id: str) -> AddLookup:
    entities: set[str] = set()
    assertions: set[str] = set()
    evidence: set[str] = set()
    for item in contribution.items:
        if isinstance(item, ProspectiveCreateEntity):
            entities.add(
                allocate_prospective_result_id(
                    space_id=contribution.space_id,
                    publication_id=publication_id,
                    client_op_id=item.client_op_id,
                    result_kind="entity",
                )
            )
        elif isinstance(item, (ProspectiveCreateAssertion, ProspectiveCreateAssertionV2)):
            assertions.add(
                allocate_prospective_result_id(
                    space_id=contribution.space_id,
                    publication_id=publication_id,
                    client_op_id=item.client_op_id,
                    result_kind="assertion",
                )
            )
            if isinstance(item.subject, DurableEntityRef):
                entities.add(item.subject.entity_id)
            if isinstance(item.value, ProspectiveEntityRefValue) and isinstance(
                item.value.entity, DurableEntityRef
            ):
                entities.add(item.value.entity.entity_id)
            evidence.update(item.metadata.evidence_ref_ids)
        else:
            _fail("record_add_requires_creations")
    return AddLookup(
        contribution.space_id,
        revision_id,
        frozenset(entities),
        frozenset(assertions),
        frozenset(evidence),
    )


def plan_record_add(
    *,
    parent: KnowledgeRevision | RecordRevision,
    prospective_contribution: _Contribution,
    dispositions: Sequence[ContributionDisposition],
    publication: GovernedPublicationIdentity,
    publication_id: str,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    read: Callable[[AddLookup], AddDependencies],
) -> RecordAdd:
    """Look up only referenced rows and proposed IDs for an accepted creation batch.

    The owner must verify the parent, its existing vocabulary and access scope,
    then repeat this plan against authoritative membership under the writer lock.
    """
    parent = parent.model_copy(deep=True)
    contribution = type(prospective_contribution).model_validate(
        prospective_contribution.model_dump(mode="json")
    )
    dispositions = tuple(
        ContributionDisposition.model_validate(d.model_dump()) for d in dispositions
    )
    if contribution.space_id != parent.space_id or (
        publication.expected_parent_revision_id != parent.revision_id
    ):
        _fail("record_add_parent_mismatch")
    if any(d.disposition != "accepted" for d in dispositions):
        _fail("record_add_requires_accepted_items")
    lookup = _lookup(contribution, parent.revision_id, publication_id)
    matches = read(lookup)
    if (
        matches.lookup != lookup
        or not matches.entity_ids <= lookup.entity_ids
        or not matches.assertion_ids <= lookup.assertion_ids
        or len(matches.evidence) != len(lookup.evidence_ids)
        or {ev.evidence_ref_id for ev in matches.evidence} != lookup.evidence_ids
    ):
        _fail("record_add_dependency_mismatch")
    resolved = _resolve_prospective_contribution(
        prospective_contribution=contribution,
        dispositions=dispositions,
        publication_id=publication_id,
        publication=publication,
        parent=_ProspectiveMembership(
            parent.space_id, parent.revision_id, matches.entity_ids, matches.assertion_ids
        ),
    )
    canonical = resolved.canonical_contribution
    _validate_preconditions(
        parent,
        canonical,
        dispositions,
        publication,
        domain_contract=domain_contract,
        semantic_profile=semantic_profile,
    )
    entities = [item.entity for item in canonical.items if isinstance(item, ProposeEntity)]
    assertions = [
        item.assertion
        for item in canonical.items
        if isinstance(item, (ProposeAssertion, ProposeAssertionV2))
    ]
    try:
        parsed = _parse_assertion_rows(
            assertions,
            matches.entity_ids.union(e.entity_id for e in entities),
            {ev.evidence_ref_id: _parse_evidence(ev) for ev in matches.evidence},
            audience_schema=parent.graph_schema == NATIVE_AUDIENCE_GRAPH_SCHEMA,
        )
    except RevisionStructuralIntegrityError as exc:
        _fail("child_structural_integrity", message=str(exc))
    _validate_assertion_vocabulary(
        parsed.values(), domain_contract=domain_contract, semantic_profile=semantic_profile
    )
    rows = tuple(
        sorted(
            [("entities", e.entity_id, canonical_json(e.model_dump(mode="json"))) for e in entities]
            + [
                ("assertions", a.assertion_id, canonical_json(a.model_dump(mode="json")))
                for a in assertions
            ]
        )
    )
    opened = {(kind, key): (None, sha256_text(body)) for kind, key, body in rows}
    if len(opened) != len(contribution.items):
        _fail("record_add_identity_collision")
    bindings = resolved.committed_result_bindings
    if len(bindings) != len(opened) or len({b.durable_id for b in bindings}) != len(opened):
        _fail("record_add_binding_mismatch")
    validate_prospective_result_bindings(
        command_graph_payload={
            "entities": [{"entity_id": e.entity_id} for e in entities],
            "assertions": [{"assertion_id": a.assertion_id} for a in assertions],
        },
        space_id=parent.space_id,
        publication_id=publication_id,
        result_bindings=bindings,
    )
    revision = RecordRevision(
        space_id=parent.space_id,
        parent_revision_id=parent.revision_id,
        operation_ids=publication.operation_ids,
        created_at=publication.created_at,
        graph_schema=parent.graph_schema,
        domain_contract_ref=parent.domain_contract_ref,
        semantic_profile_ref=parent.semantic_profile_ref,
        migration_origin_ref=parent.migration_origin_ref,
        command_sha256=resolved.prospective_request_sha256,
        change_sha256=change_digest(opened=opened, closed={}),
        opened=len(opened),
        closed=0,
    )
    return RecordAdd(revision, resolved.committed_result_bindings, rows, parent, matches)
