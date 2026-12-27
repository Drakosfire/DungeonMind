"""Record-backed UTF-8 admissions for isolated databases with record publication enabled."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.native_source_admission import (
    NativeSourceWriteParts,
    build_native_source_write_parts,
    plan_source_record_revision,
    source_record_command_sha256,
)
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.application.vnext.record_source import source_companion, verify_record_source
from dungeonmind.contracts.vnext.domain import (
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
    SemanticProfileDescriptorV3,
)
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV2,
    NativeTextSourceAdmissionV1,
    NativeTextSourceOriginV1,
    NativeUtf8SpanProofV1,
)
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceiptV2
from dungeonmind.contracts.vnext.source import SourceArtifactV3, SourceRevisionV2
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, jsonb
from .record_append import (
    RecordAppend,
    RecordTransition,
    _header,
    commit_record_append,
    read_record_append,
)
from .vnext_sources import (
    _record_fingerprint,
    _reject_cross_format_admission,
    _store_admission_spans,
    _withdrawn_sources,
)


def _store_source(
    conn: Connection[Any],
    request: NativeTextSourceAdmissionV1,
    receipt: KnowledgePublicationReceiptV2,
) -> None:
    row = conn.execute("""
        UPDATE dungeonmind.knowledge_native_source_authority
        SET epoch=epoch+1 WHERE singleton_id=1 RETURNING epoch
    """).fetchone()
    if row is None:
        raise PersistenceIntegrityError("native source epoch missing")
    companion, parts = source_companion(request=request, publication=receipt, epoch=row["epoch"])
    fingerprint = _record_fingerprint(
        artifact=parts.artifact,
        revision=parts.revision,
        body_sha256=parts.revision.content_sha256,
        proofs=parts.span_proofs,
        origin=request.origin,
        receipt=companion,
    )
    conn.execute(
        """
        INSERT INTO dungeonmind.knowledge_native_source_admissions
            (space_id,admission_id,schema_version,command_sha256,source_authority_epoch,
             source_artifact_id,source_revision_id,published_revision_id,source_artifact,
             source_revision,origin,body_bytes,span_proofs,receipt_payload,record_fingerprint,
             publication_schema)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (
            receipt.space_id,
            receipt.publication_id,
            companion.schema_version,
            receipt.command_sha256,
            companion.source_authority_epoch,
            companion.source_artifact_id,
            companion.source_revision_id,
            receipt.published_revision_id,
            jsonb(parts.artifact.model_dump(mode="json")),
            jsonb(parts.revision.model_dump(mode="json")),
            None if request.origin is None else jsonb(request.origin.model_dump(mode="json")),
            parts.body_bytes,
            jsonb([p.model_dump(mode="json") for p in parts.span_proofs]),
            jsonb(companion.model_dump(mode="json")),
            fingerprint,
            receipt.schema_version,
        ),
    )
    _store_admission_spans(conn, request, parts)


def _read_source(
    conn: Connection[Any],
    intent: RecordPublicationIntent,
    request: NativeTextSourceAdmissionV1,
    transition: RecordTransition,
    *,
    expected_receipt: NativeSourceAdmissionReceiptV2 | None = None,
) -> NativeSourceAdmissionReceiptV2 | None:
    row = conn.execute(
        """
        SELECT a.schema_version,a.command_sha256,a.source_authority_epoch,a.source_artifact_id,
               a.source_revision_id,a.published_revision_id,a.source_artifact,a.source_revision,
               a.origin,a.body_bytes,a.span_proofs,a.receipt_payload,a.record_fingerprint,s.epoch
        FROM dungeonmind.knowledge_native_source_admissions a
        CROSS JOIN dungeonmind.knowledge_native_source_authority s
        WHERE a.space_id=%s AND a.admission_id=%s AND s.singleton_id=1
        """,
        (intent.space_id, intent.publication_id),
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError("missing native source companion")
    fingerprint = canonical_sha256(
        {
            "artifact": row["source_artifact"],
            "revision": row["source_revision"],
            "body_sha256": hashlib.sha256(row["body_bytes"]).hexdigest(),
            "proofs": row["span_proofs"],
            "origin": row["origin"],
            "receipt": row["receipt_payload"],
        }
    )
    if fingerprint != row["record_fingerprint"]:
        raise PersistenceIntegrityError("record admission fingerprint drift")
    try:
        companion = NativeSourceAdmissionReceiptV2.model_validate(row["receipt_payload"])
        artifact = SourceArtifactV3.model_validate(row["source_artifact"])
        revision = SourceRevisionV2.model_validate(row["source_revision"])
        origin = (
            None
            if row["origin"] is None
            else NativeTextSourceOriginV1.model_validate(row["origin"])
        )
        proofs = tuple(NativeUtf8SpanProofV1.model_validate(item) for item in row["span_proofs"])
    except (ValueError, TypeError) as exc:
        raise PersistenceIntegrityError("invalid record admission") from exc
    if (
        row["schema_version"] != companion.schema_version
        or row["command_sha256"] != intent.command_sha256
        or row["source_artifact_id"] != artifact.source_artifact_id
        or row["source_revision_id"] != revision.source_revision_id
        or row["published_revision_id"] != transition.receipt.published_revision_id
        or len(proofs) != len(request.spans)
        or fingerprint
        != _record_fingerprint(
            artifact=artifact,
            revision=revision,
            body_sha256=revision.content_sha256,
            proofs=proofs,
            origin=origin,
            receipt=companion,
        )
    ):
        raise PersistenceIntegrityError("record admission identity drift")
    spans = conn.execute(
        """
        SELECT span_id,evidence_ref_id,proof FROM dungeonmind.knowledge_native_source_spans
        WHERE space_id=%s AND admission_id=%s LIMIT %s
        """,
        (intent.space_id, intent.publication_id, len(proofs) + 1),
    ).fetchall()
    expected = {
        (p.span_id, p.evidence_ref_id): canonical_json(p.model_dump(mode="json")) for p in proofs
    }
    if len(spans) != len(proofs) or any(
        expected.get((s["span_id"], s["evidence_ref_id"])) != canonical_json(s["proof"])
        for s in spans
    ):
        raise PersistenceIntegrityError("record admission span index drift")
    if expected_receipt is not None and canonical_json(
        expected_receipt.model_dump(mode="json")
    ) != canonical_json(companion.model_dump(mode="json")):
        raise PersistenceIntegrityError("source receipt differs from journal")
    withdrawn = _withdrawn_sources(
        conn, intent.space_id, [artifact.source_artifact_id], row["epoch"]
    )
    return verify_record_source(
        intent=intent,
        request=request,
        publication=transition.receipt,
        revision=transition.revision,
        read_change=lambda *_: (transition.opened, transition.closed),
        companion=companion,
        artifact=artifact,
        source_revision=revision,
        origin=origin,
        body=row["body_bytes"],
        proofs=proofs,
        admission_epoch=row["source_authority_epoch"],
        current_epoch=row["epoch"],
        withdrawn=withdrawn,
    )


@dataclass(frozen=True)
class RecordSourceCommand:
    """An internal authorized source operation. Only readback may return usable bindings."""

    request: NativeTextSourceAdmissionV1
    domain_contract: DomainContractDescriptor
    semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3
    authorize: Callable[[Connection[Any], NativeTextSourceAdmissionV1], bool]

    def _check(self, conn: Connection[Any], request: NativeTextSourceAdmissionV1) -> None:
        if self.authorize(conn, request.model_copy(deep=True)) is not True:
            raise PermissionError("native source admission denied")
        _reject_cross_format_admission(
            conn, request.space_id, request.admission_id, other_table="knowledge_native_pdf_sources"
        )

    def _pinned_request(self, intent: RecordPublicationIntent) -> NativeTextSourceAdmissionV1:
        request, _ = self._pinned_source(intent)
        return request

    def _pinned_source(
        self, intent: RecordPublicationIntent
    ) -> tuple[NativeTextSourceAdmissionV1, NativeSourceWriteParts]:
        request = self.request.model_copy(deep=True)
        if (request.space_id, request.admission_id) != (intent.space_id, intent.publication_id):
            raise PersistenceIntegrityError("source intent identity mismatch")
        parts = build_native_source_write_parts(request=request)
        if source_record_command_sha256(request, parts) != intent.command_sha256:
            raise PersistenceIntegrityError("source intent command mismatch")
        return request, parts

    def _plan(
        self, request: NativeTextSourceAdmissionV1, parent: KnowledgeRevision | RecordRevision
    ) -> RecordAppend:
        append, child = plan_source_record_revision(
            parent=parent,
            request=request,
            domain_contract=self.domain_contract,
            semantic_profile=self.semantic_profile,
        )
        rows = tuple(
            ("evidence", e.evidence_ref_id, canonical_json(e.model_dump(mode="json")))
            for e in append.parts.evidence
        )
        return RecordAppend(child, rows, lambda c, r: _store_source(c, append.request, r))

    def prepare(self, database: PostgresDatabase) -> RecordPublicationIntent:
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            request = self.request.model_copy(deep=True)
            self._check(conn, request)
            parent, _ = _header(conn, request.space_id, request.expected_parent_revision_id)
            plan = self._plan(request, parent)
            return RecordPublicationIntent.from_plan(request.admission_id, plan.revision)

    def dispatch(self, database: PostgresDatabase, intent: RecordPublicationIntent) -> None:
        request = self._pinned_request(intent)
        commit_record_append(
            database,
            intent=intent,
            check_access=lambda conn: self._check(conn, request),
            expected_parent_revision_id=request.expected_parent_revision_id,
            plan_locked=lambda conn, parent: self._plan(request, parent),
        )

    def read(
        self, database: PostgresDatabase, intent: RecordPublicationIntent
    ) -> NativeSourceAdmissionReceiptV2 | None:
        request = self._pinned_request(intent)
        return read_record_append(
            database,
            intent=intent,
            check_access=lambda conn: self._check(conn, request),
            verify_companion=lambda conn, transition: _read_source(
                conn, intent, request, transition
            ),
        )
