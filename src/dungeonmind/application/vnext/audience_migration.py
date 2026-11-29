"""Plan a pinned native revision upgrade from standing to audience policy."""

from datetime import datetime

from dungeonmind.contracts.vnext.common import (
    KnowledgeStanding,
    LabelsAllVisibility,
    LabelsAnyVisibility,
    PublicVisibility,
    VisibilityRequirement,
)
from dungeonmind.contracts.vnext.domain import Assertion, DomainContractDescriptor
from dungeonmind.contracts.vnext.knowledge import IdentityAlias, PublishKnowledgeRevisionCommand
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceipt
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .authority import revision_from_command, verify_stored_revision
from .builder import NATIVE_AUDIENCE_GRAPH_SCHEMA, build_parsed_knowledge_revision
from .materialization import NATIVE_VNEXT_GRAPH_SCHEMA, decode_native_graph_payload
from .ports import KnowledgeRevisionRepository
from .publication import _publish_validated_command, get_publication_receipt
from .records import StoredKnowledgeRevision


def _intersect_gm(visibility: VisibilityRequirement, gm_label: str) -> VisibilityRequirement:
    if isinstance(visibility, PublicVisibility):
        return LabelsAllVisibility(labels=[gm_label])
    if isinstance(visibility, LabelsAllVisibility):
        if gm_label in visibility.labels:
            return visibility
        return LabelsAllVisibility(labels=sorted({*visibility.labels, gm_label}))
    if visibility.labels == [gm_label]:
        return visibility
    if gm_label in visibility.labels:
        return LabelsAllVisibility(labels=[gm_label])
    if len(visibility.labels) == 1:
        return LabelsAllVisibility(labels=sorted([gm_label, *visibility.labels]))
    raise PersistenceIntegrityError(
        "provisional visibility requires a disjunction the audience schema cannot represent"
    )


def plan_audience_graph_migration(
    parent: StoredKnowledgeRevision,
    *,
    domain_contract: DomainContractDescriptor,
    operation_id: str,
    created_at: datetime,
    gm_label: str,
    player_label: str,
) -> PublishKnowledgeRevisionCommand:
    """Construct and validate a deterministic child without changing the current head."""
    verify_stored_revision(parent)
    revision = parent.revision
    if revision.graph_schema != NATIVE_VNEXT_GRAPH_SCHEMA:
        raise PersistenceIntegrityError("audience migration requires a native v1 revision")
    domain_ref = revision.domain_contract_ref
    if (
        domain_contract.domain_id != domain_ref.domain_id
        or domain_contract.domain_revision != domain_ref.domain_revision
        or canonical_sha256(domain_contract.model_dump(mode="json")) != domain_ref.descriptor_sha256
    ):
        raise PersistenceIntegrityError("audience migration requires the pinned domain descriptor")
    if gm_label == player_label or not {gm_label, player_label}.issubset(
        domain_contract.visibility_labels
    ):
        raise PersistenceIntegrityError("audience migration requires distinct declared role labels")

    payload = parent.graph_payload
    if set(payload) != {"entities", "assertions", "aliases", "evidence"}:
        raise PersistenceIntegrityError("audience migration cannot convert unknown Graph tables")
    for assertion in payload["assertions"]:
        original = Assertion.model_validate(assertion)
        metadata = assertion["metadata"]
        standing = original.metadata.standing
        del metadata["standing"]
        if standing == KnowledgeStanding.PROVISIONAL:
            # Keep an undeclared label fail-closed. Simplifying a disjunction
            # containing the GM label could otherwise drop its undeclared label.
            visibility = original.metadata.visibility
            if not isinstance(visibility, PublicVisibility) and not set(visibility.labels).issubset(
                domain_contract.visibility_labels
            ):
                raise PersistenceIntegrityError("provisional visibility uses undeclared labels")
            metadata["visibility"] = _intersect_gm(visibility, gm_label).model_dump(mode="json")
        metadata["lifecycle"] = "retracted" if standing == KnowledgeStanding.RETRACTED else "active"
        metadata["explicit_release_allowed"] = standing == KnowledgeStanding.ESTABLISHED
        assertion["schema_version"] = "dm_assertion_v2"
    for alias in payload["aliases"]:
        standing = IdentityAlias.model_validate(alias).standing
        del alias["standing"]
        alias["lifecycle"] = "retracted" if standing == KnowledgeStanding.RETRACTED else "active"
        labels = [gm_label]
        if standing == KnowledgeStanding.ESTABLISHED:
            labels.append(player_label)
        alias["visibility"] = LabelsAnyVisibility(labels=sorted(labels)).model_dump(mode="json")
        alias["schema_version"] = "dm_identity_alias_v2"

    command = PublishKnowledgeRevisionCommand(
        space_id=revision.space_id,
        parent_revision_id=revision.revision_id,
        expected_parent_revision_id=revision.revision_id,
        operation_ids=[operation_id],
        graph_schema=NATIVE_AUDIENCE_GRAPH_SCHEMA,
        graph_payload=payload,
        domain_contract_ref=domain_ref,
        semantic_profile_ref=revision.semantic_profile_ref,
        migration_origin_ref=revision.migration_origin_ref,
        created_at=created_at,
    )
    build_parsed_knowledge_revision(
        revision_from_command(command),
        decoded_content=decode_native_graph_payload(
            command.graph_payload,
            graph_schema=command.graph_schema,
        ),
    )
    return command


def publish_audience_graph_migration(
    repository: KnowledgeRevisionRepository,
    *,
    space_id: str,
    expected_parent_revision_id: str,
    domain_contract: DomainContractDescriptor,
    publication_id: str,
    created_at: datetime,
    gm_label: str,
    player_label: str,
) -> KnowledgePublicationReceipt:
    """Publish exactly one converted child using the normal receipt and head CAS."""
    if not publication_id.strip():
        raise PersistenceIntegrityError("audience migration publication id is blank")
    parent = _load_pinned_revision(repository, space_id, expected_parent_revision_id)
    command = plan_audience_graph_migration(
        parent,
        domain_contract=domain_contract,
        operation_id=f"audience-migration:{publication_id}",
        created_at=created_at,
        gm_label=gm_label,
        player_label=player_label,
    )
    return _publish_validated_command(command, repository=repository, publication_id=publication_id)


def rollback_audience_graph_migration(
    repository: KnowledgeRevisionRepository,
    *,
    space_id: str,
    migration_publication_id: str,
    publication_id: str,
    created_at: datetime,
) -> KnowledgePublicationReceipt:
    """Restore the old payload as a child of the exact migrated head."""
    if not publication_id.strip():
        raise PersistenceIntegrityError("audience rollback publication id is blank")
    migration = get_publication_receipt(space_id, migration_publication_id, repository=repository)
    if migration is None or migration.expected_parent_revision_id is None:
        raise PersistenceIntegrityError("audience migration receipt is missing its previous head")
    migrated = _load_pinned_revision(repository, space_id, migration.published_revision_id)
    parent = _load_pinned_revision(repository, space_id, migration.expected_parent_revision_id)
    if (
        migrated.revision.graph_schema != NATIVE_AUDIENCE_GRAPH_SCHEMA
        or parent.revision.graph_schema != NATIVE_VNEXT_GRAPH_SCHEMA
        or migrated.revision.parent_revision_id != parent.revision.revision_id
        or migrated.revision.operation_ids != [f"audience-migration:{migration_publication_id}"]
    ):
        raise PersistenceIntegrityError("receipt does not bind a native audience migration")
    command = PublishKnowledgeRevisionCommand(
        space_id=space_id,
        parent_revision_id=migrated.revision.revision_id,
        expected_parent_revision_id=migrated.revision.revision_id,
        operation_ids=[f"audience-rollback:{publication_id}"],
        graph_schema=parent.revision.graph_schema,
        graph_payload=parent.graph_payload,
        domain_contract_ref=parent.revision.domain_contract_ref,
        semantic_profile_ref=parent.revision.semantic_profile_ref,
        migration_origin_ref=parent.revision.migration_origin_ref,
        created_at=created_at,
    )
    return _publish_validated_command(command, repository=repository, publication_id=publication_id)


def _load_pinned_revision(
    repository: KnowledgeRevisionRepository, space_id: str, revision_id: str
) -> StoredKnowledgeRevision:
    stored = repository.get_revision(space_id, revision_id)
    if stored is None or (stored.revision.space_id, stored.revision.revision_id) != (
        space_id,
        revision_id,
    ):
        raise PersistenceIntegrityError("audience migration pinned revision is unavailable")
    verify_stored_revision(stored)
    return stored
