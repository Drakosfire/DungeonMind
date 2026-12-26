"""Register a reviewed public PDF region without rewriting the graph."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.native_pdf_access import bind_native_pdf_evidence
from dungeonmind.application.vnext.native_source_admission import allocate_native_source_id
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_revision import RecordRevision, change_digest
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.pdf_region import NativePdfRegionV1
from dungeonmind.contracts.vnext.source import EvidenceRefV3, SourceArtifactV3, SourceRevisionV2
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_append import (
    RecordAppend,
    _publication_header,
    _verify_transition,
    commit_record_append,
    read_record_append,
)
from .record_head import RecordHead, _read_record_head, _retained_metadata


@dataclass(frozen=True, slots=True)
class RegisteredRegion:
    evidence: EvidenceRefV3
    revision_id: str


def _bind(
    conn: Connection[Any], space: str, region: NativePdfRegionV1, *, audit: bool = False
) -> EvidenceRefV3:
    """Only the internal history audit can check a withdrawn source."""
    row = conn.execute(
        """SELECT p.admission_id,p.source_artifact,p.source_revision,p.page_count,p.body_bytes,
                  w.source_revision_id IS NOT NULL AS withdrawn
           FROM dungeonmind.knowledge_native_pdf_sources p
           LEFT JOIN dungeonmind.knowledge_native_source_withdrawals w
             ON w.space_id=p.space_id AND w.source_revision_id=p.source_revision_id
           WHERE p.space_id=%s AND p.source_revision_id=%s""",
        (space, region.source_revision_id),
    ).fetchone()
    if row is None or (row["withdrawn"] and not audit):
        raise PermissionError("PDF source unavailable")
    artifact = SourceArtifactV3.model_validate(row["source_artifact"])
    revision = SourceRevisionV2.model_validate(row["source_revision"])
    for kind, key in (
        ("revision", revision.source_revision_id),
        ("artifact", artifact.source_artifact_id),
    ):
        if key != allocate_native_source_id(
            space_id=space,
            admission_id=row["admission_id"],
            identity_kind=kind,
            client_ref="source",
        ):
            raise PersistenceIntegrityError("PDF identity drift")
    if (
        artifact.current_revision_id != revision.source_revision_id
        or revision.body_storage != "dungeonmind:native-pdf"
    ):
        raise PersistenceIntegrityError("invalid PDF admission")
    evidence = bind_native_pdf_evidence(
        region,
        authorized_space_id=space,
        audience=frozenset(),
        declared_labels=frozenset(),
        load=lambda *_: (artifact, revision, row["page_count"], bytes(row["body_bytes"])),
    )
    if evidence is None:
        raise PermissionError("PDF source unavailable")
    return evidence


def _plan(
    parent: KnowledgeRevision | RecordRevision,
    evidence: EvidenceRefV3,
    created_at: datetime,
) -> RecordRevision:
    key = evidence.evidence_ref_id
    data = evidence.model_dump(mode="json")
    return RecordRevision(
        space_id=parent.space_id,
        parent_revision_id=parent.revision_id,
        operation_ids=(f"{key}:{parent.revision_id}",),
        created_at=created_at,
        graph_schema=parent.graph_schema,
        domain_contract_ref=parent.domain_contract_ref,
        semantic_profile_ref=parent.semantic_profile_ref,
        migration_origin_ref=parent.migration_origin_ref,
        command_sha256=canonical_sha256({"schema": "dm_record_pdf_region_v1", "evidence": data}),
        change_sha256=change_digest(
            opened={("evidence", key): (None, canonical_sha256(data))}, closed={}
        ),
        opened=1,
        closed=0,
    )


def _registered(
    conn: Connection[Any],
    space: str,
    evidence: EvidenceRefV3,
) -> bool:
    row = conn.execute(
        """SELECT body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='evidence' AND record_id=%s AND end_at IS NULL""",
        (space, evidence.evidence_ref_id),
    ).fetchone()
    if row is None:
        return False
    if row["body"] != evidence.model_dump(mode="json"):
        raise PersistenceIntegrityError("registered PDF evidence differs from source")
    return True


def register_record_pdf_region(
    database: PostgresDatabase,
    *,
    head: RecordHead,
    region: NativePdfRegionV1,
    created_at: datetime,
    authorize: Callable[[Connection[Any], RecordHead, NativePdfRegionV1], bool],
) -> RegisteredRegion:
    """Reuse matching evidence or publish one verified row at the reviewed head."""
    selected = NativePdfRegionV1.model_validate(region.model_dump(mode="json"))
    space = head.space_id

    def authorized(conn: Connection[Any]) -> EvidenceRefV3:
        if authorize(conn, head, selected.model_copy(deep=True)) is not True:
            raise PermissionError("PDF registration denied")
        return _bind(conn, space, selected)

    from .record_neighborhood import _read_snapshot

    with _read_snapshot(database) as conn:
        evidence = authorized(conn)
        retained = _retained_metadata(conn, space, head.revision_id)
        if retained is None:
            raise PersistenceIntegrityError("PDF registration requires record storage")
        revision = _plan(retained[0], evidence, created_at)
        intent = RecordPublicationIntent.from_plan(revision.operation_ids[0], revision)
        stored = _verify_transition(conn, intent)
        if stored is not None:
            return RegisteredRegion(evidence, stored.revision.revision_id)
        if _read_record_head(conn, space, head.revision_id) != head:
            raise PersistenceIntegrityError("PDF source authority changed")
        if _registered(conn, space, evidence):
            return RegisteredRegion(evidence, head.revision_id)

    def check(conn: Connection[Any]) -> None:
        if authorized(conn) != evidence:
            raise PersistenceIntegrityError("PDF evidence changed")

    def append(conn: Connection[Any], parent: KnowledgeRevision | RecordRevision) -> RecordAppend:
        if _read_record_head(conn, space, head.revision_id) != head or _registered(
            conn, space, evidence
        ):
            raise PersistenceIntegrityError("PDF registration changed")
        row = (
            "evidence",
            evidence.evidence_ref_id,
            canonical_json(evidence.model_dump(mode="json")),
        )
        return RecordAppend(_plan(parent, evidence, created_at), (row,), lambda *_: None)

    commit_record_append(
        database,
        intent=intent,
        check_access=check,
        expected_parent_revision_id=head.revision_id,
        plan_locked=append,
    )
    stored = read_record_append(
        database,
        intent=intent,
        check_access=check,
        verify_companion=lambda _, result: result,
    )
    if stored is None or stored.revision != revision:
        raise PersistenceIntegrityError("PDF registration not verified")
    return RegisteredRegion(evidence, revision.revision_id)


def _audit_pdf_region(
    conn: Connection[Any],
    child: RecordRevision,
    publication_id: str,
    step: int,
    *,
    retired: bool = False,
) -> None:
    """Authenticate a registration from the retained upload even after withdrawal."""
    space = child.space_id
    parent, _ = _publication_header(conn, space, child.parent_revision_id, retired=retired)
    row = conn.execute(
        """SELECT body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='evidence' AND start_at=%s""",
        (space, step),
    ).fetchone()
    try:
        locator = row["body"].get("source_locator") if row else None
        evidence = _bind(conn, space, NativePdfRegionV1.model_validate_json(locator), audit=True)
    except (PermissionError, TypeError, ValueError) as exc:
        raise PersistenceIntegrityError("invalid PDF region history") from exc
    expected = _plan(parent, evidence, child.created_at)
    if expected != child or expected.operation_ids != (publication_id,):
        raise PersistenceIntegrityError("PDF region publication drift")
