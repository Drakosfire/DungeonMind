"""Publish evidence on one independently authorized, retained native text source."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.errors import KnowledgeStaleParentRevisionError
from ...application.vnext.native_source_access import open_admitted_native_text
from ...application.vnext.native_source_admission import _fail
from ...application.vnext.record_add import AddDependencies, AddLookup
from ...application.vnext.record_document import DocumentPassageIntent
from ...application.vnext.record_extension import RecordExtensionPlan, plan_record_extension
from ...application.vnext.record_extension_receipt import (
    GovernedExtensionProof,
    GovernedExtensionReceipt,
    RecordExtensionReceipt,
)
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...contracts.vnext.native_source import NativeSourceEvidenceExtensionV1
from ...contracts.vnext.publication import KnowledgePublicationReceiptV2
from ...domain.canonical import canonical_json, canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase, jsonb
from .record_add import RecordPreparation, _membership
from .record_admission import RecordAdmissionSelection, _verify_selection
from .record_append import (
    RecordAppend,
    RecordTransition,
    _header,
    _verify_transition,
    commit_record_append,
    read_record_append,
)
from .record_assertion import RecordAssertionProjection
from .record_converted_passage import _verified_passage
from .record_head import RecordHead, _registered_header
from .record_passage import _selected_passage
from .record_source_audit import _audit_extension
from .vnext_knowledge import _read_head
from .vnext_sources import (
    NativeSourceReadProjection,
    _reject_cross_format_admission,
    store_native_span_terms,
)


def _check_new(conn: Connection[Any], request: NativeSourceEvidenceExtensionV1, epoch: int) -> None:
    if epoch != request.expected_source_authority_epoch:
        _fail("extension_source_epoch_stale")
    # Overlaps are legal. Match exact pairs, including pre-conversion extensions
    # and governed publications, without loading other receipts into Python.
    pairs = [{"start_byte": s.start_byte, "end_byte": s.end_byte} for s in request.spans]
    source = (request.space_id, request.source_revision_id)
    conflict = conn.execute(
        """SELECT 1 FROM jsonb_array_elements(%s::jsonb) AS wanted(pair)
           WHERE EXISTS (
               SELECT 1 FROM dungeonmind.knowledge_native_source_spans
               WHERE space_id=%s AND admission_id=%s AND proof @> wanted.pair
           ) OR EXISTS (
               SELECT 1 FROM dungeonmind.knowledge_native_source_extensions
               WHERE space_id=%s AND source_revision_id=%s
                 AND receipt_payload->'proofs' @> jsonb_build_array(wanted.pair)
           ) OR EXISTS (
               SELECT 1 FROM dungeonmind.knowledge_native_source_publications
               WHERE space_id=%s AND source_revision_id=%s
                 AND receipt_payload->'proofs' @> jsonb_build_array(wanted.pair)
           ) LIMIT 1""",
        (jsonb(pairs), request.space_id, request.original_admission_id, *source, *source),
    ).fetchone()
    if conflict:
        _fail("extension_interval_already_registered")


def _store_extension(
    conn: Connection[Any],
    plan: RecordExtensionPlan,
    body: bytes,
    publication: KnowledgePublicationReceiptV2,
) -> None:
    proof = plan.proof
    changed = conn.execute(
        """UPDATE dungeonmind.knowledge_native_source_authority SET epoch=epoch+1
           WHERE singleton_id=1 AND epoch=%s RETURNING epoch""",
        (plan.request.expected_source_authority_epoch,),
    ).fetchone()
    if changed is None or changed["epoch"] != proof.source_authority_epoch:
        raise PersistenceIntegrityError("extension source authority changed")
    model = (
        GovernedExtensionReceipt
        if isinstance(proof, GovernedExtensionProof)
        else RecordExtensionReceipt
    )
    value = model(
        schema_version="dm_native_source_evidence_extension_receipt_v2",
        **proof.model_dump(),
        publication_receipt=publication,
    )
    payload = value.model_dump(mode="json")
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_native_source_extensions
           (space_id, extension_id, original_admission_id, source_artifact_id,
            source_revision_id, source_authority_epoch, receipt_payload, record_fingerprint)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            proof.space_id,
            proof.extension_id,
            proof.original_admission_id,
            proof.source_artifact_id,
            proof.source_revision_id,
            proof.source_authority_epoch,
            jsonb(payload),
            canonical_sha256(payload),
        ),
    )
    store_native_span_terms(
        conn,
        space_id=proof.space_id,
        admission_id=proof.original_admission_id,
        artifact_id=proof.source_artifact_id,
        content_sha256=proof.body_sha256,
        body=body,
        proofs=proof.proofs,
    )


def _read_extension(
    conn: Connection[Any],
    intent: RecordPublicationIntent,
    transition: RecordTransition,
) -> RecordExtensionReceipt | None:
    row = conn.execute(
        """SELECT * FROM dungeonmind.knowledge_native_source_extensions
           WHERE space_id=%s AND extension_id=%s""",
        (intent.space_id, intent.publication_id),
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError("missing record extension receipt")
    _, step = _header(conn, intent.space_id, transition.revision.revision_id)
    return _audit_extension(conn, intent, transition, step, row)


@dataclass(frozen=True, slots=True)
class RecordExtensionCommand:
    """Authorize the original evidence, source visibility and exact edit on each call."""

    request: NativeSourceEvidenceExtensionV1
    evidence_ref_id: str
    project: Callable[[RecordHead], RecordAssertionProjection]
    source_projection: NativeSourceReadProjection
    authorize: Callable[[Connection[Any], NativeSourceEvidenceExtensionV1, str], bool]

    def _resolve(
        self,
        conn: Connection[Any],
        request: NativeSourceEvidenceExtensionV1,
        intent: RecordPublicationIntent | None = None,
    ) -> tuple[RecordExtensionPlan, bytes, int]:
        if self.authorize(conn, request.model_copy(deep=True), self.evidence_ref_id) is not True:
            raise PermissionError("source extension denied")
        space, original = request.space_id, request.original_admission_id
        _reject_cross_format_admission(
            conn, space, original, other_table="knowledge_native_pdf_sources"
        )
        result = _selected_passage(
            conn,
            space,
            request.expected_parent_revision_id,
            self.evidence_ref_id,
            self.project,
            self.source_projection,
        )
        if result is None:
            raise PersistenceIntegrityError("extension requires record storage")
        selected, projection = result
        opened = open_admitted_native_text(selected.access, self.evidence_ref_id)
        if (
            opened.status != "available"
            or opened.body_text is None
            or opened.source_artifact_id != request.source_artifact_id
            or opened.source_revision_id != request.source_revision_id
            or opened.body_sha256 != request.expected_body_sha256
        ):
            raise PermissionError("extension source unavailable")
        pin = RecordAdmissionSelection(
            space,
            request.expected_parent_revision_id,
            selected.head.source_epoch,
            original,
            self.evidence_ref_id,
            request.source_artifact_id,
            request.source_revision_id,
            request.expected_body_sha256,
        )
        verified = _verify_selection(conn, pin)
        root = _verified_passage(conn, pin).receipt if verified is None else verified.receipt
        parent, step = _header(conn, space, pin.revision_id)
        body = opened.body_text.encode("utf-8")
        # Reconstruct the historical command first. Its own committed intervals
        # and epoch advance must never invalidate an exact retry.
        plan = plan_record_extension(
            parent=parent,
            request=request,
            root=root,
            body=body,
            source_epoch=request.expected_source_authority_epoch,
            registered_intervals=set(),
            domain_contract=projection.domain_contract,
            semantic_profile=projection.semantic_profile,
            read=lambda lookup: _membership(conn, lookup, step),
        )
        if (
            intent is not None
            and RecordPublicationIntent.from_plan(request.extension_id, plan.revision) != intent
        ):
            raise PersistenceIntegrityError("extension differs from prepared intent")
        return plan, body, selected.head.source_epoch

    def preview(
        self,
        database: PostgresDatabase,
        *,
        entity_ids: frozenset[str],
        authorize: Callable[[Connection[Any], AddLookup], bool],
    ) -> RecordPreparation:
        """Check a proposed passage and its endpoints without admitting the passage."""
        request = self.request.model_copy(deep=True)
        if type(request) is not NativeSourceEvidenceExtensionV1:
            raise ValueError("preview requires an evidence-only extension")
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            plan, _, epoch = self._resolve(conn, request)
            parent, _ = _registered_header(
                conn, request.space_id, request.expected_parent_revision_id
            )
            _check_new(conn, request, epoch)
            hashes = {
                e.evidence_ref_id: canonical_sha256(e.model_dump(mode="json"))
                for e in plan.parts.evidence
            }
            lookup = AddLookup(
                request.space_id,
                parent.revision_id,
                frozenset(entity_ids),
                frozenset(),
                frozenset(hashes),
            )
            if authorize(conn, lookup) is not True:
                raise PermissionError("relationship preview denied")
            matched = _membership(conn, lookup, None)
            return RecordPreparation(
                parent,
                DocumentPassageIntent(
                    request.space_id,
                    parent.revision_id,
                    canonical_sha256(parent.model_dump(mode="json")),
                    request.original_admission_id,
                    plan.proof.original_admission_sha256,
                    epoch,
                    canonical_sha256(hashes),
                ),
                AddDependencies(
                    lookup, matched.entity_ids, matched.assertion_ids, plan.parts.evidence
                ),
            )

    def prepare(self, database: PostgresDatabase) -> RecordPublicationIntent:
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            plan, _, epoch = self._resolve(conn, self.request.model_copy(deep=True))
            intent = RecordPublicationIntent.from_plan(plan.request.extension_id, plan.revision)
            previous = _verify_transition(conn, intent)
            if previous is None:
                head = _read_head(conn, intent.space_id)
                parent = plan.request.expected_parent_revision_id
                if head is None or head.head_revision_id != parent:
                    raise KnowledgeStaleParentRevisionError(
                        space_id=intent.space_id,
                        expected_parent_revision_id=parent,
                        actual_head_revision_id=head.head_revision_id if head else None,
                    )
                _check_new(conn, plan.request, epoch)
            else:
                _read_extension(conn, intent, previous)
            return intent

    def dispatch(self, database: PostgresDatabase, intent: RecordPublicationIntent) -> None:
        request = self.request.model_copy(deep=True)
        resolved: tuple[RecordExtensionPlan, bytes, int]

        def check(conn: Connection[Any]) -> None:
            nonlocal resolved
            resolved = self._resolve(conn, request, intent)

        def append(
            conn: Connection[Any], _parent: KnowledgeRevision | RecordRevision
        ) -> RecordAppend:
            plan, body, epoch = resolved
            _check_new(conn, plan.request, epoch)
            rows = tuple(
                ("evidence", item.evidence_ref_id, canonical_json(item.model_dump(mode="json")))
                for item in plan.parts.evidence
            )
            return RecordAppend(
                plan.revision,
                rows + plan.graph_rows,
                lambda c, r: _store_extension(c, plan, body, r),
            )

        commit_record_append(
            database,
            intent=intent,
            check_access=check,
            expected_parent_revision_id=request.expected_parent_revision_id,
            plan_locked=append,
        )

    def read(
        self, database: PostgresDatabase, intent: RecordPublicationIntent
    ) -> RecordExtensionReceipt | None:
        request = self.request.model_copy(deep=True)

        def check(conn: Connection[Any]) -> None:
            self._resolve(conn, request, intent)

        return read_record_append(
            database,
            intent=intent,
            check_access=check,
            verify_companion=lambda conn, transition: _read_extension(conn, intent, transition),
        )
