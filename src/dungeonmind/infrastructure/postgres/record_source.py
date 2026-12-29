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
    NativeTextEvidenceSpanRequestV1,
    NativeTextSourceAdmissionV1,
    NativeTextSourceOriginV1,
    NativeUtf8SpanProofV1,
)
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceiptV2
from dungeonmind.contracts.vnext.source import EvidenceRefV3, SourceArtifactV3, SourceRevisionV2
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, jsonb
from .record_append import (
    RecordAppend,
    RecordTransition,
    _header,
    _verify_transition,
    commit_record_append,
    read_record_append,
)
from .vnext_sources import (
    _record_fingerprint,
    _reject_cross_format_admission,
    _store_admission_spans,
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


@dataclass(frozen=True, slots=True)
class _VerifiedSourceCompanion:
    """A source companion authenticated in the caller's transaction."""

    receipt: NativeSourceAdmissionReceiptV2 | None
    revision: SourceRevisionV2
    body: bytes
    epoch: int
    withdrawn_at: int | None


def _load_source_companion(
    conn: Connection[Any], space_id: str, publication_id: str
) -> dict[str, Any] | None:
    return conn.execute(
        """
        SELECT a.schema_version,a.command_sha256,a.source_authority_epoch,a.source_artifact_id,
               a.source_revision_id,a.published_revision_id,a.source_artifact,a.source_revision,
               a.origin,
               CASE WHEN a.schema_version='dm_native_source_admission_receipt_v2'
                    THEN a.body_bytes END AS body_bytes,
               a.span_proofs,a.receipt_payload,a.record_fingerprint,s.epoch,
               w.source_authority_epoch AS withdrawn_at
        FROM dungeonmind.knowledge_native_source_admissions a
        CROSS JOIN dungeonmind.knowledge_native_source_authority s
        LEFT JOIN dungeonmind.knowledge_native_source_withdrawals w
          ON w.space_id=a.space_id AND w.source_artifact_id=a.source_artifact_id
          AND w.source_revision_id=a.source_revision_id
        WHERE a.space_id=%s AND a.admission_id=%s AND s.singleton_id=1
        """,
        (space_id, publication_id),
    ).fetchone()


def _reconstruct_source_request(
    conn: Connection[Any],
    transition: RecordTransition,
    publication_id: str,
    *,
    artifact: SourceArtifactV3,
    companion: NativeSourceAdmissionReceiptV2,
    proofs: tuple[NativeUtf8SpanProofV1, ...],
    body: bytes,
    body_sha256: str,
) -> NativeTextSourceAdmissionV1:
    revision, step = transition.revision, transition.event_id
    if revision.operation_ids != (publication_id,):
        raise PersistenceIntegrityError("missing or inconsistent record source introduction")
    try:
        evidence = {
            item["record_id"]: EvidenceRefV3.model_validate(item["body"])
            for item in conn.execute(
                """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND start_at=%s AND kind='evidence'""",
                (revision.space_id, step),
            )
        }
        spans = []
        for binding, proof in zip(companion.bindings, proofs, strict=True):
            ref = evidence[binding.evidence_ref_id]
            spans.append(
                NativeTextEvidenceSpanRequestV1(
                    client_ref=binding.client_ref,
                    evidence_role=ref.evidence_role,
                    start_byte=proof.start_byte,
                    end_byte=proof.end_byte,
                    expected_slice_sha256=proof.slice_sha256,
                    domain_metadata=ref.domain_metadata,
                )
            )
        return NativeTextSourceAdmissionV1(
            space_id=revision.space_id,
            admission_id=publication_id,
            expected_parent_revision_id=revision.parent_revision_id,
            created_at=revision.created_at,
            body_text=body.decode("utf-8"),
            expected_body_sha256=body_sha256,
            source_classification=artifact.source_classification,
            authority=artifact.authority,
            visibility=artifact.visibility,
            foreign_refs=artifact.foreign_refs,
            domain_metadata=artifact.domain_metadata,
            origin=companion.origin,
            spans=spans,
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise PersistenceIntegrityError("invalid stored record source request") from exc


def _read_source(
    conn: Connection[Any],
    intent: RecordPublicationIntent,
    request: NativeTextSourceAdmissionV1,
    transition: RecordTransition,
    *,
    expected_receipt: NativeSourceAdmissionReceiptV2 | None = None,
) -> NativeSourceAdmissionReceiptV2 | None:
    row = _load_source_companion(conn, intent.space_id, intent.publication_id)
    verified = _verify_source_companion(
        conn, intent, transition, row, request=request, expected_receipt=expected_receipt
    )
    return verified.receipt


def _verify_source_companion(
    conn: Connection[Any],
    intent: RecordPublicationIntent,
    transition: RecordTransition,
    row: dict[str, Any] | None,
    *,
    request: NativeTextSourceAdmissionV1 | None = None,
    expected_receipt: NativeSourceAdmissionReceiptV2 | None = None,
) -> _VerifiedSourceCompanion:
    if row is None:
        raise PersistenceIntegrityError("missing native source companion")
    if row["schema_version"] != "dm_native_source_admission_receipt_v2":
        raise PersistenceIntegrityError("invalid record admission")
    body = bytes(row["body_bytes"])
    body_sha256 = hashlib.sha256(body).hexdigest()
    fingerprint = canonical_sha256(
        {
            "artifact": row["source_artifact"],
            "revision": row["source_revision"],
            "body_sha256": body_sha256,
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
    if request is None:
        request = _reconstruct_source_request(
            conn, transition, intent.publication_id, artifact=artifact, companion=companion,
            proofs=proofs, body=body, body_sha256=body_sha256,
        )
    if len(proofs) != len(request.spans):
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
    epoch, withdrawn_at = row["epoch"], row["withdrawn_at"]
    withdrawn = (
        {(artifact.source_artifact_id, revision.source_revision_id)}
        if withdrawn_at is not None and withdrawn_at <= epoch
        else set()
    )
    verified = verify_record_source(
        intent=intent,
        request=request,
        publication=transition.receipt,
        revision=transition.revision,
        read_change=lambda *_: (transition.opened, transition.closed),
        companion=companion,
        artifact=artifact,
        source_revision=revision,
        origin=origin,
        body=body,
        proofs=proofs,
        admission_epoch=row["source_authority_epoch"],
        current_epoch=epoch,
        withdrawn=withdrawn,
    )
    return _VerifiedSourceCompanion(verified, revision, body, epoch, withdrawn_at)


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

    def _prepare(
        self, conn: Connection[Any], request: NativeTextSourceAdmissionV1,
    ) -> RecordPublicationIntent:
        self._check(conn, request)
        parent, _ = _header(conn, request.space_id, request.expected_parent_revision_id)
        plan = self._plan(request, parent)
        return RecordPublicationIntent.from_plan(request.admission_id, plan.revision)

    def prepare(self, database: PostgresDatabase) -> RecordPublicationIntent:
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return self._prepare(conn, self.request.model_copy(deep=True))

    def read_from_request(
        self, database: PostgresDatabase,
    ) -> NativeSourceAdmissionReceiptV2 | None:
        """Rebuild the original source pin and verify its receipt in one read snapshot."""
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            request = self.request.model_copy(deep=True)
            intent = self._prepare(conn, request)
            transition = _verify_transition(conn, intent)
            return None if transition is None else _read_source(conn, intent, request, transition)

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
