"""Integrity of a full-digest deletion child over authenticated native records.

The caller owns scope, confirmation, locks, lineage and verification of each
surviving graph. A checkpoint is neither permission to purge nor proof of commit.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from dungeonmind.contracts.vnext.deletion import DeletionReceipt, DeletionRequest
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision, PublishKnowledgeRevisionCommand
from dungeonmind.domain.canonical import canonical_sha256, sha256_text
from dungeonmind.domain.errors import PersistenceIntegrityError

from .authority import revision_from_command
from .builder import build_parsed_knowledge_revision
from .deletion import DeletionRefused, survivors
from .materialization import decode_native_graph_payload
from .record_revision import RecordRevision
from .records import StoredKnowledgeRevision
from .revision_ids import compute_knowledge_revision_id

_Parent = KnowledgeRevision | RecordRevision
_RESIDUALS = "record-residuals:v1:"


def _inventory(retired: Mapping[str, str]) -> str:
    if not retired or any(
        not re.fullmatch("rev:[0-9a-f]{32}", rid) or not re.fullmatch("[0-9a-f]{64}", digest)
        for rid, digest in retired.items()
    ):
        raise PersistenceIntegrityError("invalid residual inventory")
    return _RESIDUALS + canonical_sha256(dict(retired))


def _decision(receipt: DeletionReceipt, kind: str, key: str) -> str:
    # The protected receipt points back to the child. Exclude that one field
    # from the forward commitment to avoid a circular revision identity.
    if kind not in ("entity", "assertion") or not re.fullmatch("[0-9a-f]{64}", key):
        raise PersistenceIntegrityError("invalid checkpoint target")
    return "record-decision:v1:" + canonical_sha256(
        {
            "target_kind": kind,
            "target_key": key,
            "receipt": receipt.model_dump(mode="json", exclude={"result_revision_id"}),
        }
    )


def deletion_checkpoint(
    *,
    parent: _Parent,
    graph: dict[str, Any],
    request: DeletionRequest,
    pending: DeletionReceipt,
    retired: Mapping[str, str],
    created_at: datetime,
) -> StoredKnowledgeRevision:
    """Build a child after computing the complete post-purge residual inventory."""
    if parent.space_id != request.space_id or parent.revision_id != request.expected_revision_id:
        raise DeletionRefused("stale_revision")
    if parent.migration_origin_ref is not None:
        raise DeletionRefused("external_authority")
    if pending.result_revision_id is not None or pending.request_sha256 != canonical_sha256(
        request.wire()
    ):
        raise PersistenceIntegrityError("checkpoint request mismatch")
    if (
        isinstance(parent, KnowledgeRevision)
        and canonical_sha256(graph) != parent.graph_payload_sha256
    ):
        raise PersistenceIntegrityError("checkpoint parent graph mismatch")
    kept = survivors(graph, request)
    target = "entities" if request.target_kind == "entity" else "assertions"
    if len(graph[target]) - len(kept[target]) != 1:
        raise DeletionRefused("unavailable")
    for kind, rows in kept.items():
        if getattr(pending.protected_shared, kind) != len(rows) or getattr(
            pending.counts, kind
        ) != len(graph[kind]) - len(rows):
            raise PersistenceIntegrityError("checkpoint graph counts mismatch")
    if not 1 <= pending.counts.revisions <= len(retired):
        raise PersistenceIntegrityError("checkpoint revision count mismatch")
    if retired.get(parent.revision_id) != canonical_sha256(kept):
        raise PersistenceIntegrityError("checkpoint parent residual mismatch")
    command = PublishKnowledgeRevisionCommand(
        space_id=parent.space_id,
        parent_revision_id=parent.revision_id,
        expected_parent_revision_id=parent.revision_id,
        graph_schema=parent.graph_schema,
        graph_payload=kept,
        domain_contract_ref=parent.domain_contract_ref,
        semantic_profile_ref=parent.semantic_profile_ref,
        operation_ids=[
            f"permanent-delete:{request.operation_id}",
            _decision(pending, request.target_kind, sha256_text(request.target_id)),
            _inventory(retired),
        ],
        created_at=created_at,
    )
    child = revision_from_command(command)
    build_parsed_knowledge_revision(
        child, decoded_content=decode_native_graph_payload(kept, graph_schema=child.graph_schema)
    )
    return StoredKnowledgeRevision.seal(child, kept)


def verify_checkpoint_link(
    *,
    parent: _Parent,
    child: KnowledgeRevision,
    operation_id: str,
    target_kind: str,
    target_key: str,
    receipt: DeletionReceipt,
) -> None:
    """Check one immutable ancestry link against an independently verified decision."""
    operations = child.operation_ids
    if (
        len(operations) != 3
        or operations[0] != f"permanent-delete:{operation_id}"
        or operations[1] != _decision(receipt, target_kind, target_key)
        or not re.fullmatch(_RESIDUALS + "[0-9a-f]{64}", operations[2])
        or child.space_id != parent.space_id
        or child.parent_revision_id != parent.revision_id
        or child.graph_schema != parent.graph_schema
        or child.domain_contract_ref != parent.domain_contract_ref
        or child.semantic_profile_ref != parent.semantic_profile_ref
        or child.migration_origin_ref is not None
        or parent.migration_origin_ref is not None
        or child.revision_id != receipt.result_revision_id
        or child.revision_id
        != compute_knowledge_revision_id(
            space_id=child.space_id,
            parent_revision_id=child.parent_revision_id,
            operation_ids=operations,
            graph_schema=child.graph_schema,
            graph_payload_sha256=child.graph_payload_sha256,
            domain_contract_ref=child.domain_contract_ref,
            semantic_profile_ref=child.semantic_profile_ref,
            migration_origin_ref=None,
        )
    ):
        raise PersistenceIntegrityError("deletion checkpoint link mismatch")


def verify_latest_residuals(child: KnowledgeRevision, retired: Mapping[str, str]) -> None:
    """Only the latest verified link commits to the currently surviving rows.

    A subsequent purge can change even previously retired residuals. Never
    retain their obsolete contents to reproduce an earlier inventory.
    """
    if (
        child.revision_id in retired
        or child.parent_revision_id is None
        or retired.get(child.parent_revision_id) != child.graph_payload_sha256
        or child.operation_ids[2:] != [_inventory(retired)]
    ):
        raise PersistenceIntegrityError("deletion checkpoint inventory mismatch")
