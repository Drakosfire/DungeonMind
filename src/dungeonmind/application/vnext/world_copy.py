"""Copy a pinned native World into a separately allocated native space.

This is an application boundary, not an authorization or product API: the
caller must authorize the source, keep an incomplete destination private, and
choose a unique durable operation identity for each destination.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from dungeonmind.contracts.vnext.domain import (
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
    SemanticProfileDescriptorV3,
)
from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
from dungeonmind.contracts.vnext.native_source import (
    MAX_NATIVE_TEXT_SPANS,
    NativeTextEvidenceSpanRequestV1,
    NativeTextSourceAdmissionV1,
    NativeTextSourceOriginV1,
)
from dungeonmind.contracts.vnext.space_provisioning import KnowledgeSpaceProvisioningReceipt
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .admission import visibility_visible
from .authority import revision_from_command
from .builder import NATIVE_AUDIENCE_GRAPH_SCHEMA, build_parsed_knowledge_revision
from .materialization import NATIVE_VNEXT_GRAPH_SCHEMA, decode_native_graph_payload
from .model import ParsedKnowledgeRevision
from .native_source_access import (
    _open_admitted_native_text_records,
    _open_native_text_source_access_from_graph,
    _read_context_graph,
    _verified_source_domain,
)
from .native_source_admission import publish_native_text_source_evidence
from .ports import NativeSourceEvidenceRepository
from .publication import _publish_validated_command, get_publication_receipt
from .record_revision import RecordGraphRead
from .records import StoredKnowledgeRevision
from .space_provisioning import create_empty_space


class NativeWorldCopyError(ValueError):
    """A snapshot cannot be copied without losing authority or fidelity."""


@dataclass(frozen=True, slots=True)
class NativeWorldCopyResult:
    space_id: str
    revision_id: str
    source_space_id: str
    source_revision_id: str
    binding_sha256: str


NativeWorldCopySourceCheck = Callable[[ParsedKnowledgeRevision, int], None]


def _source_material(
    repository: NativeSourceEvidenceRepository,
    source_space_id: str,
    source_revision_id: str,
    domain_contract: DomainContractDescriptor,
    audience_labels: Sequence[str],
    *,
    check_source: NativeWorldCopySourceCheck | None = None,
    group_source_reads: bool = False,
) -> tuple[
    StoredKnowledgeRevision | RecordGraphRead, dict[str, Any], dict[tuple[str, str], Any]
]:
    stored, load_rows = _read_context_graph(
        repository, source_space_id, source_revision_id, prefer_rows=True,
    )
    if stored.revision.graph_schema not in (
        NATIVE_VNEXT_GRAPH_SCHEMA,
        NATIVE_AUDIENCE_GRAPH_SCHEMA,
    ):
        raise NativeWorldCopyError("source revision unavailable")
    domain_snapshot = _verified_source_domain(stored.revision, domain_contract)
    if isinstance(stored, RecordGraphRead):
        graph = json.loads(stored._payload_json)

        def load_copy_rows() -> dict[str, Any]:
            return graph

        load_rows = load_copy_rows
    else:
        graph = stored.graph_payload
    context = _open_native_text_source_access_from_graph(
        repository, source_space_id, source_revision_id, stored, load_rows,
        domain_snapshot, audience_labels,
    )
    if any(
        not visibility_visible(
            assertion.metadata.visibility,
            audience=context.audience_labels,
            declared_labels=context.declared_visibility_labels,
        )
        for assertion in context.parsed.assertions_by_id.values()
    ):
        raise NativeWorldCopyError(
            "source graph contains assertions outside the authorized audience"
        )
    if check_source is not None:
        payload_json = (
            stored._payload_json if isinstance(stored, RecordGraphRead)
            else canonical_json(stored.graph_payload)
        )
        check_source(context.parsed, len(payload_json.encode("utf-8")))
    if not isinstance(stored, RecordGraphRead):
        graph = copy.deepcopy(graph)
    evidence_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for evidence in graph["evidence"]:
        # Native text admission cannot reproduce opaque external locators.
        if any(evidence.get(key) for key in ("locator", "uri", "source_locator", "line_ref")):
            raise NativeWorldCopyError("source evidence contains unsupported locators")
        if (
            not evidence.get("can_open_source")
            or not evidence.get("can_highlight_span")
            or not evidence.get("source_span_ref_id")
        ):
            raise NativeWorldCopyError("source evidence is not an openable native text span")
        key = (evidence["source_artifact_id"], evidence["source_revision_id"])
        evidence_groups.setdefault(key, []).append(evidence)
    if any(len(evidence) > MAX_NATIVE_TEXT_SPANS for evidence in evidence_groups.values()):
        raise NativeWorldCopyError("source has too many spans for one native admission")

    groups = {}
    with context.source_view.read_scope() as view:
        scoped = replace(context, source_view=view)
        # Generic repositories keep their individual reads, including any host policy wrappers.
        load = getattr(view, "_get_native_text_source_group", None) if group_source_reads else None
        for key, evidence_rows in evidence_groups.items():
            opened_rows = _open_admitted_native_text_records(
                scoped, [evidence["evidence_ref_id"] for evidence in evidence_rows], load=load,
            )
            for evidence, (opened, native) in zip(evidence_rows, opened_rows, strict=True):
                if opened.status != "available":
                    raise NativeWorldCopyError(
                        "source evidence is unavailable to the authorized audience"
                    )
                if (
                    native is None
                    or opened.body_text is None
                    or opened.body_sha256 is None
                    or opened.span_start_byte is None
                    or opened.span_end_byte is None
                    or opened.span_sha256 is None
                ):
                    raise PersistenceIntegrityError("available source evidence is incomplete")
                if native.source_artifact.uri or native.source_revision.locator:
                    raise NativeWorldCopyError("source contains unsupported external locators")
                if key not in groups:
                    if load is None:
                        snapshot = view.get_native_metadata_snapshot(
                            artifact_ids=[key[0]], revision_ids=[key[1]],
                        )
                        origin = snapshot.get_origin(*key)
                    else:
                        origin = native.origin
                    origin = origin or NativeTextSourceOriginV1(
                        namespace="dungeonmind.native-copy", object_id=key[0], revision_id=key[1],
                    )
                    groups[key] = {
                        "artifact": native.source_artifact, "revision": native.source_revision,
                        "body_text": opened.body_text, "body_sha256": opened.body_sha256,
                        "origin": origin, "spans": [],
                    }
                group = groups[key]
                if (
                    group["body_text"] != opened.body_text
                    or group["artifact"] != native.source_artifact
                    or group["revision"] != native.source_revision
                ):
                    raise NativeWorldCopyError("source revision is inconsistent")
                group["spans"].append(
                    NativeTextEvidenceSpanRequestV1(
                        client_ref=evidence["evidence_ref_id"],
                        evidence_role=evidence["evidence_role"],
                        start_byte=opened.span_start_byte,
                        end_byte=opened.span_end_byte,
                        expected_slice_sha256=opened.span_sha256,
                        domain_metadata=evidence.get("domain_metadata", []),
                    )
                )
    return stored, graph, groups


def _check_profile(
    source: StoredKnowledgeRevision | RecordGraphRead,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
) -> None:
    ref = source.revision.semantic_profile_ref
    if (
        ref.profile_id != semantic_profile.profile_id
        or ref.profile_revision != semantic_profile.profile_revision
        or ref.descriptor_sha256 != canonical_sha256(semantic_profile.model_dump(mode="json"))
    ):
        raise NativeWorldCopyError("source semantic profile differs")


def _command(
    space_id: str,
    parent: StoredKnowledgeRevision,
    payload: dict[str, Any],
    operation_id: str,
    created_at: datetime,
) -> PublishKnowledgeRevisionCommand:
    command = PublishKnowledgeRevisionCommand(
        space_id=space_id,
        parent_revision_id=parent.revision.revision_id,
        expected_parent_revision_id=parent.revision.revision_id,
        operation_ids=[operation_id],
        graph_schema=parent.revision.graph_schema,
        graph_payload=payload,
        domain_contract_ref=parent.revision.domain_contract_ref,
        semantic_profile_ref=parent.revision.semantic_profile_ref,
        migration_origin_ref=None,
        created_at=created_at,
    )
    build_parsed_knowledge_revision(
        revision=revision_from_command(command),
        decoded_content=decode_native_graph_payload(payload, graph_schema=command.graph_schema),
    )
    return command


def _copy_binding(
    operation_id: str,
    source_space_id: str,
    source_revision_id: str,
    created_at: datetime,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
    audience_labels: Sequence[str],
) -> str:
    if any(
        not isinstance(v, str) or not v.strip() or v != v.strip()
        for v in (operation_id, source_space_id, source_revision_id)
    ):
        raise NativeWorldCopyError("exact operation and source identities are required")
    if created_at.utcoffset() is None:
        raise NativeWorldCopyError("copy time must be timezone-aware")
    if any(not isinstance(v, str) or not v.strip() or v != v.strip() for v in audience_labels):
        raise NativeWorldCopyError("invalid audience labels")
    labels = tuple(sorted(set(audience_labels)))
    return canonical_sha256(
        {
            "source_space_id": source_space_id,
            "source_revision_id": source_revision_id,
            "created_at": created_at.isoformat(),
            "domain": domain_contract.model_dump(mode="json"),
            "profile": semantic_profile.model_dump(mode="json"),
            "audience_labels": labels,
        }
    )


def _copied_admission(
    target: str,
    parent_id: str,
    created_at: datetime,
    binding: str,
    key: tuple[str, str],
    group: dict[str, Any],
) -> NativeTextSourceAdmissionV1:
    artifact = group["artifact"]
    source_binding = canonical_sha256(
        {"binding": binding, "artifact": key[0], "revision": key[1]}
    )
    admission_id = f"native-copy-source:{source_binding}"
    return NativeTextSourceAdmissionV1(
        space_id=target,
        admission_id=admission_id,
        expected_parent_revision_id=parent_id,
        created_at=created_at,
        body_text=group["body_text"],
        expected_body_sha256=group["body_sha256"],
        source_classification=artifact.source_classification,
        authority=artifact.authority,
        visibility=artifact.visibility,
        foreign_refs=artifact.foreign_refs,
        domain_metadata=artifact.domain_metadata,
        origin=group["origin"],
        spans=group["spans"],
    )


def _rebind_copy_evidence(graph: dict[str, Any], evidence_map: dict[str, str]) -> None:
    expected = {item["evidence_ref_id"] for item in graph["evidence"]}
    if set(evidence_map) != expected:
        raise PersistenceIntegrityError("copied evidence is incomplete")
    for assertion in graph["assertions"]:
        assertion["metadata"]["evidence_ref_ids"] = [
            evidence_map[x] for x in assertion["metadata"]["evidence_ref_ids"]
        ]
    for alias in graph["aliases"]:
        alias["evidence_ref_ids"] = [evidence_map[x] for x in alias["evidence_ref_ids"]]


def copy_native_world(
    *,
    repository: NativeSourceEvidenceRepository,
    operation_id: str,
    source_space_id: str,
    source_revision_id: str,
    created_at: datetime,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
    audience_labels: Sequence[str] = (),
    check_source: NativeWorldCopySourceCheck | None = None,
) -> NativeWorldCopyResult:
    """Copy all supported source records and return the isolated baseline revision.

    The same operation ID and exact inputs replay to the same result. The caller
    must keep the destination private until this method succeeds. Unsupported or
    inaccessible source evidence fails closed; it is never omitted.
    A fresh copy can check the immutable source and its canonical UTF-8 byte size
    before allocating the destination.
    """
    binding = _copy_binding(
        operation_id, source_space_id, source_revision_id, created_at, domain_contract,
        semantic_profile, audience_labels,
    )
    labels = tuple(sorted(set(audience_labels)))
    allocation = f"native-world-copy:{operation_id}"
    get_allocation = getattr(repository, "get_space_provisioning_receipt", None)
    if not callable(get_allocation):
        raise NativeWorldCopyError("repository does not support allocation recovery")
    existing = get_allocation(allocation)
    if existing is not None and not isinstance(existing, KnowledgeSpaceProvisioningReceipt):
        raise PersistenceIntegrityError("copy allocation receipt type is invalid")
    material = None
    if existing is None:
        material = _source_material(
            repository, source_space_id, source_revision_id, domain_contract, labels,
            check_source=check_source,
        )
        _check_profile(material[0], semantic_profile)
        graph_schema = material[0].revision.graph_schema
    else:
        initial = repository.get_revision(
            existing.space_id, existing.publication_receipt.published_revision_id
        )
        if initial is None:
            raise PersistenceIntegrityError("copy genesis unavailable")
        graph_schema = initial.revision.graph_schema
    genesis = create_empty_space(
        repository=repository,
        allocation_id=allocation,
        created_at=created_at,
        domain_contract=domain_contract,
        semantic_profile=semantic_profile,
        graph_schema=graph_schema,
    )
    target = genesis.space_id
    if target == source_space_id:
        raise PersistenceIntegrityError("copy destination equals source")
    initial = repository.get_revision(target, genesis.publication_receipt.published_revision_id)
    if initial is None:
        raise PersistenceIntegrityError("copy genesis unavailable")
    bind = _command(
        target, initial, initial.graph_payload, f"native-copy-binding:{binding}", created_at
    )
    bound = _publish_validated_command(
        bind, publication_id="native-copy-binding", repository=repository
    )
    complete = get_publication_receipt(target, "native-copy-complete", repository=repository)
    if complete is not None:
        result = repository.get_revision(target, complete.published_revision_id)
        if result is None or result.revision.operation_ids != [f"native-copy-graph:{binding}"]:
            raise PersistenceIntegrityError("copy completion binding differs")
        return NativeWorldCopyResult(
            target, complete.published_revision_id, source_space_id, source_revision_id, binding
        )
    if material is None:
        material = _source_material(
            repository, source_space_id, source_revision_id, domain_contract, labels
        )
    source, graph, groups = material
    _check_profile(source, semantic_profile)
    if source.revision.graph_schema != graph_schema:
        raise PersistenceIntegrityError("copy source schema differs from allocated destination")
    evidence_map = {}
    parent_id = bound.published_revision_id
    for key in sorted(groups):
        group = groups[key]
        request = _copied_admission(target, parent_id, created_at, binding, key, group)
        receipt = publish_native_text_source_evidence(
            repository=repository,
            request=request,
            domain_contract=domain_contract,
            semantic_profile=semantic_profile,
        )
        for item in receipt.bindings:
            if item.client_ref in evidence_map:
                raise PersistenceIntegrityError("duplicate copied evidence binding")
            evidence_map[item.client_ref] = item.evidence_ref_id
        parent_id = receipt.published_revision_id
    _rebind_copy_evidence(graph, evidence_map)
    parent = repository.get_revision(target, parent_id)
    if parent is None:
        raise PersistenceIntegrityError("copied source parent unavailable")
    graph["evidence"] = parent.graph_payload["evidence"]
    command = _command(target, parent, graph, f"native-copy-graph:{binding}", created_at)
    receipt = _publish_validated_command(
        command, publication_id="native-copy-complete", repository=repository
    )
    return NativeWorldCopyResult(
        target, receipt.published_revision_id, source_space_id, source_revision_id, binding
    )
