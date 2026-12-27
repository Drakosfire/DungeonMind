"""Bind reviewed PDF regions and optional text admissions to one dependent edit."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any

from psycopg import Connection

from ...application.vnext.record_document import PdfPassageIntent
from ...contracts.vnext.native_source import MAX_NATIVE_TEXT_SPANS
from ...contracts.vnext.pdf_region import NativePdfRegionV1
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_admission import RecordAdmissionSelection, _verify_selection
from .record_converted_passage import _verified_passage
from .record_head import _registered_header, _retained_metadata
from .record_pdf_region import _bind
from .vnext_sources import _reject_cross_format_admission


@dataclass(frozen=True, slots=True)
class PdfSupportSelection:
    space_id: str
    revision_id: str
    source_epoch: int
    locators: tuple[str, ...]
    passages: tuple[RecordAdmissionSelection, ...] = ()


@dataclass(frozen=True, slots=True)
class RecordPdfUse:
    """The host separately approves the exact region locators and text identities."""

    selection: PdfSupportSelection
    authorize: Callable[[Connection[Any], PdfSupportSelection], bool]

    def prepare(self, database: PostgresDatabase) -> PdfPassageIntent:
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            intent = self._verify(conn)
            _registered_header(conn, intent.space_id, intent.parent_revision_id)
            return intent

    def _verify(
        self, conn: Connection[Any], *, publication_id: str | None = None
    ) -> PdfPassageIntent:
        pin = self.selection
        if (
            type(pin) is not PdfSupportSelection
            or type(pin.source_epoch) is not int
            or pin.source_epoch < 1
            or type(pin.locators) is not tuple
            or type(pin.passages) is not tuple
            or not pin.locators
            or len(pin.locators) + len(pin.passages) > MAX_NATIVE_TEXT_SPANS
            or self.authorize(conn, pin) is not True
        ):
            raise PermissionError("PDF support denied")
        space, rid = pin.space_id, pin.revision_id
        metadata = _retained_metadata(conn, space, rid)
        if metadata is None:
            raise PersistenceIntegrityError("PDF support requires record storage")
        parent, step, head = metadata
        # Only a previously saved operation can outlive its reviewed epoch.
        if pin.source_epoch != head.source_epoch and (
            pin.source_epoch > head.source_epoch
            or publication_id is None
            or not conn.execute(
                """SELECT 1 FROM dungeonmind.knowledge_publication_receipts
                   WHERE space_id=%s AND publication_id=%s AND expected_parent_revision_id=%s
                     AND schema_version='dm_knowledge_publication_receipt_v2'""",
                (space, publication_id, rid),
            ).fetchone()
        ):
            raise PermissionError("PDF support authority changed")

        hashes: dict[str, str] = {}
        for locator in pin.locators:
            region = NativePdfRegionV1.model_validate_json(locator)
            evidence = _bind(conn, space, region)
            if evidence.source_locator != locator:
                raise PersistenceIntegrityError("PDF locator differs from approved region")
            hashes[evidence.evidence_ref_id] = canonical_sha256(evidence.model_dump(mode="json"))

        rows = conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='evidence' AND record_id=ANY(%s::text[])
                 AND int8range(start_at,end_at,'[)') @> %s::bigint""",
            (space, sorted(hashes), step),
        )
        if hashes != {r["record_id"]: canonical_sha256(r["body"]) for r in rows}:
            raise PersistenceIntegrityError("unregistered or changed PDF region")

        receipts = {}
        for passage in pin.passages:
            if (
                type(passage) is not RecordAdmissionSelection
                or passage.space_id != space
                or passage.revision_id != rid
                or type(passage.source_epoch) is not int
                or passage.source_epoch != pin.source_epoch
            ):
                raise PermissionError("PDF companion text belongs to another review")
            _reject_cross_format_admission(
                conn, space, passage.admission_id, other_table="knowledge_native_pdf_sources"
            )
            current = replace(passage, source_epoch=head.source_epoch)
            key = passage.evidence_ref_id
            verified = _verify_selection(conn, current)
            if verified is None:
                converted = _verified_passage(conn, current)
                hashes[key] = converted.intent.evidence_sha256
                receipt = converted.receipt.model_dump(mode="json")
            else:
                hashes[key] = verified.transition.opened["evidence", key][1]
                receipt = verified.receipt.model_dump(mode="json")
            receipts[key] = canonical_sha256(receipt)
        if len(hashes) != len(pin.locators) + len(pin.passages):
            raise PersistenceIntegrityError("duplicate PDF support")
        return PdfPassageIntent(
            space,
            rid,
            canonical_sha256(parent.model_dump(mode="json")),
            canonical_sha256({"selection": asdict(pin), "receipts": receipts}),
            pin.source_epoch,
            canonical_sha256(hashes),
        )
