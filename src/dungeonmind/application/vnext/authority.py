"""Expected-parent CAS for one native PublishKnowledgeRevisionCommand.

Adapters supply the locked reads and writes. This module does not retry, probe
after failure, or rebase a stale parent.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from dungeonmind.contracts.vnext.knowledge import (
    KnowledgeHead,
    KnowledgeRevision,
    PublishKnowledgeRevisionCommand,
)
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import ImmutableRevisionConflictError, PersistenceIntegrityError

from .builder import NATIVE_AUDIENCE_GRAPH_SCHEMA, build_parsed_knowledge_revision
from .errors import KnowledgeStaleParentRevisionError
from .materialization import NATIVE_VNEXT_GRAPH_SCHEMA, decode_native_graph_payload
from .records import KnowledgeHeadEvent, StoredKnowledgeRevision
from .revision_ids import compute_knowledge_revision_id


def revision_from_command(command: PublishKnowledgeRevisionCommand) -> KnowledgeRevision:
    """Build the immutable revision envelope. Does not consult a head."""
    payload_sha = canonical_sha256(command.graph_payload)
    revision_id = compute_knowledge_revision_id(
        space_id=command.space_id,
        parent_revision_id=command.parent_revision_id,
        operation_ids=command.operation_ids,
        graph_schema=command.graph_schema,
        graph_payload_sha256=payload_sha,
        domain_contract_ref=command.domain_contract_ref,
        semantic_profile_ref=command.semantic_profile_ref,
        migration_origin_ref=command.migration_origin_ref,
    )
    return KnowledgeRevision(
        space_id=command.space_id,
        revision_id=revision_id,
        parent_revision_id=command.parent_revision_id,
        created_at=command.created_at,
        operation_ids=list(command.operation_ids),
        graph_schema=command.graph_schema,
        graph_payload_sha256=payload_sha,
        domain_contract_ref=command.domain_contract_ref,
        semantic_profile_ref=command.semantic_profile_ref,
        migration_origin_ref=command.migration_origin_ref,
        status="published",
    )


def verify_stored_revision(
    stored: StoredKnowledgeRevision,
    *,
    expected: KnowledgeRevision | None = None,
    graph_payload: Mapping[str, Any] | None = None,
) -> None:
    """Fail closed when a stored row disagrees with its envelope or identity."""
    revision = stored.revision
    payload = stored.graph_payload
    if canonical_sha256(payload) != stored.graph_payload_sha256:
        raise PersistenceIntegrityError("stored graph payload hash mismatch")
    if revision.graph_payload_sha256 != stored.graph_payload_sha256:
        raise PersistenceIntegrityError("revision envelope payload hash mismatch")
    recomputed = compute_knowledge_revision_id(
        space_id=revision.space_id,
        parent_revision_id=revision.parent_revision_id,
        operation_ids=revision.operation_ids,
        graph_schema=revision.graph_schema,
        graph_payload_sha256=revision.graph_payload_sha256,
        domain_contract_ref=revision.domain_contract_ref,
        semantic_profile_ref=revision.semantic_profile_ref,
        migration_origin_ref=revision.migration_origin_ref,
    )
    if recomputed != revision.revision_id:
        raise PersistenceIntegrityError("recomputed native revision id disagrees with stored id")
    if expected is not None and revision.model_dump(mode="json") != expected.model_dump(
        mode="json"
    ):
        raise ImmutableRevisionConflictError(
            f"revision {revision.revision_id!r} already exists with a different envelope"
        )
    if graph_payload is not None and canonical_json(payload) != canonical_json(dict(graph_payload)):
        raise ImmutableRevisionConflictError(
            f"revision {revision.revision_id!r} already exists with a different graph payload"
        )


def commit_expected_parent(
    command: PublishKnowledgeRevisionCommand,
    *,
    read_head: Callable[[], KnowledgeHead | None],
    read_revision: Callable[[str], StoredKnowledgeRevision | None],
    insert_revision: Callable[[StoredKnowledgeRevision], None],
    advance_head: Callable[[KnowledgeHead, KnowledgeHeadEvent], None],
    read_parent_schema: Callable[[str], str | None] | None = None,
) -> StoredKnowledgeRevision:
    """Compare expected parent to the locked head, then insert and advance."""
    if command.graph_schema not in {NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA}:
        raise PersistenceIntegrityError("publication requires a supported native Graph schema")
    expected = revision_from_command(command)
    head = read_head()
    actual_head_id = None if head is None else head.head_revision_id
    if (
        command.expected_parent_revision_id != actual_head_id
        or command.parent_revision_id != actual_head_id
    ):
        raise KnowledgeStaleParentRevisionError(
            space_id=command.space_id,
            expected_parent_revision_id=command.expected_parent_revision_id,
            actual_head_revision_id=actual_head_id,
        )
    if command.graph_schema == NATIVE_AUDIENCE_GRAPH_SCHEMA:
        build_parsed_knowledge_revision(
            expected,
            decoded_content=decode_native_graph_payload(
                command.graph_payload, graph_schema=command.graph_schema
            ),
        )
    if actual_head_id is not None:
        if read_parent_schema is not None:
            old_schema = read_parent_schema(actual_head_id)
        else:
            parent = read_revision(actual_head_id)
            old_schema = None if parent is None else parent.revision.graph_schema
        if old_schema is None:
            raise PersistenceIntegrityError("publication parent revision is missing")
        new_schema = command.graph_schema
        if old_schema != new_schema:
            prefix = {
                (NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA): "audience-migration:",
                (NATIVE_AUDIENCE_GRAPH_SCHEMA, NATIVE_VNEXT_GRAPH_SCHEMA): "audience-rollback:",
            }.get((old_schema, new_schema))
            if (
                prefix is None
                or len(command.operation_ids) != 1
                or not command.operation_ids[0].startswith(prefix)
            ):
                raise PersistenceIntegrityError("Graph schema differs from pinned parent")
    existing = read_revision(expected.revision_id)
    if existing is not None:
        verify_stored_revision(
            existing,
            expected=expected,
            graph_payload=command.graph_payload,
        )
        advance_head(
            KnowledgeHead(
                space_id=command.space_id,
                head_revision_id=expected.revision_id,
                updated_at=command.created_at,
            ),
            KnowledgeHeadEvent(
                space_id=command.space_id,
                event_kind="publish",
                previous_revision_id=actual_head_id,
                target_revision_id=expected.revision_id,
                occurred_at=command.created_at,
            ),
        )
        return existing
    stored = StoredKnowledgeRevision.seal(expected, command.graph_payload)
    insert_revision(stored)
    advance_head(
        KnowledgeHead(
            space_id=command.space_id,
            head_revision_id=expected.revision_id,
            updated_at=command.created_at,
        ),
        KnowledgeHeadEvent(
            space_id=command.space_id,
            event_kind="publish",
            previous_revision_id=actual_head_id,
            target_revision_id=expected.revision_id,
            occurred_at=command.created_at,
        ),
    )
    return stored
