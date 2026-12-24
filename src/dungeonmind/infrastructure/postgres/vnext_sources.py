"""PostgreSQL atomic native text-source/evidence authority."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any

from psycopg import Connection, sql
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.materialization import decode_native_graph_payload
from dungeonmind.application.vnext.native_source_admission import (
    build_native_pdf_source_records,
    native_source_command_sha256,
    validate_native_pdf_body,
    validate_native_source_write,
)
from dungeonmind.application.vnext.native_source_purge import (
    NativePdfSourcePurgeBlockedError,
    NativePdfSourcePurgeIdempotencyConflictError,
    NativePdfSourcePurgeNotFoundError,
    NativePdfSourcePurgeVersionConflictError,
)
from dungeonmind.application.vnext.ports import (
    NativeSpanTransferReservation,
    NativeSpanTransferReuse,
    NativeTextSourceSnapshot,
    NativeTextSourceView,
    StoredNativeSpanTerms,
    StoredNativeTextSource,
    StoredNativeTextSpan,
)
from dungeonmind.application.vnext.provenance import (
    KnowledgeProvenanceSnapshot,
    _build_snapshot_from_loaded,
)
from dungeonmind.contracts.vnext.domain import (
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
    SemanticProfileDescriptorV3,
)
from dungeonmind.contracts.vnext.knowledge import (
    KnowledgeHead,
    KnowledgeRevision,
    PublishKnowledgeRevisionCommand,
)
from dungeonmind.contracts.vnext.native_source import (
    MAX_NATIVE_TEXT_PASSAGE_BATCH_BYTES,
    MAX_NATIVE_TEXT_PASSAGE_BATCH_SPANS,
    MAX_NATIVE_TEXT_PASSAGE_BYTES,
    MAX_NATIVE_TEXT_PASSAGE_WAVES,
    GovernedNativeSourceEvidenceExtensionReceiptV1,
    NativeSourceAdmissionReceiptV1,
    NativeSourceEvidenceExtensionReceiptV1,
    NativeSourceEvidenceExtensionV1,
    NativeTextSourceAdmissionBindingV1,
    NativeTextSourceAdmissionV1,
    NativeTextSourceOriginV1,
    NativeTextSpanPin,
    NativeUtf8SpanProofV1,
)
from dungeonmind.contracts.vnext.native_source_purge import (
    NativePdfSourcePurgeCommandV1,
    NativePdfSourcePurgePreviewV1,
    NativePdfSourcePurgeReceiptV1,
)
from dungeonmind.contracts.vnext.native_source_publication import (
    GovernedNativeSourcePublicationReceiptV1,
    GovernedNativeSourcePublicationV1,
    GovernedNativeSourcePublicationV2,
    NativeSourcePublicationSupportRefV1,
)
from dungeonmind.contracts.vnext.pdf_region import NativePdfSourceAdmissionV1
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceipt
from dungeonmind.contracts.vnext.source import SourceArtifactV3, SourceRevisionV2
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from ...application.vnext.authority import commit_expected_parent
from ...application.vnext.errors import (
    KnowledgePublicationIdempotencyConflictError,
    NativeTextSourceAdmissionIntegrityError,
)
from ...application.vnext.records import StoredKnowledgeRevision
from .database import SCHEMA, PostgresDatabase, ReadTransactions, jsonb
from .vnext_knowledge import (
    PostgresKnowledgeRevisionRepository,
    VerifiedKnowledgeRevisionCache,
    _advance_head,
    _insert_receipt,
    _insert_revision,
    _lock_space,
    _read_head,
    _read_parent_graph_schema,
    _read_publication_receipts,
    _read_receipt,
    _read_revision,
    _read_revision_header,
)
from .vnext_span_terms import (
    match_native_span_terms,
    span_term_binding,
    store_native_span_terms,
)


def _record_fingerprint(
    *,
    artifact: SourceArtifactV3,
    revision: SourceRevisionV2,
    body_sha256: str,
    proofs: Sequence[NativeUtf8SpanProofV1],
    origin: NativeTextSourceOriginV1 | None,
    receipt: NativeSourceAdmissionReceiptV1,
) -> str:
    return canonical_sha256(
        {
            "artifact": artifact.model_dump(mode="json"),
            "revision": revision.model_dump(mode="json"),
            "body_sha256": body_sha256,
            "proofs": [item.model_dump(mode="json") for item in proofs],
            "origin": None if origin is None else origin.model_dump(mode="json"),
            "receipt": receipt.model_dump(mode="json"),
        }
    )


def _read_extension(
    conn: Connection[Any], space_id: str, extension_id: str, *, metadata_only: bool = False
) -> NativeSourceEvidenceExtensionReceiptV1 | None:
    row = conn.execute(
        sql.SQL(
            "SELECT * FROM {}.knowledge_native_source_extensions "
            "WHERE space_id=%s AND extension_id=%s"
        ).format(sql.Identifier(SCHEMA)),
        (space_id, extension_id),
    ).fetchone()
    if row is None:
        return None
    if row["extension_id"] != extension_id:
        raise PersistenceIntegrityError("extension receipt identity drift")
    return _verify_extension_row(conn, space_id, row, metadata_only=metadata_only)


def _verify_extension_row(
    conn: Connection[Any],
    space_id: str,
    row: dict[str, Any],
    *,
    metadata_only: bool = False,
    verified_root: NativeSourceAdmissionReceiptV1 | None = None,
    verified_publications: Mapping[str, KnowledgePublicationReceipt] | None = None,
) -> NativeSourceEvidenceExtensionReceiptV1:
    extension_id = row["extension_id"]
    try:
        payload = row["receipt_payload"]
        receipt_type = (
            GovernedNativeSourceEvidenceExtensionReceiptV1
            if "result_bindings" in payload
            else NativeSourceEvidenceExtensionReceiptV1
        )
        receipt = receipt_type.model_validate(payload)
    except Exception as exc:
        raise PersistenceIntegrityError("extension receipt reconstruction failed") from exc
    if canonical_sha256(receipt.model_dump(mode="json")) != row["record_fingerprint"]:
        raise PersistenceIntegrityError("extension receipt fingerprint drift")
    if any(
        getattr(receipt, k) != row[k]
        for k in (
            "space_id",
            "extension_id",
            "original_admission_id",
            "source_artifact_id",
            "source_revision_id",
            "source_authority_epoch",
        )
    ):
        raise PersistenceIntegrityError("extension receipt identity drift")
    root = verified_root
    if root is None:
        root_record = _read_native_record(
            conn, space_id, receipt.original_admission_id, include_body=not metadata_only
        )
        root = None if root_record is None else root_record["receipt"]
    if (
        root is None
        or root.admission_id != receipt.original_admission_id
        or canonical_sha256(root.model_dump(mode="json")) != receipt.original_admission_sha256
        or (root.source_artifact_id, root.source_revision_id, root.origin)
        != (receipt.source_artifact_id, receipt.source_revision_id, receipt.origin)
    ):
        raise PersistenceIntegrityError("extension original admission lineage drift")
    publication = (
        _read_receipt(conn, space_id, extension_id)
        if verified_publications is None
        else verified_publications.get(extension_id)
    )
    if publication != receipt.publication_receipt:
        raise PersistenceIntegrityError("extension publication receipt drift")
    return receipt


def _read_source_publication(
    conn: Connection[Any], space_id: str, publication_id: str
) -> GovernedNativeSourcePublicationReceiptV1 | None:
    from ...contracts.vnext.native_source_publication import (
        GovernedNativeSourcePublicationReceiptV1,
    )

    row = conn.execute(
        sql.SQL(
            "SELECT * FROM {}.knowledge_native_source_publications WHERE space_id=%s AND "
            "publication_id=%s"
        ).format(sql.Identifier(SCHEMA)),
        (space_id, publication_id),
    ).fetchone()
    if row is None:
        return None
    try:
        receipt = GovernedNativeSourcePublicationReceiptV1.model_validate(row["receipt_payload"])
    except Exception as exc:
        raise PersistenceIntegrityError("source publication reconstruction failed") from exc
    if (
        canonical_sha256(receipt.model_dump(mode="json")) != row["record_fingerprint"]
        or any(
            getattr(receipt, k) != row[k]
            for k in (
                "space_id",
                "publication_id",
                "original_admission_id",
                "source_artifact_id",
                "source_revision_id",
                "mode",
                "source_authority_epoch_before",
                "source_authority_epoch_after",
            )
        )
        or _read_receipt(conn, space_id, publication_id) != receipt.publication_receipt
    ):
        raise PersistenceIntegrityError("source publication receipt drift")
    return receipt


def _source_publication_metadata(
    conn: Connection[Any], space_id: str, admission_id: str
) -> tuple[SourceRevisionV2, tuple[NativeUtf8SpanProofV1, ...], NativeSourceAdmissionReceiptV1]:
    record = _read_native_record(conn, space_id, admission_id, include_body=False)
    if record is None:
        raise PersistenceIntegrityError("source publication original missing")
    return record["revision"], record["proofs"], record["receipt"]


def _publication_intervals(
    conn: Connection[Any], space_id: str, source_revision_id: str
) -> set[tuple[int, int]]:
    rows = conn.execute(
        sql.SQL(
            "SELECT publication_id FROM {}.knowledge_native_source_publications WHERE "
            "space_id=%s AND source_revision_id=%s"
        ).format(sql.Identifier(SCHEMA)),
        (space_id, source_revision_id),
    ).fetchall()
    return {
        (p.start_byte, p.end_byte)
        for row in rows
        for p in _read_source_publication(conn, space_id, row["publication_id"]).proofs
    }


def _lookup_source_support(
    conn: Connection[Any], view: Any, space_id: str, source_revision_id: str, span_id: str
) -> NativeSourcePublicationSupportRefV1 | None:
    from ...application.vnext.native_source_publication import _support_reference

    origins = []
    row = conn.execute(
        sql.SQL(
            "SELECT admission_id FROM {}.knowledge_native_source_spans WHERE space_id=%s AND "
            "span_id=%s"
        ).format(sql.Identifier(SCHEMA)),
        (space_id, span_id),
    ).fetchone()
    if row is not None:
        _, proofs, receipt = _source_publication_metadata(conn, space_id, row["admission_id"])
        origins.append(("admission", receipt, proofs))
    for table, idcol, kind in (
        ("knowledge_native_source_extensions", "extension_id", "extension"),
        ("knowledge_native_source_publications", "publication_id", "publication"),
    ):
        rows = conn.execute(
            sql.SQL(
                "SELECT {} AS operation FROM {}.{} WHERE space_id=%s AND source_revision_id=%s "
                "AND receipt_payload->'proofs' @> %s"
            ).format(sql.Identifier(idcol), sql.Identifier(SCHEMA), sql.Identifier(table)),
            (space_id, source_revision_id, jsonb([{"span_id": span_id}])),
        ).fetchall()
        for row in rows:
            receipt = (
                _read_extension(conn, space_id, row["operation"], metadata_only=True)
                if kind == "extension"
                else _read_source_publication(conn, space_id, row["operation"])
            )
            if receipt is None:
                raise PersistenceIntegrityError("indexed support receipt missing")
            origins.append((kind, receipt, receipt.proofs))
    if len(origins) > 1:
        raise PersistenceIntegrityError("support origin ambiguous")
    if not origins:
        return None
    kind, receipt, proofs = origins[0]
    return _support_reference(view, source_revision_id, span_id, kind, receipt, proofs)


class _ExtensionLockedView:
    """Transaction-local publication reads; immutable source reads pin its held epoch."""

    def __init__(self, conn: Connection[Any], database: PostgresDatabase) -> None:
        self.conn, self.database = conn, database

    def get_head(self, space: str) -> KnowledgeHead | None:
        return _read_head(self.conn, space)

    def get_revision(self, space: str, revision: str) -> StoredKnowledgeRevision | None:
        return _read_revision(self.conn, space, revision)

    def get_retired_ancestor_header(self, space: str, revision: str) -> KnowledgeRevision | None:
        return _read_revision_header(self.conn, space, revision, retired_only=True)

    def get_publication_receipt(
        self, space: str, operation: str
    ) -> KnowledgePublicationReceipt | None:
        return _read_receipt(self.conn, space, operation)

    def preview_native_pdf_source_purge(
        self,
        space_id: str,
        source_revision_id: str,
    ) -> NativePdfSourcePurgePreviewV1 | None:
        """Preview one exact public retained PDF revision without loading its bytes."""
        with self._database.transaction() as conn:
            return _native_pdf_purge_preview(conn, space_id, source_revision_id)

    def purge_native_pdf_source(
        self,
        command: NativePdfSourcePurgeCommandV1,
    ) -> NativePdfSourcePurgeReceiptV1:
        """Physically remove one reviewed PDF revision when no durable dependency remains."""
        command_sha256 = _native_pdf_purge_command_sha256(command)
        with self._database.transaction() as conn:
            _lock_native_epoch(conn)
            space = conn.execute(
                """
                SELECT space_id FROM dungeonmind.knowledge_spaces
                WHERE space_id = %s FOR UPDATE
                """,
                (command.space_id,),
            ).fetchone()
            if space is None:
                raise NativePdfSourcePurgeNotFoundError("native PDF purge World is missing")

            existing = _read_native_pdf_purge_receipt(
                conn, command.space_id, command.purge_id
            )
            if existing is not None:
                prior_sha, receipt = existing
                if prior_sha != command_sha256:
                    raise NativePdfSourcePurgeIdempotencyConflictError(
                        "purge ID is already bound to different meaning"
                    )
                return receipt

            prior_for_source = conn.execute(
                """
                SELECT purge_id FROM dungeonmind.knowledge_native_pdf_purges
                WHERE space_id = %s AND source_revision_id = %s
                """,
                (command.space_id, command.source_revision_id),
            ).fetchone()
            if prior_for_source is not None:
                raise NativePdfSourcePurgeIdempotencyConflictError(
                    "source revision is already bound to a different purge"
                )

            preview = _native_pdf_purge_preview(
                conn,
                command.space_id,
                command.source_revision_id,
                lock_target=True,
            )
            if preview is None:
                raise NativePdfSourcePurgeNotFoundError(
                    "native PDF source revision is absent or not purge-eligible"
                )
            if (
                preview.authority_version != command.expected_authority_version
                or preview.content_sha256 != command.expected_content_sha256
            ):
                raise NativePdfSourcePurgeVersionConflictError(
                    "native PDF purge preview changed before commit"
                )
            if preview.blocked:
                raise NativePdfSourcePurgeBlockedError(preview)

            epoch = conn.execute(
                """
                UPDATE dungeonmind.knowledge_native_source_authority
                SET epoch = epoch + 1
                WHERE singleton_id = 1
                RETURNING epoch
                """
            ).fetchone()
            if epoch is None:
                raise PersistenceIntegrityError(
                    "native source authority epoch row missing during purge"
                )
            deleted = conn.execute(
                """
                DELETE FROM dungeonmind.knowledge_native_pdf_sources
                WHERE space_id = %s AND source_revision_id = %s
                  AND source_revision ->> 'content_sha256' = %s
                RETURNING admission_id
                """,
                (
                    command.space_id,
                    command.source_revision_id,
                    command.expected_content_sha256,
                ),
            ).fetchone()
            if deleted is None:
                raise PersistenceIntegrityError(
                    "native PDF purge target disappeared while locked"
                )
            receipt = NativePdfSourcePurgeReceiptV1(
                purge_id=command.purge_id,
                space_id=command.space_id,
                source_artifact_id=preview.source_artifact_id,
                source_revision_id=command.source_revision_id,
                content_sha256=preview.content_sha256,
                authority_version_before=preview.authority_version,
                source_authority_epoch_after=epoch["epoch"],
                deleted_source_bytes=preview.source_bytes,
                protected_shared_revision_count=preview.shared_revision_count,
                protected_shared_source_bytes=preview.shared_source_bytes,
                confirmed_by=command.confirmed_by,
            )
            payload = receipt.model_dump(mode="json")
            conn.execute(
                """
                INSERT INTO dungeonmind.knowledge_native_pdf_purges
                    (space_id, purge_id, source_artifact_id, source_revision_id,
                     authority_version_before, command_sha256,
                     source_authority_epoch_after, receipt_payload, record_fingerprint)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    receipt.space_id,
                    receipt.purge_id,
                    receipt.source_artifact_id,
                    receipt.source_revision_id,
                    receipt.authority_version_before,
                    command_sha256,
                    receipt.source_authority_epoch_after,
                    Jsonb(payload),
                    canonical_sha256(payload),
                ),
            )
            return receipt

    def recover_native_pdf_source_purge(
        self,
        space_id: str,
        purge_id: str,
    ) -> NativePdfSourcePurgeReceiptV1 | None:
        """Recover one durable PDF purge receipt without mutating authority."""
        with self._database.transaction() as conn:
            result = _read_native_pdf_purge_receipt(conn, space_id, purge_id)
            return None if result is None else result[1]

    def get_native_source_admission_receipt(
        self, space: str, operation: str
    ) -> NativeSourceAdmissionReceiptV1 | None:
        return _read_native_receipt(self.conn, space, operation)

    def get_native_source_evidence_extension_receipt(
        self, space: str, operation: str
    ) -> NativeSourceEvidenceExtensionReceiptV1 | None:
        return _read_extension(self.conn, space, operation)

    def get_native_source_publication_extension_receipt(
        self, space_id: str, operation_id: str
    ) -> NativeSourceEvidenceExtensionReceiptV1 | None:
        return _read_extension(self.conn, space_id, operation_id, metadata_only=True)

    def get_native_source_publication_support(
        self, space_id: str, source_revision_id: str, span_id: str
    ) -> NativeSourcePublicationSupportRefV1 | None:
        return _lookup_source_support(self.conn, self, space_id, source_revision_id, span_id)

    def get_native_source_publication_source(
        self, space: str, operation: str
    ) -> tuple[SourceRevisionV2, tuple[NativeUtf8SpanProofV1, ...], NativeSourceAdmissionReceiptV1]:
        return _source_publication_metadata(self.conn, space, operation)

    def get_native_source_publication_receipt(
        self, space: str, operation: str
    ) -> GovernedNativeSourcePublicationReceiptV1 | None:
        return _read_source_publication(self.conn, space, operation)

    def open_native_source_view(self, space: str) -> NativeTextSourceView:
        row = self.conn.execute(
            sql.SQL(
                "SELECT epoch FROM {}.knowledge_native_source_authority WHERE singleton_id=1"
            ).format(sql.Identifier(SCHEMA))
        ).fetchone()
        if row is None:
            raise PersistenceIntegrityError("native source epoch missing")
        return _PostgresNativeTextSourceView(self.database, space, row["epoch"])


def _withdrawn_sources(
    conn: Connection[Any], space_id: str, artifact_ids: Sequence[str], epoch: int
) -> set[tuple[str, str]]:
    rows = conn.execute(
        """
        SELECT source_artifact_id, source_revision_id
        FROM dungeonmind.knowledge_native_source_withdrawals
        WHERE space_id = %s AND source_artifact_id = ANY(%s)
          AND source_authority_epoch <= %s
        """,
        (space_id, list(artifact_ids), epoch),
    ).fetchall()
    return {(row["source_artifact_id"], row["source_revision_id"]) for row in rows}


def _lock_native_epoch(conn: Connection[Any]) -> None:
    row = conn.execute(
        sql.SQL(
            "SELECT epoch FROM {}.knowledge_native_source_authority "
            "WHERE singleton_id = 1 FOR UPDATE"
        ).format(sql.Identifier(SCHEMA))
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError("native source authority epoch row missing")


def _native_pdf_purge_command_sha256(command: NativePdfSourcePurgeCommandV1) -> str:
    return canonical_sha256(command.model_dump(mode="json"))


def _read_native_pdf_purge_receipt(
    conn: Connection[Any],
    space_id: str,
    purge_id: str,
) -> tuple[str, NativePdfSourcePurgeReceiptV1] | None:
    row = conn.execute(
        """
        SELECT command_sha256, receipt_payload, record_fingerprint
        FROM dungeonmind.knowledge_native_pdf_purges
        WHERE space_id = %s AND purge_id = %s
        """,
        (space_id, purge_id),
    ).fetchone()
    if row is None:
        return None
    try:
        receipt = NativePdfSourcePurgeReceiptV1.model_validate(row["receipt_payload"])
    except Exception as exc:
        raise PersistenceIntegrityError("native PDF purge receipt reconstruction failed") from exc
    if (
        receipt.space_id != space_id
        or receipt.purge_id != purge_id
        or canonical_sha256(receipt.model_dump(mode="json")) != row["record_fingerprint"]
    ):
        raise PersistenceIntegrityError("native PDF purge receipt identity drift")
    return row["command_sha256"], receipt


def _native_pdf_dependency_counts(
    conn: Connection[Any],
    space_id: str,
    source_revision_id: str,
) -> tuple[int, int, int, tuple[str, ...]]:
    evidence_ids: set[str] = set()
    citation_refs: set[tuple[str, str, str]] = set()
    dependent_revisions: set[str] = set()
    rows = conn.execute(
        """
        SELECT revision_id, graph_schema, graph_payload
        FROM dungeonmind.knowledge_revisions
        WHERE space_id = %s
        """,
        (space_id,),
    ).fetchall()
    for row in rows:
        content = decode_native_graph_payload(
            row["graph_payload"],
            graph_schema=row["graph_schema"],
        )
        target_ids = {
            evidence.evidence_ref_id
            for evidence in content.evidence
            if evidence.source_revision_id == source_revision_id
        }
        if not target_ids:
            continue
        dependent_revisions.add(row["revision_id"])
        evidence_ids.update(target_ids)
        for assertion in content.assertions:
            for evidence_id in assertion.metadata.evidence_ref_ids:
                if evidence_id in target_ids:
                    citation_refs.add(
                        (row["revision_id"], assertion.assertion_id, evidence_id)
                    )
        for alias in content.aliases:
            for evidence_id in alias.evidence_ref_ids:
                if evidence_id in target_ids:
                    citation_refs.add((row["revision_id"], alias.alias_id, evidence_id))
    publication_count = 0
    if dependent_revisions:
        publication_count = conn.execute(
            """
            SELECT COUNT(DISTINCT publication_id) AS count
            FROM dungeonmind.knowledge_publication_receipts
            WHERE space_id = %s AND published_revision_id = ANY(%s)
            """,
            (space_id, list(dependent_revisions)),
        ).fetchone()["count"]
    return (
        len(evidence_ids),
        len(citation_refs),
        publication_count,
        tuple(sorted(dependent_revisions)),
    )


def _native_pdf_purge_preview(
    conn: Connection[Any],
    space_id: str,
    source_revision_id: str,
    *,
    lock_target: bool = False,
) -> NativePdfSourcePurgePreviewV1 | None:
    lock_sql = " FOR UPDATE" if lock_target else ""
    row = conn.execute(
        """
        SELECT source_artifact, source_revision, source_authority_epoch,
               octet_length(body_bytes) AS source_bytes
        FROM dungeonmind.knowledge_native_pdf_sources AS p
        WHERE p.space_id = %s AND p.source_revision_id = %s
          AND p.source_artifact ->> 'status' = 'active'
          AND p.source_artifact -> 'visibility' ->> 'kind' = 'public'
          AND NOT EXISTS (
              SELECT 1 FROM dungeonmind.knowledge_native_source_withdrawals AS w
              WHERE w.space_id = p.space_id
                AND w.source_artifact_id = p.source_artifact ->> 'source_artifact_id'
                AND w.source_revision_id = p.source_revision_id
          )
        """ + lock_sql,
        (space_id, source_revision_id),
    ).fetchone()
    if row is None:
        return None
    artifact = SourceArtifactV3.model_validate(row["source_artifact"])
    revision = SourceRevisionV2.model_validate(row["source_revision"])
    if (
        revision.source_revision_id != source_revision_id
        or revision.source_artifact_id != artifact.source_artifact_id
        or artifact.current_revision_id != source_revision_id
    ):
        raise PersistenceIntegrityError("native PDF purge target identity drift")
    epoch_row = conn.execute(
        """
        SELECT epoch FROM dungeonmind.knowledge_native_source_authority
        WHERE singleton_id = 1
        """
    ).fetchone()
    if epoch_row is None:
        raise PersistenceIntegrityError("native source authority epoch row missing")
    head = conn.execute(
        """
        SELECT head_revision_id FROM dungeonmind.knowledge_heads
        WHERE space_id = %s
        """,
        (space_id,),
    ).fetchone()
    if head is None:
        raise PersistenceIntegrityError("native PDF purge World head is missing")
    evidence_count, citation_count, publication_count, dependent_revisions = (
        _native_pdf_dependency_counts(conn, space_id, source_revision_id)
    )
    shared = conn.execute(
        """
        SELECT COUNT(*) AS revision_count,
               COALESCE(SUM(octet_length(body_bytes)), 0) AS source_bytes
        FROM dungeonmind.knowledge_native_pdf_sources
        WHERE source_revision_id <> %s
          AND source_revision ->> 'content_sha256' = %s
        """,
        (source_revision_id, revision.content_sha256),
    ).fetchone()
    version_payload = {
        "schema": "dm_native_pdf_source_purge_authority_v1",
        "space_id": space_id,
        "source_artifact_id": artifact.source_artifact_id,
        "source_revision_id": source_revision_id,
        "content_sha256": revision.content_sha256,
        "source_authority_epoch": epoch_row["epoch"],
        "target_source_authority_epoch": row["source_authority_epoch"],
        "head_revision_id": head["head_revision_id"],
        "source_bytes": row["source_bytes"],
        "shared_revision_count": shared["revision_count"],
        "shared_source_bytes": shared["source_bytes"],
        "dependent_graph_evidence_count": evidence_count,
        "dependent_citation_count": citation_count,
        "dependent_revision_ids": list(dependent_revisions),
        "dependent_publication_count": publication_count,
    }
    return NativePdfSourcePurgePreviewV1(
        space_id=space_id,
        source_artifact_id=artifact.source_artifact_id,
        source_revision_id=source_revision_id,
        content_sha256=revision.content_sha256,
        source_authority_epoch=epoch_row["epoch"],
        head_revision_id=head["head_revision_id"],
        authority_version=canonical_sha256(version_payload),
        source_bytes=row["source_bytes"],
        shared_revision_count=shared["revision_count"],
        shared_source_bytes=shared["source_bytes"],
        dependent_graph_evidence_count=evidence_count,
        dependent_citation_count=citation_count,
        dependent_revision_count=len(dependent_revisions),
        dependent_publication_count=publication_count,
    )


def _reject_cross_format_admission(
    conn: Connection[Any],
    space_id: str,
    admission_id: str,
    *,
    other_table: str,
) -> None:
    row = conn.execute(
        sql.SQL("SELECT 1 FROM {}.{} WHERE space_id = %s AND admission_id = %s").format(
            sql.Identifier(SCHEMA), sql.Identifier(other_table)
        ),
        (space_id, admission_id),
    ).fetchone()
    if row is not None:
        raise KnowledgePublicationIdempotencyConflictError(
            space_id=space_id, publication_id=admission_id
        )


def _read_native_record(
    conn: Connection[Any], space_id: str, admission_id: str, *, include_body: bool
) -> dict[str, Any] | None:
    # Metadata discovery binds metadata to the stored fingerprint using its
    # declared body digest. Only an exact body read verifies the actual bytes.
    row = conn.execute(
        sql.SQL(
            """
            SELECT space_id, admission_id, command_sha256, source_authority_epoch,
                   source_artifact_id, source_revision_id, published_revision_id,
                   source_artifact, source_revision, origin, {body_column}, span_proofs,
                   receipt_payload, record_fingerprint
            FROM {}.knowledge_native_source_admissions
            WHERE space_id = %s AND admission_id = %s
            """
        ).format(
            sql.Identifier(SCHEMA),
            body_column=sql.SQL("body_bytes" if include_body else "NULL::bytea AS body_bytes"),
        ),
        (space_id, admission_id),
    ).fetchone()
    if row is None:
        return None
    span_rows = _read_native_span_rows(conn, space_id, admission_id)
    return _verify_native_record(row, span_rows, space_id, admission_id, include_body=include_body)


def _read_native_span_rows(
    conn: Connection[Any], space_id: str, admission_id: str,
) -> list[dict[str, Any]]:
    return conn.execute(
        sql.SQL(
            """
            SELECT span_id, evidence_ref_id, proof
            FROM {}.knowledge_native_source_spans
            WHERE space_id = %s AND admission_id = %s
            """
        ).format(sql.Identifier(SCHEMA)),
        (space_id, admission_id),
    ).fetchall()


def _verify_native_record(
    row: dict[str, Any],
    span_rows: Sequence[dict[str, Any]] | None,
    space_id: str,
    admission_id: str,
    *,
    include_body: bool,
) -> dict[str, Any]:
    try:
        artifact = SourceArtifactV3.model_validate(row["source_artifact"])
        revision = SourceRevisionV2.model_validate(row["source_revision"])
        proofs = tuple(NativeUtf8SpanProofV1.model_validate(item) for item in row["span_proofs"])
        origin = (
            None
            if row["origin"] is None
            else NativeTextSourceOriginV1.model_validate(row["origin"])
        )
        receipt = NativeSourceAdmissionReceiptV1.model_validate(row["receipt_payload"])
        body = bytes(row["body_bytes"]) if include_body else None
    except Exception as exc:
        raise PersistenceIntegrityError("native source record reconstruction failed") from exc
    expected = _record_fingerprint(
        artifact=artifact,
        revision=revision,
        body_sha256=hashlib.sha256(body).hexdigest()
        if body is not None
        else revision.content_sha256,
        proofs=proofs,
        origin=origin,
        receipt=receipt,
    )
    if expected != row["record_fingerprint"]:
        raise PersistenceIntegrityError("native source record fingerprint drift")
    if (
        receipt.space_id != space_id
        or receipt.admission_id != admission_id
        or receipt.command_sha256 != row["command_sha256"]
        or receipt.source_authority_epoch != row["source_authority_epoch"]
        or receipt.source_artifact_id != row["source_artifact_id"]
        or receipt.source_revision_id != row["source_revision_id"]
        or receipt.published_revision_id != row["published_revision_id"]
        or artifact.source_artifact_id != row["source_artifact_id"]
        or revision.source_revision_id != row["source_revision_id"]
        or revision.source_artifact_id != artifact.source_artifact_id
        or origin != receipt.origin
    ):
        raise PersistenceIntegrityError("native source row identity drift")
    if span_rows is None:
        # The batch query verifies the complete mirrored proof set in PostgreSQL.
        spans_match = row["span_index_matches"] is True
    else:
        expected_spans = {
            (proof.span_id, proof.evidence_ref_id, canonical_sha256(proof.model_dump(mode="json")))
            for proof in proofs
        }
        actual_spans = {
            (
                item["span_id"],
                item["evidence_ref_id"],
                canonical_sha256(item["proof"]),
            )
            for item in span_rows
        }
        spans_match = actual_spans == expected_spans
    if not spans_match:
        raise PersistenceIntegrityError("native source span index drift")
    return {
        "space_id": space_id,
        "artifact": artifact,
        "revision": revision,
        "body": body,
        "proofs": proofs,
        "origin": origin,
        "receipt": receipt,
        "epoch": row["source_authority_epoch"],
    }


def _verified_native_metadata(
    conn: Connection[Any], space_id: str, rows: Sequence[dict[str, Any]],
) -> Iterator[dict[str, Any]]:
    if not rows:
        return
    span_rows = conn.execute(
        sql.SQL(
            """
            SELECT admission_id, span_id, evidence_ref_id, proof
            FROM {}.knowledge_native_source_spans
            WHERE space_id = %s AND admission_id = ANY(%s)
            """
        ).format(sql.Identifier(SCHEMA)),
        (space_id, [row["admission_id"] for row in rows]),
    ).fetchall()
    spans_by_admission: dict[str, list[dict[str, Any]]] = {}
    for span in span_rows:
        spans_by_admission.setdefault(span["admission_id"], []).append(span)
    for row in rows:
        admission_id = row["admission_id"]
        yield _verify_native_record(
            row, spans_by_admission.get(admission_id, ()), space_id, admission_id,
            include_body=False,
        )


def _read_native_receipt(
    conn: Connection[Any], space_id: str, admission_id: str
) -> NativeSourceAdmissionReceiptV1 | None:
    record = _read_native_record(conn, space_id, admission_id, include_body=True)
    return None if record is None else record["receipt"]


NativeSourceReadProjection = Callable[
    [str, Sequence[tuple[SourceArtifactV3, SourceRevisionV2, NativeTextSourceOriginV1 | None]]],
    Sequence[SourceArtifactV3],
]


class PostgresNativeSourceEvidenceRepository(PostgresKnowledgeRevisionRepository):
    """Atomic source bytes, proof, native child, receipts and head/event adapter."""

    def __init__(
        self,
        database: PostgresDatabase,
        *,
        verification_cache: VerifiedKnowledgeRevisionCache | None = None,
        after_revision_insert: Callable[[], None] | None = None,
        after_receipt_insert: Callable[[], None] | None = None,
        source_read_projection: NativeSourceReadProjection | None = None,
        after_native_source_insert: Callable[[], None] | None = None,
        after_native_receipt_insert: Callable[[], None] | None = None,
        after_publication_commit: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            database,
            verification_cache=verification_cache,
            after_revision_insert=after_revision_insert,
            after_receipt_insert=after_receipt_insert,
        )
        self._source_read_projection = source_read_projection
        self._after_native_source_insert = after_native_source_insert
        self._after_native_receipt_insert = after_native_receipt_insert
        self._after_native_publication_commit = after_publication_commit

    def retain_native_pdf_source(
        self, request: NativePdfSourceAdmissionV1, body: bytes
    ) -> SourceRevisionV2:
        """Retain one verified upload. The caller must authorize admission first."""
        artifact, revision = build_native_pdf_source_records(request, body)
        page_count = validate_native_pdf_body(body)
        artifact_payload = artifact.model_dump(mode="json")
        revision_payload = revision.model_dump(mode="json")
        with self._database.transaction() as conn:
            _lock_native_epoch(conn)
            _reject_cross_format_admission(
                conn,
                request.space_id,
                request.admission_id,
                other_table="knowledge_native_source_admissions",
            )
            inserted = conn.execute(
                """
                INSERT INTO dungeonmind.knowledge_native_pdf_sources
                    (space_id, admission_id, source_revision_id, source_artifact,
                     source_revision, page_count, body_bytes, source_authority_epoch)
                SELECT %s, %s, %s, %s, %s, %s, %s, epoch + 1
                FROM dungeonmind.knowledge_native_source_authority WHERE singleton_id = 1
                ON CONFLICT (space_id, admission_id) DO NOTHING
                RETURNING source_authority_epoch
                """,
                (
                    request.space_id,
                    request.admission_id,
                    revision.source_revision_id,
                    Jsonb(artifact_payload),
                    Jsonb(revision_payload),
                    page_count,
                    body,
                ),
            ).fetchone()
            if inserted is not None:
                conn.execute(
                    """
                    UPDATE dungeonmind.knowledge_native_source_authority
                    SET epoch = %s WHERE singleton_id = 1
                    """,
                    (inserted["source_authority_epoch"],),
                )
            row = conn.execute(
                """
                SELECT source_artifact, source_revision, page_count, body_bytes
                FROM dungeonmind.knowledge_native_pdf_sources
                WHERE space_id = %s AND admission_id = %s
                """,
                (request.space_id, request.admission_id),
            ).fetchone()
            if row is None:
                raise PersistenceIntegrityError("PDF admission row is missing")
            if (
                row["source_artifact"] != artifact_payload
                or row["source_revision"] != revision_payload
                or row["page_count"] != page_count
                or bytes(row["body_bytes"]) != body
            ):
                raise KnowledgePublicationIdempotencyConflictError(
                    space_id=request.space_id, publication_id=request.admission_id
                )
        return revision

    def list_public_native_pdf_revisions(
        self, space_id: str, *, after_revision_id: str = "", limit: int = 100
    ) -> list[SourceRevisionV2]:
        """List active unwithdrawn public PDFs without loading their bytes."""
        if not 1 <= limit <= 100:
            raise ValueError("PDF revision page size must be between 1 and 100")
        with self._database.transaction() as conn:
            rows = conn.execute(
                """
                SELECT p.source_revision
                FROM dungeonmind.knowledge_native_pdf_sources AS p
                WHERE p.space_id = %s AND p.source_revision_id > %s
                  AND p.source_artifact ->> 'status' = 'active'
                  AND p.source_artifact -> 'visibility' ->> 'kind' = 'public'
                  AND NOT EXISTS (
                      SELECT 1 FROM dungeonmind.knowledge_native_source_withdrawals AS w
                      WHERE w.space_id = p.space_id
                        AND w.source_artifact_id = p.source_artifact ->> 'source_artifact_id'
                        AND w.source_revision_id = p.source_revision_id
                  )
                ORDER BY p.source_revision_id
                LIMIT %s
                """,
                (space_id, after_revision_id, limit),
            ).fetchall()
        return [SourceRevisionV2.model_validate(row["source_revision"]) for row in rows]

    def get_native_pdf_source(
        self, space_id: str, source_revision_id: str
    ) -> tuple[SourceArtifactV3, SourceRevisionV2, int, bytes] | None:
        """Load the exact scoped record for application-level authorization."""
        with self._database.transaction() as conn:
            row = conn.execute(
                """
                SELECT source_artifact, source_revision, page_count, body_bytes
                FROM dungeonmind.knowledge_native_pdf_sources
                WHERE space_id = %s AND source_revision_id = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM dungeonmind.knowledge_native_source_withdrawals AS w
                      WHERE w.space_id = knowledge_native_pdf_sources.space_id
                        AND w.source_artifact_id = source_artifact ->> 'source_artifact_id'
                        AND w.source_revision_id = knowledge_native_pdf_sources.source_revision_id
                  )
                """,
                (space_id, source_revision_id),
            ).fetchone()
        if row is None:
            return None
        artifact = SourceArtifactV3.model_validate(row["source_artifact"])
        revision = SourceRevisionV2.model_validate(row["source_revision"])
        if (
            revision.source_revision_id != source_revision_id
            or revision.source_artifact_id != artifact.source_artifact_id
            or artifact.current_revision_id != source_revision_id
        ):
            raise PersistenceIntegrityError("PDF source record identity mismatch")
        return artifact, revision, row["page_count"], bytes(row["body_bytes"])

    def get_native_source_admission_receipt(
        self, space_id: str, admission_id: str
    ) -> NativeSourceAdmissionReceiptV1 | None:
        with self._database.transaction() as conn:
            return _read_native_receipt(conn, space_id, admission_id)

    def list_native_origin_admissions(
        self, *, space_id: str, namespace: str, object_id: str, through_epoch: int,
        after_epoch: int = 0, limit: int = 100,
    ) -> tuple[NativeSourceAdmissionReceiptV1, ...]:
        if (
            not namespace.strip() or not object_id.strip()
            or min(after_epoch, through_epoch) < 0 or not 1 <= limit <= 100
        ):
            raise ValueError("Invalid native origin admission page")
        with self._database.transaction() as conn:
            rows = conn.execute(
                sql.SQL(
                    """
                    SELECT space_id, admission_id, command_sha256, source_authority_epoch,
                           source_artifact_id, source_revision_id, published_revision_id,
                           source_artifact, source_revision, origin, span_proofs,
                           receipt_payload, record_fingerprint
                    FROM {}.knowledge_native_source_admissions
                    WHERE space_id = %s AND source_authority_epoch > %s
                        AND source_authority_epoch <= %s
                        AND origin ->> 'namespace' = %s AND origin ->> 'object_id' = %s
                    ORDER BY source_authority_epoch LIMIT %s
                    """
                ).format(sql.Identifier(SCHEMA)),
                (space_id, after_epoch, through_epoch, namespace, object_id, limit),
            ).fetchall()
            return tuple(
                record["receipt"] for record in _verified_native_metadata(conn, space_id, rows)
            )

    def publish_native_text_source_evidence(
        self,
        *,
        request: NativeTextSourceAdmissionV1,
        command: PublishKnowledgeRevisionCommand,
        command_sha256: str,
        domain_contract: DomainContractDescriptor,
        semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
        source_artifact: SourceArtifactV3,
        source_revision: SourceRevisionV2,
        body_bytes: bytes,
        span_proofs: Sequence[NativeUtf8SpanProofV1],
    ) -> NativeSourceAdmissionReceiptV1:
        recomputed_command_sha = native_source_command_sha256(
            request=request,
            command=command,
            domain_contract=domain_contract,
            semantic_profile=semantic_profile,
        )
        if recomputed_command_sha != command_sha256:
            raise NativeTextSourceAdmissionIntegrityError("command_fingerprint_mismatch")
        with self._database.transaction() as conn:
            # Global source epoch is always acquired before the per-space CAS lock.
            _lock_native_epoch(conn)
            _reject_cross_format_admission(
                conn,
                request.space_id,
                request.admission_id,
                other_table="knowledge_native_pdf_sources",
            )
            _lock_space(conn, request.space_id, created_at=request.created_at)

            parent = _read_revision(conn, request.space_id, request.expected_parent_revision_id)
            if parent is None:
                raise PersistenceIntegrityError("native source expected parent is missing")
            parts = validate_native_source_write(
                request=request,
                command=command,
                command_sha256=command_sha256,
                domain_contract=domain_contract,
                semantic_profile=semantic_profile,
                source_artifact=source_artifact,
                source_revision=source_revision,
                body_bytes=body_bytes,
                span_proofs=span_proofs,
                parent=parent,
            )
            existing = _read_native_receipt(conn, request.space_id, request.admission_id)
            if existing is not None:
                if existing.command_sha256 != recomputed_command_sha:
                    raise KnowledgePublicationIdempotencyConflictError(
                        space_id=request.space_id, publication_id=request.admission_id
                    )
                return existing
            if _read_receipt(conn, request.space_id, request.admission_id) is not None:
                raise KnowledgePublicationIdempotencyConflictError(
                    space_id=request.space_id, publication_id=request.admission_id
                )

            def insert_child(value: StoredKnowledgeRevision) -> None:
                _insert_revision(conn, value)
                if self._after_revision_insert is not None:
                    self._after_revision_insert()

            stored = commit_expected_parent(
                command,
                read_head=lambda: _read_head(conn, request.space_id),
                read_parent_schema=lambda revision_id: _read_parent_graph_schema(
                    conn, request.space_id, revision_id,
                ),
                read_revision=lambda revision_id: _read_revision(
                    conn, request.space_id, revision_id
                ),
                insert_revision=insert_child,
                advance_head=lambda head, event: _advance_head(conn, head, event),
            )
            publication_receipt = KnowledgePublicationReceipt(
                space_id=request.space_id,
                publication_id=request.admission_id,
                command_sha256=canonical_sha256(command.model_dump(mode="json")),
                expected_parent_revision_id=request.expected_parent_revision_id,
                published_revision_id=stored.revision.revision_id,
                graph_payload_sha256=stored.graph_payload_sha256,
            )
            _insert_receipt(conn, publication_receipt)
            if self._after_receipt_insert is not None:
                self._after_receipt_insert()

            epoch_row = conn.execute(
                sql.SQL(
                    "UPDATE {}.knowledge_native_source_authority "
                    "SET epoch = epoch + 1 WHERE singleton_id = 1 RETURNING epoch"
                ).format(sql.Identifier(SCHEMA))
            ).fetchone()
            if epoch_row is None:
                raise PersistenceIntegrityError("native source epoch update returned no row")
            epoch = epoch_row["epoch"]
            companion = NativeSourceAdmissionReceiptV1(
                space_id=request.space_id,
                admission_id=request.admission_id,
                command_sha256=command_sha256,
                source_authority_epoch=epoch,
                source_artifact_id=parts.artifact.source_artifact_id,
                source_revision_id=parts.revision.source_revision_id,
                origin=request.origin,
                published_revision_id=stored.revision.revision_id,
                bindings=[
                    NativeTextSourceAdmissionBindingV1(
                        client_ref=span.client_ref,
                        span_id=proof.span_id,
                        evidence_ref_id=proof.evidence_ref_id,
                    )
                    for span, proof in zip(request.spans, parts.span_proofs, strict=True)
                ],
                publication_receipt=publication_receipt,
            )
            fingerprint = _record_fingerprint(
                artifact=parts.artifact,
                revision=parts.revision,
                body_sha256=hashlib.sha256(parts.body_bytes).hexdigest(),
                proofs=parts.span_proofs,
                origin=request.origin,
                receipt=companion,
            )
            conn.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.knowledge_native_source_admissions (
                        space_id, admission_id, schema_version, command_sha256,
                        source_authority_epoch, source_artifact_id, source_revision_id,
                        published_revision_id, source_artifact, source_revision, origin,
                        body_bytes, span_proofs, receipt_payload, record_fingerprint
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """
                ).format(sql.Identifier(SCHEMA)),
                (
                    request.space_id,
                    request.admission_id,
                    companion.schema_version,
                    command_sha256,
                    epoch,
                    parts.artifact.source_artifact_id,
                    parts.revision.source_revision_id,
                    stored.revision.revision_id,
                    jsonb(parts.artifact.model_dump(mode="json")),
                    jsonb(parts.revision.model_dump(mode="json")),
                    (
                        None
                        if request.origin is None
                        else jsonb(request.origin.model_dump(mode="json"))
                    ),
                    parts.body_bytes,
                    jsonb([item.model_dump(mode="json") for item in parts.span_proofs]),
                    jsonb(companion.model_dump(mode="json")),
                    fingerprint,
                ),
            )
            if self._after_native_source_insert is not None:
                self._after_native_source_insert()
            for proof in parts.span_proofs:
                conn.execute(
                    sql.SQL(
                        """
                        INSERT INTO {}.knowledge_native_source_spans (
                            span_id, evidence_ref_id, space_id, admission_id, proof
                        ) VALUES (%s, %s, %s, %s, %s)
                        """
                    ).format(sql.Identifier(SCHEMA)),
                    (
                        proof.span_id,
                        proof.evidence_ref_id,
                        request.space_id,
                        request.admission_id,
                        jsonb(proof.model_dump(mode="json")),
                    ),
                )
            store_native_span_terms(
                conn, space_id=request.space_id, admission_id=request.admission_id,
                artifact_id=parts.artifact.source_artifact_id,
                content_sha256=parts.revision.content_sha256,
                body=parts.body_bytes, proofs=parts.span_proofs,
            )
            if self._after_native_receipt_insert is not None:
                self._after_native_receipt_insert()

        if self._after_native_publication_commit is not None:
            self._after_native_publication_commit()
        return companion

    def get_native_source_evidence_extension_receipt(
        self, space_id: str, extension_id: str
    ) -> NativeSourceEvidenceExtensionReceiptV1 | None:
        with self._database.transaction() as conn:
            return _read_extension(conn, space_id, extension_id)

    def get_native_source_publication_extension_receipt(
        self, space_id: str, operation_id: str
    ) -> NativeSourceEvidenceExtensionReceiptV1 | None:
        with self._database.transaction() as conn:
            return _read_extension(conn, space_id, operation_id, metadata_only=True)

    def get_native_source_publication_support(
        self, space_id: str, source_revision_id: str, span_id: str
    ) -> NativeSourcePublicationSupportRefV1 | None:
        with self._database.transaction() as conn:
            return _lookup_source_support(
                conn,
                _ExtensionLockedView(conn, self._database),
                space_id,
                source_revision_id,
                span_id,
            )

    def get_native_source_publication_source(
        self, space_id: str, admission_id: str
    ) -> tuple[SourceRevisionV2, tuple[NativeUtf8SpanProofV1, ...], NativeSourceAdmissionReceiptV1]:
        with self._database.transaction() as conn:
            return _source_publication_metadata(conn, space_id, admission_id)

    def get_native_source_publication_receipt(
        self, space_id: str, publication_id: str
    ) -> GovernedNativeSourcePublicationReceiptV1 | None:
        with self._database.transaction() as conn:
            return _read_source_publication(conn, space_id, publication_id)

    def publish_governed_native_source_publication(
        self,
        *,
        request: GovernedNativeSourcePublicationV1 | GovernedNativeSourcePublicationV2,
        domain_contract: DomainContractDescriptor,
        semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
        audience_labels: Sequence[str],
    ) -> GovernedNativeSourcePublicationReceiptV1:
        from ...application.vnext.errors import KnowledgePublicationOutcomeUnknownError
        from ...application.vnext.native_source_publication import (
            make_receipt,
            publication_plan,
            snapshot_inputs,
        )
        from ...contracts.vnext.native_source_publication import (
            GovernedNativeSourcePublicationReceiptV1,
        )

        request, domain, profile = snapshot_inputs(request, domain_contract, semantic_profile)
        with self._database.transaction() as conn:
            _lock_native_epoch(conn)
            _lock_space(conn, request.space_id, created_at=request.created_at)
            locked = _ExtensionLockedView(conn, self._database)
            record = _read_native_record(
                conn, request.space_id, request.original_admission_id, include_body=False
            )
            intervals = (
                set() if record is None else {(p.start_byte, p.end_byte) for p in record["proofs"]}
            )
            rows = conn.execute(
                sql.SQL(
                    "SELECT extension_id FROM {}.knowledge_native_source_extensions WHERE "
                    "space_id=%s AND source_revision_id=%s"
                ).format(sql.Identifier(SCHEMA)),
                (request.space_id, request.source_revision_id),
            ).fetchall()
            for row in rows:
                intervals.update(
                    (p.start_byte, p.end_byte)
                    for p in _read_extension(conn, request.space_id, row["extension_id"]).proofs
                )
            intervals.update(
                _publication_intervals(conn, request.space_id, request.source_revision_id)
            )
            plan = publication_plan(
                locked,
                request,
                domain,
                profile,
                audience_labels=tuple(audience_labels),
                intervals=intervals,
            )
            if isinstance(plan, GovernedNativeSourcePublicationReceiptV1):
                return plan

            def insert_child(stored: StoredKnowledgeRevision) -> None:
                _insert_revision(conn, stored)
                if self._after_revision_insert:
                    self._after_revision_insert()

            stored = commit_expected_parent(
                plan.command,
                read_head=lambda: _read_head(conn, request.space_id),
                read_parent_schema=lambda revision_id: _read_parent_graph_schema(
                    conn, request.space_id, revision_id,
                ),
                read_revision=lambda rid: _read_revision(conn, request.space_id, rid),
                insert_revision=insert_child,
                advance_head=lambda head, event: _advance_head(conn, head, event),
            )
            pub = KnowledgePublicationReceipt(
                space_id=request.space_id,
                publication_id=request.publication_id,
                command_sha256=canonical_sha256(plan.command.model_dump(mode="json")),
                expected_parent_revision_id=request.expected_parent_revision_id,
                published_revision_id=stored.revision.revision_id,
                graph_payload_sha256=stored.graph_payload_sha256,
            )
            _insert_receipt(conn, pub)
            if self._after_receipt_insert:
                self._after_receipt_insert()
            if request.evidence.mode == "new_intervals":
                conn.execute(
                    sql.SQL(
                        "UPDATE {}.knowledge_native_source_authority SET epoch=epoch+1 WHERE "
                        "singleton_id=1"
                    ).format(sql.Identifier(SCHEMA))
                )
            receipt = make_receipt(request, plan, pub)
            conn.execute(
                sql.SQL(
                    "INSERT INTO "
                    "{}.knowledge_native_source_publications(space_id,publication_id,original_admission_id,source_artifact_id,source_revision_id,mode,source_authority_epoch_before,source_authority_epoch_after,receipt_payload,record_fingerprint)"
                    " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                ).format(sql.Identifier(SCHEMA)),
                (
                    receipt.space_id,
                    receipt.publication_id,
                    receipt.original_admission_id,
                    receipt.source_artifact_id,
                    receipt.source_revision_id,
                    receipt.mode,
                    receipt.source_authority_epoch_before,
                    receipt.source_authority_epoch_after,
                    jsonb(receipt.model_dump(mode="json")),
                    canonical_sha256(receipt.model_dump(mode="json")),
                ),
            )
            if plan.verified_body is not None:
                store_native_span_terms(
                    conn, space_id=request.space_id, admission_id=request.original_admission_id,
                    artifact_id=request.source_artifact_id,
                    content_sha256=request.expected_body_sha256,
                    body=plan.verified_body, proofs=plan.proofs,
                )
            if self._after_native_source_insert:
                self._after_native_source_insert()
            if self._after_native_receipt_insert:
                self._after_native_receipt_insert()
        if self._after_native_publication_commit:
            try:
                self._after_native_publication_commit()
            except Exception as exc:
                raise KnowledgePublicationOutcomeUnknownError(
                    space_id=request.space_id,
                    publication_id=request.publication_id,
                    expected_published_revision_id=stored.revision.revision_id,
                    reason="post_commit_acknowledgement_failed",
                ) from exc
        return receipt

    def publish_native_source_evidence_extension(
        self,
        *,
        request: NativeSourceEvidenceExtensionV1,
        domain_contract: DomainContractDescriptor,
        semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
        audience_labels: Sequence[str],
    ) -> NativeSourceEvidenceExtensionReceiptV1:
        from ...application.vnext.errors import KnowledgePublicationOutcomeUnknownError
        from ...application.vnext.native_source_extension import (
            extension_plan,
            make_extension_receipt,
            snapshot_extension_inputs,
        )

        request, domain_contract, semantic_profile = snapshot_extension_inputs(
            request, domain_contract, semantic_profile
        )
        audience_labels = tuple(audience_labels)

        with self._database.transaction() as conn:
            _lock_native_epoch(conn)
            _lock_space(conn, request.space_id, created_at=request.created_at)
            locked = _ExtensionLockedView(conn, self._database)
            root_record = _read_native_record(
                conn, request.space_id, request.original_admission_id, include_body=True
            )
            intervals = (
                set()
                if root_record is None
                else {(p.start_byte, p.end_byte) for p in root_record["proofs"]}
            )
            rows = conn.execute(
                sql.SQL(
                    "SELECT extension_id FROM {}.knowledge_native_source_extensions "
                    "WHERE space_id=%s AND source_revision_id=%s"
                ).format(sql.Identifier(SCHEMA)),
                (request.space_id, request.source_revision_id),
            ).fetchall()
            for row in rows:
                prior = _read_extension(conn, request.space_id, row["extension_id"])
                intervals.update((p.start_byte, p.end_byte) for p in prior.proofs)
            intervals.update(
                _publication_intervals(conn, request.space_id, request.source_revision_id)
            )
            plan = extension_plan(
                repository=locked,
                request=request,
                domain_contract=domain_contract,
                semantic_profile=semantic_profile,
                audience_labels=audience_labels,
                registered_intervals=intervals,
                read_ancestor_header=lambda space, revision: _read_revision_header(
                    conn, space, revision
                ),
            )
            if isinstance(plan, NativeSourceEvidenceExtensionReceiptV1):
                return plan
            command = plan.command

            def insert_child(value: StoredKnowledgeRevision) -> None:
                _insert_revision(conn, value)
                if self._after_revision_insert:
                    self._after_revision_insert()

            stored = commit_expected_parent(
                command,
                read_head=lambda: _read_head(conn, request.space_id),
                read_parent_schema=lambda revision_id: _read_parent_graph_schema(
                    conn, request.space_id, revision_id,
                ),
                read_revision=lambda rid: _read_revision(conn, request.space_id, rid),
                insert_revision=insert_child,
                advance_head=lambda head, event: _advance_head(conn, head, event),
            )
            publication = KnowledgePublicationReceipt(
                space_id=request.space_id,
                publication_id=request.extension_id,
                command_sha256=canonical_sha256(command.model_dump(mode="json")),
                expected_parent_revision_id=request.expected_parent_revision_id,
                published_revision_id=stored.revision.revision_id,
                graph_payload_sha256=stored.graph_payload_sha256,
            )
            _insert_receipt(conn, publication)
            if self._after_receipt_insert:
                self._after_receipt_insert()
            epoch = conn.execute(
                sql.SQL(
                    "UPDATE {}.knowledge_native_source_authority SET epoch=epoch+1 "
                    "WHERE singleton_id=1 RETURNING epoch"
                ).format(sql.Identifier(SCHEMA))
            ).fetchone()["epoch"]
            receipt = make_extension_receipt(plan, epoch, publication)
            if root_record is None or root_record["body"] is None:
                raise PersistenceIntegrityError("verified native source root is missing")
            store_native_span_terms(
                conn, space_id=request.space_id, admission_id=request.original_admission_id,
                artifact_id=request.source_artifact_id,
                content_sha256=request.expected_body_sha256,
                body=root_record["body"], proofs=plan.proofs,
            )
            conn.execute(
                sql.SQL(
                    "INSERT INTO {}.knowledge_native_source_extensions("
                    "space_id,extension_id,original_admission_id,source_artifact_id,"
                    "source_revision_id,source_authority_epoch,receipt_payload,record_fingerprint) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)"
                ).format(sql.Identifier(SCHEMA)),
                (
                    request.space_id,
                    request.extension_id,
                    request.original_admission_id,
                    request.source_artifact_id,
                    request.source_revision_id,
                    epoch,
                    jsonb(receipt.model_dump(mode="json")),
                    canonical_sha256(receipt.model_dump(mode="json")),
                ),
            )
            if self._after_native_source_insert:
                self._after_native_source_insert()
            if self._after_native_receipt_insert:
                self._after_native_receipt_insert()
        if self._after_native_publication_commit:
            try:
                self._after_native_publication_commit()
            except Exception as exc:
                raise KnowledgePublicationOutcomeUnknownError(
                    space_id=request.space_id,
                    publication_id=request.extension_id,
                    expected_published_revision_id=receipt.publication_receipt.published_revision_id,
                    reason="extension_commit_acknowledgement_lost",
                ) from exc
        return receipt

    def withdraw_native_source(
        self, *, space_id: str, source_artifact_id: str, source_revision_id: str
    ) -> int:
        """Withdraw an exact admitted source and return its authority epoch."""
        identity = (space_id, source_artifact_id, source_revision_id)
        with self._database.transaction() as conn:
            _lock_native_epoch(conn)
            existing = conn.execute(
                """
                SELECT source_authority_epoch
                FROM dungeonmind.knowledge_native_source_withdrawals
                WHERE space_id = %s AND source_artifact_id = %s AND source_revision_id = %s
                """,
                identity,
            ).fetchone()
            if existing is not None:
                return existing["source_authority_epoch"]
            admitted = conn.execute(
                """
                SELECT 1 FROM dungeonmind.knowledge_native_source_admissions
                WHERE space_id = %s AND source_artifact_id = %s AND source_revision_id = %s
                UNION ALL
                SELECT 1 FROM dungeonmind.knowledge_native_pdf_sources
                WHERE space_id = %s AND source_artifact ->> 'source_artifact_id' = %s
                  AND source_revision_id = %s
                """,
                identity + identity,
            ).fetchall()
            if not admitted:
                raise ValueError("Native source identity is not admitted in this space")
            if len(admitted) != 1:
                raise PersistenceIntegrityError("Native source identity is ambiguous")
            epoch = conn.execute(
                """
                UPDATE dungeonmind.knowledge_native_source_authority
                SET epoch = epoch + 1 WHERE singleton_id = 1 RETURNING epoch
                """
            ).fetchone()["epoch"]
            conn.execute(
                """
                INSERT INTO dungeonmind.knowledge_native_source_withdrawals
                    (space_id, source_artifact_id, source_revision_id, source_authority_epoch)
                VALUES (%s, %s, %s, %s)
                """,
                (*identity, epoch),
            )
            return epoch

    def prepare_native_span_terms(
        self, *, space_id: str, pins: Sequence[NativeTextSpanPin],
    ) -> int:
        """Prepare verified retained spans for one exact source revision off the read path."""
        pins = tuple(pins)
        if not 0 < len(pins) <= MAX_NATIVE_TEXT_PASSAGE_BATCH_SPANS:
            raise ValueError("term preparation requires one bounded batch of span pins")
        source = {(p.source_artifact_id, p.source_revision_id, p.content_sha256) for p in pins}
        if len(source) != 1 or len({pin.span_id for pin in pins}) != len(pins):
            raise ValueError("term preparation requires unique pins for one exact source")
        (artifact_id, revision_id, digest), = source
        keys = tuple((artifact_id, revision_id, pin.span_id) for pin in pins)
        with self._database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            epoch = conn.execute(
                "SELECT epoch FROM dungeonmind.knowledge_native_source_authority "
                "WHERE singleton_id = 1",
            ).fetchone()
            if epoch is None:
                raise PersistenceIntegrityError("native source authority epoch row missing")
            view = _PostgresNativeTextSourceView(self._database, space_id, epoch["epoch"])
            records = view._read_native_span_records(keys, include_body=True, connection=conn)
            first = records[0]
            if first is None or first.body is None:
                raise PersistenceIntegrityError("term preparation source is unavailable")
            proofs = []
            for record, pin in zip(records, pins, strict=True):
                if (
                    record is None or record.artifact.status != "active"
                    or record.artifact.current_revision_id != revision_id
                    or not pin.matches(record.proof, record.revision.content_sha256)
                    or pin.end_byte > first.body_size
                    or pin.end_byte - pin.start_byte >= first.body_size
                    or hashlib.sha256(first.body[pin.start_byte:pin.end_byte]).hexdigest()
                    != pin.slice_sha256
                ):
                    raise PersistenceIntegrityError("term preparation differs from the exact pin")
                proofs.append(record.proof)
            store_native_span_terms(
                conn, space_id=space_id, admission_id=first.admission_id,
                artifact_id=artifact_id, content_sha256=digest, body=first.body, proofs=proofs,
            )
        return len(proofs)

    def open_native_source_view(self, space_id: str) -> NativeTextSourceView:
        return self._open_native_source_view(space_id)

    @contextmanager
    def reuse_native_source_read_connection(self) -> Iterator[None]:
        """Share read transport for one bounded sequence of independent source opens.

        The caller owns the synchronous selection boundary. Each nested source
        read scope acquires the current epoch, runs its own transactions, and
        expires when that scope closes.
        """
        with self._database.reuse_read_connection():
            yield

    @contextmanager
    def open_native_source_read_scope(self, space_id: str) -> Iterator[NativeTextSourceView]:
        """Acquire the current epoch and subsequent reads on one owned connection."""
        with self._database.read_scope() as transactions:
            yield self._open_native_source_view(space_id, transactions=transactions)

    def _open_native_source_view(
        self, space_id: str, *, transactions: ReadTransactions | None = None
    ) -> _PostgresNativeTextSourceView:
        transactions = self._database if transactions is None else transactions
        with transactions.transaction() as conn:
            row = conn.execute(
                sql.SQL(
                    "SELECT epoch FROM {}.knowledge_native_source_authority WHERE singleton_id = 1"
                ).format(sql.Identifier(SCHEMA))
            ).fetchone()
            if row is None:
                raise PersistenceIntegrityError("native source authority epoch row missing")
            return _PostgresNativeTextSourceView(
                transactions, space_id, row["epoch"], self._source_read_projection,
            )


@dataclass(frozen=True, slots=True)
class _NativeSpanRecord:
    admission_id: str
    artifact: SourceArtifactV3
    revision: SourceRevisionV2
    proof: NativeUtf8SpanProofV1
    epoch: int
    body: bytes | None
    body_size: int


class _PostgresNativeTextSourceView:
    __slots__ = ("_database", "_epoch", "_projection", "_space_id")

    def __init__(
        self, database: ReadTransactions, space_id: str, epoch: int,
        projection: NativeSourceReadProjection | None = None,
    ) -> None:
        self._database = database
        self._space_id = space_id
        self._epoch = epoch
        self._projection = projection

    def _project_artifacts(
        self,
        records: Sequence[Mapping[str, Any]],
        withdrawn: Sequence[tuple[str, str]] | set[tuple[str, str]],
    ) -> dict[tuple[str, str], SourceArtifactV3]:
        """Apply the host's current policy to verified rows, preserving withdrawals."""
        entries = [
            (record["artifact"], record["revision"], record["origin"]) for record in records
        ]
        if self._projection is None:
            return {
                (artifact.source_artifact_id, revision.source_revision_id): (
                    artifact.model_copy(update={"status": "retracted"})
                    if (artifact.source_artifact_id, revision.source_revision_id) in withdrawn
                    else artifact
                )
                for artifact, revision, _ in entries
            }
        projected = self._projection(self._space_id, [
            (
                artifact.model_copy(deep=True),
                revision.model_copy(deep=True),
                origin.model_copy(deep=True) if origin is not None else None,
            )
            for artifact, revision, origin in entries
        ])
        artifacts = {}
        for (original, revision, _), artifact in zip(entries, projected, strict=True):
            if original.model_copy(update={
                "visibility": artifact.visibility, "status": artifact.status,
            }) != artifact:
                raise PersistenceIntegrityError(
                    "native source read projection changed record identity",
                )
            pair = (original.source_artifact_id, revision.source_revision_id)
            if pair in withdrawn or original.status == "retracted":
                artifact = artifact.model_copy(update={"status": "retracted"})
            artifacts[pair] = artifact
        return artifacts

    @property
    def epoch(self) -> int:
        return self._epoch

    def _with_transactions(self, transactions: ReadTransactions) -> _PostgresNativeTextSourceView:
        return _PostgresNativeTextSourceView(
            transactions, self._space_id, self._epoch, self._projection,
        )

    @contextmanager
    def read_scope(self) -> Iterator[_PostgresNativeTextSourceView]:
        with self._database.read_scope() as transactions:
            yield self._with_transactions(transactions)

    def open_coherent_view(self) -> _PostgresNativeTextSourceView:
        return self._with_transactions(self._database)

    def get_provenance_snapshot(
        self, *, artifact_ids: Sequence[str], revision_ids: Sequence[str]
    ) -> KnowledgeProvenanceSnapshot:
        """General Graph evidence reader projects the same native metadata load."""
        return self.get_native_metadata_snapshot(
            artifact_ids=artifact_ids, revision_ids=revision_ids
        ).provenance

    def get_native_metadata_snapshot(
        self, *, artifact_ids: Sequence[str], revision_ids: Sequence[str]
    ) -> NativeTextSourceSnapshot:
        requested_artifacts = tuple(sorted(set(artifact_ids)))
        requested_revisions = tuple(sorted(set(revision_ids)))
        origins: dict[tuple[str, str], NativeTextSourceOriginV1 | None] = {}
        artifacts: dict[str, SourceArtifactV3] = {}
        revisions: dict[str, SourceRevisionV2] = {}
        if requested_artifacts or requested_revisions:
            with self._database.transaction() as conn:
                rows = conn.execute(
                    sql.SQL(
                        """
                        SELECT space_id, admission_id, command_sha256, source_authority_epoch,
                               source_artifact_id, source_revision_id, published_revision_id,
                               source_artifact, source_revision, origin, span_proofs,
                               receipt_payload, record_fingerprint
                        FROM {}.knowledge_native_source_admissions
                        WHERE space_id = %s AND source_authority_epoch <= %s
                          AND (source_artifact_id = ANY(%s) OR source_revision_id = ANY(%s))
                        """
                    ).format(sql.Identifier(SCHEMA)),
                    (
                        self._space_id,
                        self._epoch,
                        list(requested_artifacts),
                        list(requested_revisions),
                    ),
                ).fetchall()
                records = tuple(_verified_native_metadata(conn, self._space_id, rows))
                projected = self._project_artifacts(records, ())
                for record in records:
                    revision = record["revision"]
                    artifact = projected[(revision.source_artifact_id, revision.source_revision_id)]
                    if artifact.source_artifact_id in requested_artifacts:
                        artifacts[artifact.source_artifact_id] = artifact
                    if revision.source_revision_id in requested_revisions:
                        revisions[revision.source_revision_id] = revision
                        pair = (artifact.source_artifact_id, revision.source_revision_id)
                        origins[pair] = record["origin"]
                pdf_rows = conn.execute(
                    """
                    SELECT source_revision_id, source_artifact, source_revision
                    FROM dungeonmind.knowledge_native_pdf_sources
                    WHERE space_id = %s AND source_authority_epoch <= %s
                      AND (source_artifact ->> 'source_artifact_id' = ANY(%s)
                           OR source_revision_id = ANY(%s))
                    """,
                    (
                        self._space_id,
                        self._epoch,
                        list(requested_artifacts),
                        list(requested_revisions),
                    ),
                ).fetchall()
                for row in pdf_rows:
                    artifact = SourceArtifactV3.model_validate(row["source_artifact"])
                    revision = SourceRevisionV2.model_validate(row["source_revision"])
                    if (
                        revision.source_revision_id != row["source_revision_id"]
                        or revision.source_artifact_id != artifact.source_artifact_id
                        or artifact.current_revision_id != revision.source_revision_id
                    ):
                        raise PersistenceIntegrityError("PDF source record identity mismatch")
                    if artifact.source_artifact_id in requested_artifacts:
                        artifacts[artifact.source_artifact_id] = artifact
                    if revision.source_revision_id in requested_revisions:
                        revisions[revision.source_revision_id] = revision
                withdrawn = _withdrawn_sources(
                    conn, self._space_id, requested_artifacts, self._epoch
                )
                for artifact_id, artifact in artifacts.items():
                    if (
                        artifact.current_revision_id is not None
                        and (artifact_id, artifact.current_revision_id) in withdrawn
                    ):
                        artifacts[artifact_id] = artifact.model_copy(update={"status": "retracted"})
        provenance = _build_snapshot_from_loaded(
            loaded_artifacts=artifacts,
            loaded_revisions=revisions,
            requested_artifacts=requested_artifacts,
            requested_revisions=requested_revisions,
            missing_artifacts=tuple(item for item in requested_artifacts if item not in artifacts),
            missing_revisions=tuple(item for item in requested_revisions if item not in revisions),
        )

        return NativeTextSourceSnapshot(provenance=provenance, _origins=origins)

    def get_native_text_sources(
        self, keys: Sequence[tuple[str, str, str]]
    ) -> tuple[StoredNativeTextSource | None, ...]:
        """Resolve ordered exact span keys at this space and authority epoch."""
        result = []
        for record in self._read_native_span_records(keys, include_body=True):
            if record is None:
                result.append(None)
                continue
            if record.body is None:
                raise PersistenceIntegrityError("native citation body is missing")
            result.append(StoredNativeTextSource(
                record.artifact, record.revision, record.body, record.proof, record.epoch,
            ))
        return tuple(result)

    def get_native_span_metadata(
        self, keys: Sequence[tuple[str, str, str]],
    ) -> tuple[_NativeSpanRecord | None, ...]:
        """Resolve persisted proofs and bounds without transferring source bodies."""
        return self._read_native_span_records(keys, include_body=False)

    def _read_native_span_records(
        self, keys: Sequence[tuple[str, str, str]], *, include_body: bool,
        connection: Connection[Any] | None = None,
        hash_stored_body: bool = True,
    ) -> tuple[_NativeSpanRecord | None, ...]:
        if not keys:
            return ()
        requested: dict[tuple[str, str], set[str]] = {}
        for artifact_id, revision_id, span_id in keys:
            requested.setdefault((artifact_id, revision_id), set()).add(span_id)

        resolved = {}
        transaction = (
            self._database.transaction() if connection is None else nullcontext(connection)
        )
        with transaction as conn:
            rows = conn.execute(
                sql.SQL("""
                SELECT a.space_id, a.admission_id, a.command_sha256, a.source_authority_epoch,
                       a.source_artifact_id, a.source_revision_id, a.published_revision_id,
                       a.source_artifact, a.source_revision, a.origin, {},
                       octet_length(a.body_bytes) AS body_size, a.span_proofs,
                       {} AS stored_body_sha256,
                       a.receipt_payload, a.record_fingerprint,
                       CASE WHEN jsonb_typeof(a.span_proofs) = 'array' THEN
                           jsonb_array_length(a.span_proofs) = (
                               SELECT count(*) FROM dungeonmind.knowledge_native_source_spans AS s
                               WHERE (s.space_id, s.admission_id) = (a.space_id, a.admission_id)
                           )
                           AND NOT EXISTS (
                               SELECT 1 FROM jsonb_array_elements(a.span_proofs) AS expected(proof)
                               LEFT JOIN dungeonmind.knowledge_native_source_spans AS s
                                 ON (s.space_id, s.admission_id) = (a.space_id, a.admission_id)
                                AND s.span_id = expected.proof->>'span_id'
                               WHERE s.evidence_ref_id IS DISTINCT FROM
                                         expected.proof->>'evidence_ref_id'
                                  OR s.proof::text IS DISTINCT FROM expected.proof::text
                           )
                       ELSE false END AS span_index_matches
                FROM dungeonmind.knowledge_native_source_admissions AS a
                JOIN unnest(%s::text[], %s::text[]) AS requested(artifact_id, revision_id)
                  ON a.source_artifact_id = requested.artifact_id
                 AND a.source_revision_id = requested.revision_id
                WHERE a.space_id = %s AND a.source_authority_epoch <= %s
                """).format(
                    sql.SQL("a.body_bytes" if include_body else "NULL AS body_bytes"),
                    sql.SQL("encode(sha256(a.body_bytes), 'hex')"
                            if not include_body and hash_stored_body else "NULL"),
                ),
                (
                    [artifact for artifact, _ in requested],
                    [revision for _, revision in requested],
                    self._space_id,
                    self._epoch,
                ),
            ).fetchall()
            if not rows:
                return (None,) * len(keys)
            withdrawn = _withdrawn_sources(
                conn, self._space_id, sorted({artifact for artifact, _ in requested}), self._epoch
            )
            records = [
                _verify_native_record(
                    row, None, self._space_id, row["admission_id"], include_body=include_body,
                )
                for row in rows
            ]
            projected = self._project_artifacts(records, withdrawn)
            for row, record in zip(rows, records, strict=True):
                pair = (row["source_artifact_id"], row["source_revision_id"])
                admission_id = row["admission_id"]
                if (
                    not include_body
                    and hash_stored_body
                    and row["stored_body_sha256"] != record["revision"].content_sha256
                ):
                    raise PersistenceIntegrityError("native source body digest drift")
                proofs = {proof.span_id: (proof, record["epoch"]) for proof in record["proofs"]}
                missing = requested[pair] - proofs.keys()
                if missing:
                    proofs.update(
                        self._read_additional_spans(
                            conn, pair, record, missing, narrow=True,
                            diagnose_missing=hash_stored_body,
                        )
                    )

                artifact = projected[pair]
                for span_id in requested[pair] & proofs.keys():
                    proof, epoch = proofs[span_id]
                    resolved[(*pair, span_id)] = _NativeSpanRecord(
                        admission_id, artifact, record["revision"], proof, epoch, record["body"],
                        row["body_size"],
                    )
        return tuple(resolved.get(key) for key in keys)

    def get_native_text_span(
        self,
        pin: NativeTextSpanPin,
        *,
        allow: Callable[[SourceArtifactV3, SourceRevisionV2], bool],
    ) -> StoredNativeTextSpan | None:
        """Keep the verified metadata and the selected bytes in one read snapshot."""
        length = pin.end_byte - pin.start_byte
        if not 0 < length <= MAX_NATIVE_TEXT_PASSAGE_BYTES:
            return None
        key = (pin.source_artifact_id, pin.source_revision_id, pin.span_id)
        with self._database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            record, = self._read_native_span_records((key,), include_body=False, connection=conn)
            if record is None or not allow(record.artifact, record.revision):
                return None
            if record.proof.end_byte > record.body_size:
                raise PersistenceIntegrityError("native source span exceeds verified body bounds")
            if length >= record.body_size or not pin.matches(
                record.proof, record.revision.content_sha256,
            ):
                return None
            result, = self._read_span_bytes(conn, [(key, record)])
            return result

    def read_native_evidence_spans(
        self,
        keys: tuple[tuple[str, str, str], ...],
        *,
        allow: Callable[
            [tuple[str, str, str], SourceArtifactV3, SourceRevisionV2, NativeUtf8SpanProofV1],
            bool,
        ],
        transfer_waves: int = 1,
        reserve_transfer: NativeSpanTransferReservation | None = None,
        reuse_transfer: NativeSpanTransferReuse | None = None,
    ) -> tuple[tuple[StoredNativeTextSpan, ...], bool]:
        """Select and verify bounded byte ranges in one source snapshot."""
        reused: dict[str, bytes] = {}

        def reuse_or_reserve(
            artifact: SourceArtifactV3,
            revision: SourceRevisionV2,
            proof: NativeUtf8SpanProofV1,
            body_size: int,
        ) -> bool:
            retained = reuse_transfer(artifact, revision, proof, body_size)
            if retained is None:
                return reserve_transfer is None or reserve_transfer(
                    artifact, revision, proof, body_size,
                )
            if type(retained) is not bytes or len(retained) != proof.end_byte - proof.start_byte:
                raise PersistenceIntegrityError("reused native source span has an invalid extent")
            reused[proof.evidence_ref_id] = retained
            return True

        reserve = reuse_or_reserve if reuse_transfer is not None else reserve_transfer
        with self._database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            waves, complete = self._native_passage_waves(
                conn, keys, allow, transfer_waves, reserve_transfer=reserve,
            )
            reuse_options = {"reused": reused} if reused else {}
            return tuple(
                span for wave in waves for span in self._read_span_bytes(
                    conn, wave, verify_body_digest=True, **reuse_options,
                )
            ), complete

    def read_native_evidence_terms(
        self,
        keys: tuple[tuple[str, str, str], ...],
        *,
        allow: Callable[
            [tuple[str, str, str], SourceArtifactV3, SourceRevisionV2, NativeUtf8SpanProofV1],
            bool,
        ],
        terms: tuple[str, ...],
        transfer_waves: int = 1,
    ) -> tuple[tuple[StoredNativeSpanTerms, ...], bool]:
        """Nominate from published terms in the same authorized passage scope."""
        with self._database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            waves, complete = self._native_passage_waves(conn, keys, allow, transfer_waves)
            selected = [item for wave in waves for item in wave]
            matched_terms = match_native_span_terms(
                conn, space_id=self._space_id, terms=terms, candidates=[
                    (record.proof.span_id, span_term_binding(
                        key[0], record.revision.content_sha256, record.proof, record.body_size,
                    ))
                    for key, record in selected
                ],
            )
        rows = tuple(
            StoredNativeSpanTerms(
                record.revision.content_sha256, record.proof, record.epoch,
                record.body_size, matches,
            )
            for (_, record), matches in zip(selected, matched_terms, strict=True)
            if matches is not None
        )
        return rows, complete and len(rows) == len(selected)

    def _native_passage_waves(
        self,
        conn: Connection[Any],
        keys: tuple[tuple[str, str, str], ...],
        allow: Callable[
            [tuple[str, str, str], SourceArtifactV3, SourceRevisionV2, NativeUtf8SpanProofV1],
            bool,
        ],
        transfer_waves: int,
        *,
        reserve_transfer: NativeSpanTransferReservation | None = None,
    ) -> tuple[list[list[tuple[tuple[str, str, str], _NativeSpanRecord]]], bool]:
        if (
            type(transfer_waves) is not int
            or not 1 <= transfer_waves <= MAX_NATIVE_TEXT_PASSAGE_WAVES
        ):
            raise ValueError("invalid native passage transfer wave count")
        if len(keys) > MAX_NATIVE_TEXT_PASSAGE_BATCH_SPANS * transfer_waves:
            raise ValueError("native passage batch exceeds its span limit")
        records = self._read_native_span_records(
            keys, include_body=False, connection=conn, hash_stored_body=False,
        )
        waves = []
        selected = []
        source_bytes: dict[tuple[str, str], int] = {}
        total = 0
        complete = True
        for key, record in zip(keys, records, strict=True):
            if record is None:
                complete = False
                continue
            if not allow(key, record.artifact, record.revision, record.proof):
                continue
            proof = record.proof
            if proof.source_revision_id != key[1] or proof.end_byte > record.body_size:
                raise PersistenceIntegrityError("native span differs from its source")
            length = proof.end_byte - proof.start_byte
            pair = (key[0], key[1])
            per_source = source_bytes.get(pair, 0) + length
            if (
                length > MAX_NATIVE_TEXT_PASSAGE_BYTES
                or per_source >= record.body_size
            ):
                complete = False
                continue
            needs_wave = (
                len(selected) == MAX_NATIVE_TEXT_PASSAGE_BATCH_SPANS
                or total + length > MAX_NATIVE_TEXT_PASSAGE_BATCH_BYTES
            )
            if needs_wave and len(waves) + 1 == transfer_waves:
                complete = False
                continue
            if reserve_transfer is not None and not reserve_transfer(
                record.artifact, record.revision, proof, record.body_size,
            ):
                complete = False
                continue
            if needs_wave:
                waves.append(selected)
                selected = []
                total = 0
            source_bytes[pair] = per_source
            total += length
            selected.append((key, record))
        waves.append(selected)
        return waves, complete

    def _read_span_bytes(
        self,
        conn: Connection[Any],
        selected: Sequence[tuple[tuple[str, str, str], _NativeSpanRecord]],
        *,
        verify_body_digest: bool = False,
        reused: Mapping[str, bytes] | None = None,
    ) -> tuple[StoredNativeTextSpan, ...]:
        if not selected:
            return ()
        reused_bytes = reused if reused is not None else {}
        # Keep every source in the integrity query. A reused slot needs its
        # current stored-body digest, but PostgreSQL sends no source bytes.
        stored_body_digest = sql.SQL(
            "encode(sha256(a.body_bytes), 'hex')" if verify_body_digest else "NULL",
        )
        rows = conn.execute(
            sql.SQL("""
            WITH requested AS MATERIALIZED (
                SELECT * FROM unnest(%s::text[], %s::text[], %s::int[], %s::int[]) WITH ORDINALITY
                    AS pins(artifact_id, revision_id, start_byte, width, position)
            ), selected_sources AS MATERIALIZED (
                SELECT a.source_artifact_id, a.source_revision_id, a.body_bytes,
                       {} AS stored_body_sha256
                FROM dungeonmind.knowledge_native_source_admissions AS a
                JOIN (SELECT DISTINCT artifact_id, revision_id FROM requested) AS allowed
                  ON a.source_artifact_id = allowed.artifact_id
                 AND a.source_revision_id = allowed.revision_id
                WHERE a.space_id = %s AND a.source_authority_epoch <= %s
            )
            SELECT requested.position, substring(body_bytes FROM requested.start_byte + 1
                                                 FOR requested.width) AS span_bytes,
                   selected_sources.stored_body_sha256
            FROM requested
            JOIN selected_sources
              ON selected_sources.source_artifact_id = requested.artifact_id
             AND selected_sources.source_revision_id = requested.revision_id
            ORDER BY requested.position
            """).format(stored_body_digest),
            (
                [key[0] for key, _ in selected], [key[1] for key, _ in selected],
                [record.proof.start_byte for _, record in selected],
                [
                    0 if record.proof.evidence_ref_id in reused_bytes
                    else record.proof.end_byte - record.proof.start_byte
                    for _, record in selected
                ],
                self._space_id, self._epoch,
            ),
        ).fetchall()
        if [row["position"] for row in rows] != list(range(1, len(selected) + 1)):
            raise PersistenceIntegrityError("verified native source span group changed")
        if verify_body_digest and any(
            row["stored_body_sha256"] != record.revision.content_sha256
            for (_, record), row in zip(selected, rows, strict=True)
        ):
            raise PersistenceIntegrityError("native source body digest drift")
        return tuple(
            StoredNativeTextSpan(
                record.revision.content_sha256,
                reused_bytes.get(record.proof.evidence_ref_id, bytes(row["span_bytes"])),
                record.proof, record.epoch, record.body_size,
            )
            for (_, record), row in zip(selected, rows, strict=True)
        )

    def _read_additional_spans(
        self,
        conn: Connection[Any],
        pair: tuple[str, str],
        record: dict[str, Any],
        span_ids: set[str],
        *,
        narrow: bool = False,
        diagnose_missing: bool = True,
    ) -> dict[str, tuple[NativeUtf8SpanProofV1, int]]:
        keys = [jsonb([{"span_id": span_id}]) for span_id in sorted(span_ids)]
        scope = (self._space_id, *pair, self._epoch)
        matches: dict[str, tuple[NativeUtf8SpanProofV1, int]] = {}

        def add(proofs: Sequence[NativeUtf8SpanProofV1], epoch: int) -> None:
            for proof in proofs:
                if proof.span_id not in span_ids:
                    continue
                if proof.span_id in matches:
                    raise PersistenceIntegrityError("extension span identity collision")
                matches[proof.span_id] = (proof, epoch)

        if narrow:
            extension_rows = conn.execute(
                """
                SELECT * FROM dungeonmind.knowledge_native_source_extensions AS e
                WHERE space_id = %s AND source_artifact_id = %s
                  AND source_revision_id = %s AND source_authority_epoch <= %s
                  AND EXISTS (
                      SELECT 1 FROM unnest(%s::jsonb[]) AS requested(proof)
                      WHERE e.receipt_payload->'proofs' @> requested.proof
                  )
                """,
                (*scope, keys),
            ).fetchall()
            for row in extension_rows:
                receipt = _verify_extension_row(
                    conn, self._space_id, row, verified_root=record["receipt"],
                )
                add(receipt.proofs, receipt.source_authority_epoch)
        else:
            extension_rows = conn.execute(
                """
                SELECT * FROM dungeonmind.knowledge_native_source_extensions
                WHERE space_id = %s AND source_artifact_id = %s
                  AND source_revision_id = %s AND source_authority_epoch <= %s
                """,
                scope,
            ).fetchall()
            publications = _read_publication_receipts(
                conn, self._space_id, [row["extension_id"] for row in extension_rows],
            )
            for row in extension_rows:
                receipt = _verify_extension_row(
                    conn, self._space_id, row, verified_root=record["receipt"],
                    verified_publications=publications,
                )
                add(receipt.proofs, receipt.source_authority_epoch)

        publication_rows = conn.execute(
            """
            SELECT publication_id FROM dungeonmind.knowledge_native_source_publications
            WHERE space_id = %s AND source_revision_id = %s AND mode = 'new_intervals'
              AND source_authority_epoch_after <= %s
              AND EXISTS (
                  SELECT 1 FROM unnest(%s::jsonb[]) AS requested(proof)
                  WHERE receipt_payload->'proofs' @> requested.proof
              )
            """,
            (
                self._space_id, pair[1], self._epoch,
                keys,
            ),
        ).fetchall()
        for row in publication_rows:
            publication = _read_source_publication(conn, self._space_id, row["publication_id"])
            if publication is None:
                raise PersistenceIntegrityError("indexed source publication receipt missing")
            original_sha256 = canonical_sha256(record["receipt"].model_dump(mode="json"))
            if (
                (publication.source_artifact_id, publication.source_revision_id) != pair
                or original_sha256 != publication.original_admission_sha256
            ):
                raise PersistenceIntegrityError("composed proof source drift")
            add(publication.proofs, publication.source_authority_epoch_after)

        if narrow and diagnose_missing and span_ids - matches.keys():
            # A damaged receipt could hide a requested key from the SQL filter.
            # Check unselected legacy receipts before returning an unresolved span.
            remaining = conn.execute(
                """
                SELECT * FROM dungeonmind.knowledge_native_source_extensions
                WHERE space_id = %s AND source_artifact_id = %s
                  AND source_revision_id = %s AND source_authority_epoch <= %s
                  AND extension_id <> ALL(%s)
                """,
                (*scope, [row["extension_id"] for row in extension_rows]),
            ).fetchall()
            for row in remaining:
                receipt = _verify_extension_row(
                    conn, self._space_id, row, verified_root=record["receipt"],
                )
                add(receipt.proofs, receipt.source_authority_epoch)
        return matches

    def get_native_text_source(
        self, *, source_artifact_id: str, source_revision_id: str, span_id: str
    ) -> StoredNativeTextSource | None:
        with self._database.transaction() as conn:
            row = conn.execute(
                sql.SQL(
                    """
                    SELECT space_id, admission_id, command_sha256, source_authority_epoch,
                           source_artifact_id, source_revision_id, published_revision_id,
                           source_artifact, source_revision, origin, body_bytes, span_proofs,
                           receipt_payload, record_fingerprint
                    FROM {}.knowledge_native_source_admissions
                    WHERE space_id = %s AND source_artifact_id = %s
                      AND source_revision_id = %s AND source_authority_epoch <= %s
                    """
                ).format(sql.Identifier(SCHEMA)),
                (self._space_id, source_artifact_id, source_revision_id, self._epoch),
            ).fetchone()
            if row is None:
                return None
            admission_id = row["admission_id"]
            record = _verify_native_record(
                row,
                _read_native_span_rows(conn, self._space_id, admission_id),
                self._space_id,
                admission_id,
                include_body=True,
            )
            span = next((proof for proof in record["proofs"] if proof.span_id == span_id), None)
            proof_epoch = record["epoch"]
            if span is None:
                extra = self._read_additional_spans(
                    conn, (source_artifact_id, source_revision_id), record, {span_id}
                ).get(span_id)
                if extra is None:
                    return None
                span, proof_epoch = extra
            withdrawn = _withdrawn_sources(
                conn, self._space_id, (source_artifact_id,), self._epoch,
            )
            artifact = self._project_artifacts((record,), withdrawn)[
                (source_artifact_id, source_revision_id)
            ]
            return StoredNativeTextSource(
                source_artifact=artifact,
                source_revision=record["revision"],
                body_bytes=record["body"],
                span_proof=span,
                authority_epoch=proof_epoch,
            )
