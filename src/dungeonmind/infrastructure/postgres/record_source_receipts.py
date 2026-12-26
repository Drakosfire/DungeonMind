"""Historical source receipts for host reconciliation, never source read grants."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeSourceAdmissionReceiptV2,
)
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_source_audit import audit_record_publication
from .vnext_sources import (
    _check_view_publications,
    _read_native_receipt,
    _verified_native_metadata,
)

SourceReceipt = NativeSourceAdmissionReceiptV1 | NativeSourceAdmissionReceiptV2


def read_source_receipt(
    database: PostgresDatabase,
    *,
    space_id: str,
    admission_id: str,
    authorize: Callable[[Connection[Any], str, str], bool],
) -> SourceReceipt | None:
    """Check the original publication, including after withdrawal or a lost reply.

    Match the returned proof to the host's own request before settling. Verify
    current access independently before using any source, span or binding.
    """
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, space_id, admission_id) is not True:
            raise PermissionError("source receipt lookup denied")
        row = conn.execute(
            """SELECT schema_version, published_revision_id, receipt_payload
               FROM dungeonmind.knowledge_native_source_admissions
               WHERE space_id=%s AND admission_id=%s""",
            (space_id, admission_id),
        ).fetchone()
        if row is None:
            if conn.execute(
                """SELECT 1 FROM dungeonmind.knowledge_publication_receipts
                   WHERE space_id=%s AND publication_id=%s""",
                (space_id, admission_id),
            ).fetchone():
                raise PersistenceIntegrityError("publication lacks a source companion")
            return None
        if row["schema_version"] == "dm_native_source_admission_receipt_v1":
            return _read_native_receipt(conn, space_id, admission_id)
        if row["schema_version"] != "dm_native_source_admission_receipt_v2" or not (
            audit_record_publication(conn, space_id, admission_id, row["published_revision_id"])
        ):
            raise PersistenceIntegrityError("invalid source receipt transition")
        return NativeSourceAdmissionReceiptV2.model_validate(row["receipt_payload"])


@dataclass(frozen=True, slots=True)
class SourceOriginPage:
    space_id: str
    namespace: str
    object_id: str
    through_epoch: int
    after_epoch: int = 0
    limit: int = 100


def read_origin_receipts(
    database: PostgresDatabase,
    *,
    page: SourceOriginPage,
    authorize: Callable[[Connection[Any], SourceOriginPage], bool],
) -> tuple[SourceReceipt, ...]:
    """List historical metadata for document reconciliation without loading bodies."""
    if (
        not page.namespace.strip()
        or not page.object_id.strip()
        or not 0 <= page.after_epoch <= page.through_epoch
        or not 1 <= page.limit <= 100
    ):
        raise ValueError("invalid source origin page")
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, page) is not True:
            raise PermissionError("source origin lookup denied")
        rows = conn.execute(
            """SELECT space_id, admission_id, command_sha256, source_authority_epoch,
                      source_artifact_id, source_revision_id, published_revision_id,
                      source_artifact, source_revision, origin, span_proofs,
                      schema_version AS view_schema, receipt_payload, record_fingerprint
               FROM dungeonmind.knowledge_native_source_admissions
               WHERE space_id=%s AND source_authority_epoch > %s
                 AND source_authority_epoch <= %s
                 AND origin ->> 'namespace' = %s AND origin ->> 'object_id' = %s
               ORDER BY source_authority_epoch LIMIT %s""",
            (
                page.space_id,
                page.after_epoch,
                page.through_epoch,
                page.namespace,
                page.object_id,
                page.limit,
            ),
        ).fetchall()
        records = tuple(_verified_native_metadata(conn, page.space_id, rows))
        _check_view_publications(conn, page.space_id, records)
        return tuple(record["receipt"] for record in records)
