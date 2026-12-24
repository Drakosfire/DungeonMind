"""Deletion children preserve unrelated records and commit to the latest residuals."""

import json
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from dungeonmind.application.vnext.authority import verify_stored_revision
from dungeonmind.application.vnext.deletion import DeletionRefused, survivors
from dungeonmind.application.vnext.record_add import plan_record_add
from dungeonmind.application.vnext.record_checkpoint import (
    deletion_checkpoint,
    verify_checkpoint_link,
    verify_latest_residuals,
)
from dungeonmind.contracts.vnext.deletion import DeletionCounts, DeletionReceipt, DeletionRequest
from dungeonmind.domain.canonical import canonical_sha256, sha256_text
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.unit.test_vnext_cas_publication import NOW, SPACE
from tests.unit.test_vnext_prospective_publication import _assertion, _entity
from tests.unit.test_vnext_record_add import _args, _batch, _matches, _seed


def _add(modern=False):
    _, snapshot = _seed(modern)
    batch = _batch([_entity(), _assertion()], modern)
    params: dict[str, Any] = _args(snapshot.revision, batch)
    add = plan_record_add(**params, read=_matches)
    graph = snapshot.graph_payload
    for collection, _, body in add.rows:
        graph[collection].append(json.loads(body))
    graph["entities"].sort(key=lambda item: item["entity_id"])
    graph["assertions"].sort(key=lambda item: item["assertion_id"])
    ids = {item.result_kind: item.durable_id for item in add.bindings}
    return add.revision, graph, ids


def _prepare(parent, graph, kind, target, previous=()) -> dict[str, Any]:
    request = DeletionRequest(
        operation_id=str(UUID(int=1 + len(previous))),
        owner_subject="account:owner",
        managed_world_id="managed:example",
        space_id=SPACE,
        catalog_revision=1,
        binding_version=1,
        inventory_sha256="a" * 64,
        expected_revision_id=parent.revision_id,
        target_kind=kind,
        target_id=target,
    )
    kept = survivors(graph, request)
    retired = {rid: canonical_sha256(kept) for rid in (*previous, parent.revision_id)}
    zero = dict.fromkeys(DeletionCounts.model_fields, 0)
    delta = {key: len(rows) - len(kept[key]) for key, rows in graph.items()}
    counts = DeletionCounts.model_validate({**zero, **delta, "revisions": len(retired)})
    protected = DeletionCounts.model_validate({**zero, **{k: len(v) for k, v in kept.items()}})
    pending = DeletionReceipt(
        request_sha256=canonical_sha256(request.wire()),
        preview_sha256="b" * 64,
        purge_id="purge:" + canonical_sha256(request.operation_id),
        counts=counts,
        protected_shared=protected,
        result_revision_id=None,
    )
    return dict(
        parent=parent,
        graph=graph,
        request=request,
        pending=pending,
        retired=retired,
        created_at=NOW,
    )


def _proof(args, child) -> dict[str, Any]:
    req = args["request"]
    return dict(
        parent=args["parent"],
        child=child,
        operation_id=req.operation_id,
        target_kind=req.target_kind,
        target_key=sha256_text(req.target_id),
        receipt=args["pending"].model_copy(update={"result_revision_id": child.revision_id}),
    )


@pytest.mark.parametrize("modern", [False, True])
def test_second_purge_replaces_residual_proof_and_preserves_both_links(modern):
    parent, graph, ids = _add(modern)
    args = _prepare(parent, graph, "assertion", ids["assertion"])
    first = deletion_checkpoint(**args)
    verify_stored_revision(first)
    proof = _proof(args, first.revision)
    verify_checkpoint_link(**proof)
    verify_latest_residuals(first.revision, args["retired"])
    assert ids["assertion"] not in first._payload_json
    assert ids["entity"] in first._payload_json
    assert ids["assertion"] not in first.revision.model_dump_json()
    next_args = _prepare(
        first.revision, first.graph_payload, "entity", ids["entity"], (parent.revision_id,)
    )
    second = deletion_checkpoint(**next_args)
    verify_stored_revision(second)
    verify_checkpoint_link(**proof)
    verify_checkpoint_link(**_proof(next_args, second.revision))
    latest = next_args["retired"]
    verify_latest_residuals(second.revision, dict(reversed(list(latest.items()))))
    assert second.graph_payload == _seed(modern)[1].graph_payload
    assert latest[parent.revision_id] != args["retired"][parent.revision_id]
    for drift in (
        args["retired"],
        {first.revision.revision_id: second.graph_payload_sha256},
        {**latest, parent.revision_id: "0" * 64},
        {**latest, "rev:" + "a" * 32: "1" * 64},
    ):
        with pytest.raises(PersistenceIntegrityError, match="inventory"):
            verify_latest_residuals(second.revision, drift)


def test_checkpoint_rejects_replaced_ledger_fields_or_header():
    parent, graph, ids = _add()
    args = _prepare(parent, graph, "entity", ids["entity"])
    stored = deletion_checkpoint(**args)
    child = stored.revision
    proof = _proof(args, child)
    receipt = proof["receipt"]
    for patch in (
        {"request_sha256": "a" * 64},
        {"preview_sha256": "a" * 64},
        {"purge_id": "purge:" + "0" * 64},
        {"result_revision_id": parent.revision_id},
        {"counts": receipt.protected_shared},
    ):
        with pytest.raises(PersistenceIntegrityError, match="link"):
            verify_checkpoint_link(**{**proof, "receipt": receipt.model_copy(update=patch)})
    for patch in (
        {"target_kind": "assertion"},
        {"target_key": "0" * 64},
        {"operation_id": str(UUID(int=42))},
        {"child": child.model_copy(update={"graph_payload_sha256": "a" * 64})},
        {"child": child.model_copy(update={"operation_ids": child.operation_ids[:1]})},
        {"parent": parent.model_copy(update={"graph_schema": "foreign"})},
    ):
        with pytest.raises(PersistenceIntegrityError, match="link"):
            verify_checkpoint_link(**{**proof, **patch})
    retry = deletion_checkpoint(**{**args, "created_at": NOW + timedelta(days=1)})
    assert retry.revision.revision_id == child.revision_id


def test_refuse_wrong_parent_incomplete_inventory_and_mismatched_counts():
    parent, graph, ids = _add()
    args = _prepare(parent, graph, "entity", ids["entity"])
    pending = args["pending"]
    with pytest.raises(DeletionRefused, match="stale_revision"):
        deletion_checkpoint(**{**args, "parent": _seed()[1].revision})
    for patch in (
        {"retired": {}},
        {"retired": {parent.revision_id: "0" * 64}},
        {"pending": pending.model_copy(update={"result_revision_id": "already"})},
        {"pending": pending.model_copy(update={"counts": pending.protected_shared})},
        {"pending": pending.model_copy(update={"request_sha256": "0" * 64})},
    ):
        with pytest.raises(PersistenceIntegrityError, match="checkpoint"):
            deletion_checkpoint(**{**args, **patch})


def test_inventory_is_part_of_identity_even_when_current_graph_is_unchanged():
    parent, graph, ids = _add()
    args = _prepare(parent, graph, "entity", ids["entity"])
    previous = "rev:" + "c" * 32
    left, right = [
        deletion_checkpoint(**{**args, "retired": {**args["retired"], previous: value * 64}})
        for value in ("0", "1")
    ]
    assert left.graph_payload == right.graph_payload
    assert left.revision.revision_id != right.revision.revision_id
    substituted = left.revision.model_copy(update={"operation_ids": right.revision.operation_ids})
    with pytest.raises(PersistenceIntegrityError, match="link"):
        verify_checkpoint_link(**_proof(args, substituted))


def test_repeated_deletion_refuses_damaged_parent_even_if_damage_would_be_erased():
    parent, graph, ids = _add()
    first = deletion_checkpoint(**_prepare(parent, graph, "assertion", ids["assertion"]))
    args = _prepare(first.revision, first.graph_payload, "entity", ids["entity"])
    args["graph"]["entities"].reverse()
    with pytest.raises(PersistenceIntegrityError, match="parent graph"):
        deletion_checkpoint(**args)
