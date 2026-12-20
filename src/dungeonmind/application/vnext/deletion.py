"""Pure authorization checks and graph closure for confirmed permanent deletion."""

from typing import Any

from dungeonmind.contracts.vnext.deletion import DeletionAction, DeletionRequest, DeletionScope
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import DungeonMindError


class DeletionRefused(DungeonMindError):
    code = "deletion_refused"

    def __init__(self, reason: str, *, blockers: dict[str, int] | None = None) -> None:
        self.reason = reason
        super().__init__(reason, details={"reason": reason, "blockers": blockers or {reason: 1}})


def check_scope(
    request: DeletionRequest,
    scope: DeletionScope,
    action: DeletionAction,
    digest: str | None,
    purge_id: str | None = None,
) -> dict[str, int]:
    """Authorize before any native lookup, including idempotent replay."""
    if (
        scope.actor_subject != scope.owner_subject
        or request.owner_subject != scope.owner_subject
        or request.managed_world_id != scope.managed_world_id
        or request.space_id != scope.space_id
    ):
        raise DeletionRefused("unavailable")
    if (
        request.catalog_revision != scope.catalog_revision
        or request.binding_version != scope.binding_version
        or request.inventory_sha256 != scope.inventory_sha256
        or request.absent_provisioning_id != scope.absent_provisioning_id
    ):
        raise DeletionRefused("stale_binding")
    if scope.mode == "recovery" and action == "preview":
        raise DeletionRefused("unavailable")
    if scope.mode == "active" and not scope.exclusive:
        raise DeletionRefused("shared_or_busy")
    if action == "cancel" and (scope.mode != "active" or not scope.cancellation_authorized):
        raise DeletionRefused("cancellation_not_authorized")
    blockers: dict[str, int] = {}
    if (
        scope.mode == "active"
        and request.target_kind == "pdf_revision"
        and action not in ("cancel", "decision")
    ):
        dependencies = {
            "dependent_citations": scope.dependent_citations,
            "publication_dependency": scope.dependent_publications,
            "shared_source_bytes": scope.shared_byte_references,
        }
        if None in dependencies.values():
            raise DeletionRefused("dependency_inventory_required")
        blockers = {code: n for code, n in dependencies.items() if n}
        if blockers and action != "preview":
            raise DeletionRefused(next(iter(blockers)), blockers=blockers)
    if action != "preview" and (
        type(digest) is not str
        or type(purge_id) is not str
        or scope.confirmed_purge_id != purge_id
        or scope.fenced_request_sha256 != canonical_sha256(request.wire())
        or scope.confirmed_preview_sha256 != digest
    ):
        raise DeletionRefused("confirmation_required")
    return blockers


def survivors(graph: dict[str, Any], request: DeletionRequest) -> dict[str, Any]:
    """Only typed graph references imply ownership. Evidence is independently owned."""
    if set(graph) != {"entities", "assertions", "aliases", "evidence"}:
        raise DeletionRefused("unsupported_graph")
    target = request.target_id
    if request.target_kind == "assertion":
        return {
            **graph,
            "assertions": [a for a in graph["assertions"] if a["assertion_id"] != target],
        }
    if request.target_kind != "entity":
        raise DeletionRefused("unsupported_target")
    return {
        "entities": [e for e in graph["entities"] if e["entity_id"] != target],
        "aliases": [a for a in graph["aliases"] if a["entity_id"] != target],
        "assertions": [
            a
            for a in graph["assertions"]
            if a["subject_entity_id"] != target
            and not (a["value"]["kind"] == "entity_ref" and a["value"]["entity_id"] == target)
        ],
        "evidence": graph["evidence"],
    }
