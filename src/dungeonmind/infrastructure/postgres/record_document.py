"""Authorize a set of existing passages, preserving each publication's original proof."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from typing import Any

from psycopg import Connection

from ...application.vnext.errors import KnowledgeStaleParentRevisionError
from ...application.vnext.native_source_admission import allocate_native_source_id
from ...application.vnext.record_document import DocumentPassageIntent
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...contracts.vnext.native_source import (
    MAX_NATIVE_TEXT_SPANS,
    NativeSourceAdmissionReceiptV1,
    NativeSourceAdmissionReceiptV2,
)
from ...contracts.vnext.source import EvidenceRefV3
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_admission import RecordAdmissionSelection, _VerifiedAdmission, _verify_selection
from .record_append import _header
from .record_converted_passage import (
    ConvertedExtensionSelection,
    ConvertedPassage,
    _verified_passage,
    _verified_passages,
)
from .record_extension_passage import RecordExtensionLookup, _verified_extension_passage
from .record_head import RecordHead, _record_metadata, _retained_header
from .vnext_sources import (
    _read_native_record,
    _read_source_publication,
    _reject_cross_format_admission,
)

_Check = Callable[[Connection[Any], RecordAdmissionSelection, frozenset[str]], bool]
_Receipt = NativeSourceAdmissionReceiptV1 | NativeSourceAdmissionReceiptV2


@dataclass(frozen=True, slots=True)
class RecordDocumentUse:
    """Authorize each admission with only its own evidence, at a shared parent.

    evidence_ref_ids is the exact union. Companions partition it, leaving
    at least one passage for selection. The host must approve the complete
    edit as well as each individual (selection, evidence) pair.
    """

    selection: RecordAdmissionSelection
    evidence_ref_ids: frozenset[str]
    authorize: _Check
    authorize_recovery: _Check | None = None
    companions: tuple[tuple[RecordAdmissionSelection, frozenset[str]], ...] = ()

    def prepare(self, database: PostgresDatabase) -> DocumentPassageIntent:
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return self._verify(conn, require_head=True)

    def _verify(
        self,
        conn: Connection[Any],
        withdrawn: _Receipt | None = None,
        *,
        publication_id: str | None = None,
        require_head: bool = False,
    ) -> DocumentPassageIntent:
        if type(self.companions) is not tuple:
            raise PermissionError("invalid document partition")
        if not self.companions:
            return self._document(conn, withdrawn, publication_id, require_head)[0]
        # Recovery from a single withdrawn receipt cannot prove a document set.
        if withdrawn is not None:
            raise PermissionError("incomplete document set recovery")
        primary = self._primary_keys()
        hashes: dict[str, str] = {}
        admissions = {}
        first = None
        for pin, keys in ((self.selection, primary), *self.companions):
            part = replace(self, selection=pin, evidence_ref_ids=keys, companions=())
            proof, selected = part._document(conn, None, publication_id, require_head)
            if first is None:
                first = proof
            elif proof.parent_envelope_sha256 != first.parent_envelope_sha256:
                raise PersistenceIntegrityError("document parents differ")
            if selected.keys() != keys:
                raise PersistenceIntegrityError("document evidence differs from selection")
            admissions[proof.admission_id] = (proof.admission_sha256, proof.evidence_sha256)
            hashes.update(selected)
        assert first is not None
        return replace(
            first,
            admission_sha256=canonical_sha256(admissions),
            evidence_sha256=canonical_sha256(hashes),
        )

    def _primary_keys(self) -> frozenset[str]:
        root, remaining = self.selection, self.evidence_ref_ids
        if (
            type(root) is not RecordAdmissionSelection
            or type(remaining) is not frozenset
            or not len(self.companions) < len(remaining) <= MAX_NATIVE_TEXT_SPANS
        ):
            raise PermissionError("invalid document partition")
        admissions = {root.admission_id}
        artifacts = {root.source_artifact_id}
        for pair in self.companions:
            if type(pair) is not tuple or len(pair) != 2:
                raise PermissionError("invalid document pair")
            pin, keys = pair
            if (
                type(pin) is not RecordAdmissionSelection
                or pin.space_id != root.space_id
                or pin.revision_id != root.revision_id
                or pin.source_epoch != root.source_epoch
                or pin.admission_id in admissions
                or pin.source_artifact_id in artifacts
                or type(keys) is not frozenset
                or not keys
                or not keys < remaining
            ):
                raise PermissionError("invalid companion document")
            admissions.add(pin.admission_id)
            artifacts.add(pin.source_artifact_id)
            remaining = remaining - keys
        return remaining

    def _document(
        self,
        conn: Connection[Any],
        withdrawn: _Receipt | None,
        publication_id: str | None,
        require_head: bool,
    ) -> tuple[DocumentPassageIntent, dict[str, str]]:
        pin, keys = self.selection, self.evidence_ref_ids
        check = self.authorize if withdrawn is None else self.authorize_recovery
        if (
            type(pin) is not RecordAdmissionSelection
            or type(pin.source_epoch) is not int
            or pin.source_epoch < 1
            or type(keys) is not frozenset
            or not 0 < len(keys) <= MAX_NATIVE_TEXT_SPANS
            or check is None
            or check(conn, pin, keys) is not True
        ):
            raise PermissionError("document passage selection denied")
        _reject_cross_format_admission(
            conn, pin.space_id, pin.admission_id, other_table="knowledge_native_pdf_sources"
        )
        selected = _retained_header(conn, pin.space_id, pin.revision_id)
        if selected is None:
            raise PersistenceIntegrityError("converted passage requires record storage")
        parent, event, current_id = selected
        metadata = _record_metadata(conn, parent)
        retained_context = (event, metadata)
        # A later source save may overtake a lost acknowledgement. Only a
        # publication already present at this parent can take this path.
        if publication_id is not None:
            # Existence only. RecordAddCommand checks the exact transition
            # and result before reporting a save or accepting a replay.
            saved = conn.execute(
                """SELECT 1 FROM dungeonmind.knowledge_publication_receipts
                   WHERE space_id=%s AND publication_id=%s AND expected_parent_revision_id=%s
                     AND schema_version='dm_knowledge_publication_receipt_v2'""",
                (pin.space_id, publication_id, pin.revision_id),
            ).fetchone()
            if saved is not None:
                if metadata.source_epoch < pin.source_epoch:
                    raise PermissionError("invalid document replay epoch")
                pin = replace(pin, source_epoch=metadata.source_epoch)
        old = withdrawn if isinstance(withdrawn, NativeSourceAdmissionReceiptV1) else None
        new = withdrawn if isinstance(withdrawn, NativeSourceAdmissionReceiptV2) else None
        verified = (
            None
            if old
            else _verify_selection(
                conn, pin, withdrawn_receipt=new, retained_context=retained_context
            )
        )
        if verified is None:
            original = _verified_passages(
                conn,
                pin,
                withdrawn_receipt=old,
                selected_original_ids=keys,
                retained_context=(parent, event, metadata),
            )
            root = original[pin.evidence_ref_id].receipt
            hashes = {
                key: passage.intent.evidence_sha256
                for key, passage in original.items()
                if key in keys
            }
        else:
            root = verified.receipt
            root_ids = {binding.evidence_ref_id for binding in root.bindings}
            hashes = {
                key: verified.transition.opened["evidence", key][1] for key in keys & root_ids
            }
        if withdrawn is not None and root != withdrawn:
            raise PersistenceIntegrityError("document journal differs from admission")
        hashes.update(
            _extension_hashes(
                conn,
                pin,
                keys.difference(hashes),
                root,
                withdrawn,
                verified_root=verified,
                retained_context=retained_context,
            )
        )
        intent = DocumentPassageIntent(
            pin.space_id,
            pin.revision_id,
            canonical_sha256(parent.model_dump(mode="json")),
            pin.admission_id,
            canonical_sha256(root.model_dump(mode="json")),
            self.selection.source_epoch,
            canonical_sha256(hashes),
        )
        # Reject a stale preparation after checking its source, using the head
        # verified on the same read snapshot as the selected document revision.
        if require_head and current_id != pin.revision_id:
            raise KnowledgeStaleParentRevisionError(
                space_id=pin.space_id,
                expected_parent_revision_id=pin.revision_id,
                actual_head_revision_id=current_id,
            )
        return intent, hashes


def _extension_hashes(
    conn: Connection[Any],
    pin: RecordAdmissionSelection,
    keys: frozenset[str],
    root: _Receipt,
    withdrawn: _Receipt | None,
    *,
    verified_root: _VerifiedAdmission | None,
    retained_context: tuple[int, RecordHead],
) -> dict[str, str]:
    if not keys:
        return {}
    # The indexed lookups locate candidates. Each selected key must have one
    # unambiguous introduction, including across the historical proof formats.
    rows = conn.execute(
        """SELECT selected.key, candidate.*
           FROM unnest(%s::text[]) AS selected(key)
           CROSS JOIN LATERAL (
               SELECT e.extension_id, p.schema_version, false AS governed
               FROM dungeonmind.knowledge_native_source_extensions e
               JOIN dungeonmind.knowledge_publication_receipts p
                 ON p.space_id=e.space_id AND p.publication_id=e.extension_id
               WHERE e.space_id=%s AND e.original_admission_id=%s AND e.source_revision_id=%s
                 AND e.receipt_payload->'proofs' @>
                     jsonb_build_array(jsonb_build_object('evidence_ref_id', selected.key))
               UNION ALL
               SELECT publication_id, NULL, true
               FROM dungeonmind.knowledge_native_source_publications
               WHERE space_id=%s AND original_admission_id=%s AND source_revision_id=%s
                 AND mode='new_intervals' AND receipt_payload->'proofs' @>
                     jsonb_build_array(jsonb_build_object('evidence_ref_id', selected.key))
           ) candidate""",
        (sorted(keys), *((pin.space_id, pin.admission_id, pin.source_revision_id) * 2)),
    ).fetchall()
    if len(rows) != len(keys) or {row["key"] for row in rows} != keys:
        raise PersistenceIntegrityError("missing or ambiguous document extension")

    grouped: dict[tuple[str, str | None, bool], set[str]] = {}
    for row in rows:
        identity = (row["extension_id"], row["schema_version"], row["governed"])
        grouped.setdefault(identity, set()).add(row["key"])

    hashes = {}
    for (extension, schema_version, governed), refs in grouped.items():
        if governed:
            for key in refs:
                hashes[key] = _governed_hash(conn, pin, key, extension, root)
            continue
        if schema_version == "dm_knowledge_publication_receipt_v1":
            if not isinstance(root, NativeSourceAdmissionReceiptV1):
                raise PersistenceIntegrityError("converted extension requires original admission")
            for key in refs:
                selected = ConvertedExtensionSelection(
                    **asdict(replace(pin, evidence_ref_id=key)), extension_id=extension
                )
                result = _verified_passage(
                    conn, selected, withdrawn_receipt=root if withdrawn else None
                )
                hashes[key] = result.intent.evidence_sha256
            continue

        key = min(refs)
        lookup = RecordExtensionLookup(
            pin.space_id,
            pin.revision_id,
            pin.source_epoch,
            extension,
            key,
            pin.source_artifact_id,
            pin.source_revision_id,
            pin.body_sha256,
        )
        saved = _verified_extension_passage(
            conn,
            lookup,
            withdrawn_receipt=withdrawn,
            verified_root=verified_root,
            additional_evidence_ref_ids=frozenset(refs - {key}),
            retained_context=retained_context,
        )
        if (
            isinstance(saved, ConvertedPassage)
            or saved.receipt != root
            or (saved.extension is None) != (withdrawn is not None)
        ):
            raise PersistenceIntegrityError("extension differs from document")
        for ref in refs:
            hashes[ref] = saved.transition.opened["evidence", ref][1]
    return hashes


def _governed_hash(
    conn: Connection[Any], pin: RecordAdmissionSelection, key: str, operation: str, root: _Receipt
) -> str:
    """A converted combined publication introduced a passage alongside its claims."""
    space = pin.space_id
    receipt = _read_source_publication(conn, space, operation)
    if (
        receipt is None
        or not isinstance(root, NativeSourceAdmissionReceiptV1)
        or receipt.original_admission_sha256 != canonical_sha256(root.model_dump(mode="json"))
        or receipt.source_artifact_id != pin.source_artifact_id
        or receipt.source_revision_id != pin.source_revision_id
        or receipt.source_authority_epoch_before < root.source_authority_epoch
        or receipt.source_authority_epoch_after > pin.source_epoch
    ):
        raise PersistenceIntegrityError("governed passage differs from original admission")
    pub = receipt.publication_receipt
    child, start = _header(conn, space, pub.published_revision_id)
    _, original = _header(conn, space, root.published_revision_id)
    _, at = _header(conn, space, pin.revision_id)
    if (
        not isinstance(child, KnowledgeRevision)
        or not original < start <= at
        or child.graph_payload_sha256 != pub.graph_payload_sha256
        or child.parent_revision_id != pub.expected_parent_revision_id
        or operation not in child.operation_ids
    ):
        raise PersistenceIntegrityError("governed passage outside selected history")
    row = conn.execute(
        """SELECT body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='evidence' AND record_id=%s AND start_at=%s
             AND (end_at IS NULL OR end_at>%s)""",
        (space, key, start, at),
    ).fetchone()
    stored = _read_native_record(conn, space, pin.admission_id, include_body=True)
    if row is None or stored is None:
        raise PersistenceIntegrityError("missing governed passage")
    try:
        ref = EvidenceRefV3.model_validate(row["body"])
        (proof,) = [p for p in receipt.proofs if p.evidence_ref_id == key]
        (binding,) = [b for b in receipt.bindings if b.evidence_ref_id == key]
        body = stored["body"]
        raw = body[proof.start_byte : proof.end_byte]
        raw.decode("utf-8")
        if (
            proof.end_byte > len(body)
            or sha256(raw).hexdigest() != proof.slice_sha256
            or ref.source_artifact_id != pin.source_artifact_id
            or ref.source_revision_id != pin.source_revision_id
            or ref.evidence_ref_id != key
            or ref.source_span_ref_id != proof.span_id
            or any(
                allocate_native_source_id(
                    space_id=space,
                    admission_id=operation,
                    identity_kind=kind,
                    client_ref=binding.client_ref,
                )
                != value
                for kind, value in (("span", proof.span_id), ("evidence", key))
            )
        ):
            raise ValueError("governed proof differs")
        return canonical_sha256(ref.model_dump(mode="json"))
    except (TypeError, ValueError) as exc:
        raise PersistenceIntegrityError("invalid governed evidence") from exc
