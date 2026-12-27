"""Copy a caller-authorized Graph pin into independently owned record storage."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import Connection

from ...application.vnext.publication import _command_from_stored
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision, RecordVersions, change_digest
from ...application.vnext.space_provisioning import create_empty_space
from ...application.vnext.world_copy import (
    NativeWorldCopyResult,
    NativeWorldCopySourceCheck,
    _check_profile,
    _copied_admission,
    _copy_binding,
    _rebind_copy_evidence,
    _source_material,
)
from ...contracts.vnext.domain import (
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
    SemanticProfileDescriptorV3,
)
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...contracts.vnext.native_source import NativeTextSourceAdmissionV1
from ...contracts.vnext.publication import KnowledgePublicationReceipt
from ...contracts.vnext.space_provisioning import KnowledgeSpaceProvisioningReceipt
from ...domain.canonical import canonical_json, canonical_sha256, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import (
    RecordAppend,
    RecordTransition,
    _header,
    _publication_header,
    _read_record_receipt,
    _verify_transition,
    commit_record_append,
)
from .record_head import _registered_header
from .record_initialization import PostgresRecordGenesisRepository
from .record_source import RecordSourceCommand
from .relational_history import _KEYS
from .vnext_knowledge import _read_receipt, _read_revision, _read_space_provisioning_receipt
from .vnext_sources import PostgresNativeSourceEvidenceRepository

_BINDING = "native-copy-binding"
_COMPLETE = "native-copy-complete"

CopyDescriptors = tuple[
    DomainContractDescriptor, SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
]


class SavedWorldCopyAllocationMismatch(PersistenceIntegrityError):
    """The host's saved destination no longer matches this allocation."""


@dataclass(frozen=True, slots=True)
class SavedRecordWorldCopy:
    operation_id: str
    source_space_id: str
    source_revision_id: str
    copy_space_id: str
    copy_revision_id: str
    created_at: datetime
    audience_labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OpenedRecordWorldCopy:
    copy: NativeWorldCopyResult
    descriptors: CopyDescriptors


def _stage_command_digest(operation: str, parent_id: str, created_at: datetime) -> str:
    return canonical_sha256([operation, parent_id, created_at.isoformat()])


def _audit_copy_transition(
    conn: Connection[Any],
    child: RecordRevision,
    publication_id: str,
    opened: RecordVersions,
    closed: RecordVersions,
) -> bool:
    if not _verify_copy_stage_identity(conn, child, publication_id):
        return False
    if (
        closed
        or not {kind for kind, _ in opened} <= {"entities", "assertions", "aliases"}
        or any(position is not None for position, _ in opened.values())
        or len(opened) > child.opened
    ):
        raise PersistenceIntegrityError("invalid copy stage records")
    return True


def _verify_copy_stage_identity(
    conn: Connection[Any], child: RecordRevision, publication_id: str,
) -> bool:
    if publication_id not in {_BINDING, _COMPLETE}:
        return False
    prefix = _BINDING if publication_id == _BINDING else "native-copy-graph"
    if len(child.operation_ids) != 1:
        raise PersistenceIntegrityError("invalid copy stage operation")
    operation = child.operation_ids[0]
    match = re.fullmatch(rf"{prefix}:([0-9a-f]{{64}})", operation)
    if (
        match is None
        or child.command_sha256
        != _stage_command_digest(operation, child.parent_revision_id, child.created_at)
        or child.closed
    ):
        raise PersistenceIntegrityError("invalid copy stage records")

    if publication_id == _BINDING:
        allocations = conn.execute(
            """SELECT allocation_id FROM dungeonmind.knowledge_space_provisioning_receipts
               WHERE space_id=%s LIMIT 2""",
            (child.space_id,),
        ).fetchall()
        if len(allocations) != 1 or child.opened != 0:
            raise PersistenceIntegrityError("invalid copy binding stage")
        key = allocations[0]["allocation_id"]
        receipt = _read_space_provisioning_receipt(conn, key)
        if (
            not key.startswith("native-world-copy:")
            or receipt is None
            or receipt.space_id != child.space_id
            or receipt.publication_receipt.published_revision_id != child.parent_revision_id
        ):
            raise PersistenceIntegrityError("copy binding does not follow its allocation")
    else:
        binding = conn.execute(
            """SELECT published_revision_id FROM dungeonmind.knowledge_publication_receipts
               WHERE space_id=%s AND publication_id=%s""",
            (child.space_id, _BINDING),
        ).fetchone()
        if binding is None:
            raise PersistenceIntegrityError("missing copy binding")
        bound, _ = _header(conn, child.space_id, binding["published_revision_id"])
        if not isinstance(bound, RecordRevision) or bound.operation_ids != (
            f"{_BINDING}:{match.group(1)}",
        ):
            raise PersistenceIntegrityError("copy completion binding differs")
    return True


def _publish_copy_stage(
    database: PostgresDatabase,
    *,
    parent: KnowledgeRevision | RecordRevision,
    publication_id: str,
    operation: str,
    created_at: datetime,
    rows: tuple[tuple[str, str, str], ...],
    check_access: Callable[[Connection[Any]], None],
) -> str:
    opened = {(kind, identity): (None, sha256_text(body)) for kind, identity, body in rows}
    revision = RecordRevision(
        space_id=parent.space_id,
        parent_revision_id=parent.revision_id,
        operation_ids=(operation,),
        created_at=created_at,
        graph_schema=parent.graph_schema,
        domain_contract_ref=parent.domain_contract_ref,
        semantic_profile_ref=parent.semantic_profile_ref,
        migration_origin_ref=parent.migration_origin_ref,
        command_sha256=_stage_command_digest(operation, parent.revision_id, created_at),
        change_sha256=change_digest(opened=opened, closed={}),
        opened=len(rows),
        closed=0,
    )
    intent = RecordPublicationIntent.from_plan(publication_id, revision)

    def audit_completion(conn: Connection[Any], stored: RecordTransition) -> None:
        _audit_copy_transition(conn, stored.revision, _COMPLETE, stored.opened, stored.closed)

    commit_record_append(
        database,
        intent=intent,
        check_access=check_access,
        expected_parent_revision_id=parent.revision_id,
        plan_locked=lambda conn, locked: RecordAppend(revision, rows, lambda *_: None),
        allow_empty=True,
        verify_locked_transition=audit_completion if publication_id == _COMPLETE else None,
    )
    return revision.revision_id


def read_native_copy_completion(
    database: PostgresDatabase, *, space_id: str, expected_revision_id: str,
) -> bool:
    """Verify the historical completion pinned by a guest's local binding."""
    with database._revision_snapshot() as conn:
        return _read_copy_completion(
            conn, space_id, expected_revision_id=expected_revision_id,
        ) == expected_revision_id


def _read_copy_completion(
    conn: Connection[Any],
    space_id: str,
    *,
    expected_revision_id: str | None = None,
    binding: str | None = None,
    previously_verified: bool = False,
) -> str | None:
    if previously_verified and (expected_revision_id is None or binding is None):
        raise ValueError("saved copy verification requires an exact revision and binding")
    row = conn.execute(
        """SELECT p.schema_version,p.published_revision_id,
                  r.retired_payload_sha256 IS NOT NULL AS retired
           FROM dungeonmind.knowledge_publication_receipts p
           JOIN dungeonmind.knowledge_revisions r
             ON r.space_id=p.space_id AND r.revision_id=p.published_revision_id
           WHERE p.space_id=%s AND p.publication_id=%s""",
        (space_id, _COMPLETE),
    ).fetchone()
    if row is None:
        return None
    revision_id = row["published_revision_id"]
    if expected_revision_id is not None and expected_revision_id != revision_id:
        return None
    if previously_verified and (
        row["schema_version"] == "dm_knowledge_publication_receipt_v1" or row["retired"]
    ):
        return None
    if row["schema_version"] == "dm_knowledge_publication_receipt_v1":
        receipt = _read_receipt(conn, space_id, _COMPLETE)
        if receipt is None:
            raise PersistenceIntegrityError("copy completion proof is missing")
        if binding is not None:
            _verify_legacy_completion(conn, receipt, binding)
        return revision_id
    revision, step = _publication_header(conn, space_id, revision_id, retired=row["retired"])
    if not isinstance(revision, RecordRevision) or len(revision.operation_ids) != 1:
        raise PersistenceIntegrityError("copy completion requires a record publication")
    operation = revision.operation_ids[0]
    if not operation.startswith("native-copy-graph:") or (
        binding is not None and operation != f"native-copy-graph:{binding}"
    ):
        raise PersistenceIntegrityError("copy completion binding differs")
    if row["retired"]:
        from .record_retired_add import _audit_retired_add

        _audit_retired_add(conn, revision, step)
        return revision_id
    intent = RecordPublicationIntent.from_plan(_COMPLETE, revision)
    if previously_verified:
        _registered_header(conn, space_id, None)
        v2_receipt = _read_record_receipt(conn, space_id, _COMPLETE)
        if v2_receipt is None:
            raise PersistenceIntegrityError("copy completion proof is missing")
        intent.verify_header(receipt=v2_receipt, revision=revision)
        _verify_copy_stage_identity(conn, revision, _COMPLETE)
        return revision_id
    transition = _verify_transition(conn, intent)
    if transition is None or transition.revision != revision:
        raise PersistenceIntegrityError("copy completion proof is missing")
    _audit_copy_transition(conn, revision, _COMPLETE, transition.opened, transition.closed)
    return revision_id


def reopen_record_native_world(
    database: PostgresDatabase,
    *,
    operation_id: str,
    source_space_id: str,
    source_revision_id: str,
    copy_space_id: str,
    copy_revision_id: str,
    created_at: datetime,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
    audience_labels: Sequence[str] = (),
) -> NativeWorldCopyResult | None:
    """Read a copy whose completed, verified pin the authorized host saved.

    Recheck the live registration, allocation, source binding, revision and
    receipt in one snapshot. Use the full copy recovery path when the saved
    pin cannot select a retained record completion.
    """
    binding = _copy_binding(
        operation_id, source_space_id, source_revision_id, created_at,
        domain_contract, semantic_profile, audience_labels,
    )
    selection = SavedRecordWorldCopy(
        operation_id, source_space_id, source_revision_id, copy_space_id, copy_revision_id,
        created_at, tuple(audience_labels),
    )
    with database._revision_snapshot() as conn:
        if _saved_copy_allocation(conn, selection) is None:
            raise PersistenceIntegrityError("saved copy differs from its allocation")
        return _reopen_saved_copy(conn, selection, binding)


def reopen_bound_record_native_world(
    database: PostgresDatabase,
    *,
    selection: SavedRecordWorldCopy,
    resolve_descriptors: Callable[[KnowledgeRevision | RecordRevision], CopyDescriptors],
) -> OpenedRecordWorldCopy | None:
    """Verify a saved copy and resolve the descriptors of its allocation in one read.

    The authorized host supplies the saved scope and resolves immutable
    descriptors from the checked allocation header. A missing allocation or
    unmatched completion leaves the host's full recovery path available.
    """
    pin = selection
    with database._revision_snapshot() as conn:
        allocation = _saved_copy_allocation(conn, pin)
        if allocation is None:
            return None
        genesis, _ = _header(
            conn, allocation.space_id, allocation.publication_receipt.published_revision_id,
        )
        descriptors = resolve_descriptors(genesis)
        binding = _copy_binding(
            pin.operation_id, pin.source_space_id, pin.source_revision_id, pin.created_at,
            *descriptors, pin.audience_labels,
        )
        result = _reopen_saved_copy(conn, pin, binding)
    return None if result is None else OpenedRecordWorldCopy(result, descriptors)


def _saved_copy_allocation(
    conn: Connection[Any], pin: SavedRecordWorldCopy,
) -> KnowledgeSpaceProvisioningReceipt | None:
    allocation = _read_space_provisioning_receipt(conn, f"native-world-copy:{pin.operation_id}")
    if allocation is not None and allocation.space_id != pin.copy_space_id:
        raise SavedWorldCopyAllocationMismatch("saved copy differs from its allocation")
    return allocation


def _reopen_saved_copy(
    conn: Connection[Any], pin: SavedRecordWorldCopy, binding: str,
) -> NativeWorldCopyResult | None:
    if pin.copy_space_id == pin.source_space_id:
        raise PersistenceIntegrityError("copy destination equals source")
    complete = _read_copy_completion(
        conn, pin.copy_space_id, expected_revision_id=pin.copy_revision_id,
        binding=binding, previously_verified=True,
    )
    if complete is None:
        return None
    return NativeWorldCopyResult(
        pin.copy_space_id, complete, pin.source_space_id, pin.source_revision_id, binding,
    )


def _verify_legacy_completion(
    conn: Connection[Any], receipt: KnowledgePublicationReceipt, binding: str,
) -> None:
    stored = _read_revision(
        conn, receipt.space_id, receipt.published_revision_id, materialize_import=True,
    )
    if (
        stored is None
        or stored.revision.operation_ids != [f"native-copy-graph:{binding}"]
        or stored.revision.parent_revision_id != receipt.expected_parent_revision_id
        or stored.graph_payload_sha256 != receipt.graph_payload_sha256
        or canonical_sha256(_command_from_stored(stored).model_dump(mode="json"))
        != receipt.command_sha256
    ):
        raise PersistenceIntegrityError("copy completion binding differs")


def copy_record_native_world(
    database: PostgresDatabase,
    *,
    operation_id: str,
    source_space_id: str,
    source_revision_id: str,
    created_at: datetime,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
    audience_labels: Sequence[str] = (),
    check_source: NativeWorldCopySourceCheck | None = None,
) -> NativeWorldCopyResult:
    """Copy a caller-authorized pin and keep incomplete copies private.

    A fresh copy can check the immutable source and its canonical UTF-8 byte
    size before allocating the destination.
    """
    binding = _copy_binding(
        operation_id, source_space_id, source_revision_id, created_at, domain_contract,
        semantic_profile, audience_labels,
    )
    source_repo = PostgresNativeSourceEvidenceRepository(database)
    genesis_repo = PostgresRecordGenesisRepository(database)
    key = f"native-world-copy:{operation_id}"
    allocation = genesis_repo.get_space_provisioning_receipt(key)
    if allocation is not None:
        target = allocation.space_id
        if target == source_space_id:
            raise PersistenceIntegrityError("copy destination equals source")
        with database._revision_snapshot() as conn:
            complete = _read_copy_completion(conn, target, binding=binding)
        if complete is not None:
            return NativeWorldCopyResult(
                target, complete, source_space_id, source_revision_id, binding,
            )

    source, graph, groups = _source_material(
        source_repo, source_space_id, source_revision_id, domain_contract, audience_labels,
        check_source=check_source if allocation is None else None,
        group_source_reads=True,
    )
    _check_profile(source, semantic_profile)
    allocation = create_empty_space(
        repository=genesis_repo,
        allocation_id=key,
        created_at=created_at,
        domain_contract=domain_contract,
        semantic_profile=semantic_profile,
        graph_schema=source.revision.graph_schema,
    )
    target = allocation.space_id
    if target == source_space_id:
        raise PersistenceIntegrityError("copy destination equals source")

    def check_access(conn: Connection[Any]) -> None:
        if _read_space_provisioning_receipt(conn, key) != allocation:
            raise PersistenceIntegrityError("copy allocation drift")

    initial = genesis_repo.get_revision(
        target, allocation.publication_receipt.published_revision_id,
    )
    if initial is None:
        raise PersistenceIntegrityError("copy genesis unavailable")
    parent_id = _publish_copy_stage(
        database,
        parent=initial.revision,
        publication_id=_BINDING,
        operation=f"{_BINDING}:{binding}",
        created_at=created_at,
        rows=(),
        check_access=check_access,
    )
    with database._revision_snapshot() as conn:
        complete = _read_copy_completion(conn, target, binding=binding)
    if complete is not None:
        return NativeWorldCopyResult(
            target, complete, source_space_id, source_revision_id, binding,
        )

    def authorize(conn: Connection[Any], request: NativeTextSourceAdmissionV1) -> bool:
        check_access(conn)
        return request.space_id == target

    evidence_map: dict[str, str] = {}
    for source_key in sorted(groups):
        command = RecordSourceCommand(
            request=_copied_admission(
                target, parent_id, created_at, binding, source_key, groups[source_key],
            ),
            domain_contract=domain_contract,
            semantic_profile=semantic_profile,
            authorize=authorize,
        )
        intent = command.prepare(database)
        command.dispatch(database, intent)
        evidence = command.read(database, intent)
        if evidence is None:
            raise PersistenceIntegrityError("copy source admission is unavailable")
        for item in evidence.bindings:
            if item.client_ref in evidence_map:
                raise PersistenceIntegrityError("duplicate copied evidence binding")
            evidence_map[item.client_ref] = item.evidence_ref_id
        parent_id = evidence.publication_receipt.published_revision_id
    _rebind_copy_evidence(graph, evidence_map)

    rows = tuple(
        (kind, row[identity], canonical_json(row))
        for kind, identity in _KEYS.items()
        if kind != "evidence"
        for row in graph[kind]
    )
    with database._revision_snapshot() as conn:
        parent, _ = _header(conn, target, parent_id)
    published = _publish_copy_stage(
        database,
        parent=parent,
        publication_id=_COMPLETE,
        operation=f"native-copy-graph:{binding}",
        created_at=created_at,
        rows=rows,
        check_access=check_access,
    )
    # The write audited all opened rows. Confirm the committed receipt and binding independently.
    with database._revision_snapshot() as conn:
        complete = _read_copy_completion(
            conn, target, expected_revision_id=published,
            binding=binding, previously_verified=True,
        )
    if complete is None:
        raise PersistenceIntegrityError("copy completion readback is unavailable")
    return NativeWorldCopyResult(target, complete, source_space_id, source_revision_id, binding)
