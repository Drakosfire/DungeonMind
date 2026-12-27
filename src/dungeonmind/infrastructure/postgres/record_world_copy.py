"""Copy a caller-authorized Graph pin into independently owned record storage."""

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from psycopg import Connection

from ...application.vnext.publication import _command_from_stored
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision, change_digest
from ...application.vnext.space_provisioning import create_empty_space
from ...application.vnext.world_copy import (
    NativeWorldCopyResult,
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
from ...domain.canonical import canonical_json, canonical_sha256, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import RecordAppend, _header, _verify_transition, commit_record_append
from .record_initialization import PostgresRecordGenesisRepository
from .record_source import RecordSourceCommand
from .relational_history import _KEYS
from .vnext_knowledge import _read_receipt, _read_revision, _read_space_provisioning_receipt
from .vnext_sources import PostgresNativeSourceEvidenceRepository

_BINDING = "native-copy-binding"
_COMPLETE = "native-copy-complete"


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
        command_sha256=canonical_sha256([operation, parent.revision_id, created_at.isoformat()]),
        change_sha256=change_digest(opened=opened, closed={}),
        opened=len(rows),
        closed=0,
    )
    intent = RecordPublicationIntent.from_plan(publication_id, revision)
    commit_record_append(
        database,
        intent=intent,
        check_access=check_access,
        expected_parent_revision_id=parent.revision_id,
        plan_locked=lambda conn, locked: RecordAppend(revision, rows, lambda *_: None),
        allow_empty=True,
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
) -> str | None:
    row = conn.execute(
        """SELECT schema_version,published_revision_id
           FROM dungeonmind.knowledge_publication_receipts
           WHERE space_id=%s AND publication_id=%s""",
        (space_id, _COMPLETE),
    ).fetchone()
    if row is None:
        return None
    revision_id = row["published_revision_id"]
    if expected_revision_id is not None and expected_revision_id != revision_id:
        return None
    if row["schema_version"] == "dm_knowledge_publication_receipt_v1":
        receipt = _read_receipt(conn, space_id, _COMPLETE)
        if receipt is None:
            raise PersistenceIntegrityError("copy completion proof is missing")
        if binding is not None:
            _verify_legacy_completion(conn, receipt, binding)
        return revision_id
    revision, _ = _header(conn, space_id, revision_id)
    if not isinstance(revision, RecordRevision) or len(revision.operation_ids) != 1:
        raise PersistenceIntegrityError("copy completion requires a record publication")
    operation = revision.operation_ids[0]
    if not operation.startswith("native-copy-graph:") or (
        binding is not None and operation != f"native-copy-graph:{binding}"
    ):
        raise PersistenceIntegrityError("copy completion binding differs")
    transition = _verify_transition(conn, RecordPublicationIntent.from_plan(_COMPLETE, revision))
    if transition is None or transition.revision != revision:
        raise PersistenceIntegrityError("copy completion proof is missing")
    return revision_id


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
) -> NativeWorldCopyResult:
    """Copy a pinned World. The caller authorizes the source and keeps incomplete copies private."""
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
    complete = _publish_copy_stage(
        database,
        parent=parent,
        publication_id=_COMPLETE,
        operation=f"native-copy-graph:{binding}",
        created_at=created_at,
        rows=rows,
        check_access=check_access,
    )
    if not read_native_copy_completion(database, space_id=target, expected_revision_id=complete):
        raise PersistenceIntegrityError("copy completion readback is unavailable")
    return NativeWorldCopyResult(target, complete, source_space_id, source_revision_id, binding)
