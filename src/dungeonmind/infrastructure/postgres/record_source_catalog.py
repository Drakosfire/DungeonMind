"""Source discovery on retained record versions without constructing a Graph."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, cast

from psycopg import Connection

from dungeonmind.application.vnext.builder import _parse_evidence
from dungeonmind.application.vnext.frozen_json import FrozenDict
from dungeonmind.application.vnext.native_source_access import (
    NativeTextSourceAccessContext,
    _AdmittedSupportMembership,
    _eligible_evidence,
    _metadata_allowed,
    _open_source_context,
    _RecordSourceIdentity,
    _RecordSourceMembership,
    _verified_source_domain,
)
from dungeonmind.application.vnext.records import ParsedEvidenceRef
from dungeonmind.contracts.semantic_profile import SemanticProfileRef
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, DomainContractRef
from dungeonmind.contracts.vnext.native_source import NativeUtf8SpanProofV1
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import _ScopedReadTransactions
from .record_head import _retained_metadata
from .record_neighborhood import _read_snapshot
from .record_source_release import _source_epoch_current_on_snapshot
from .vnext_sources import (
    PostgresNativeSourceEvidenceRepository,
    _NativeSpanRecord,
    _PostgresNativeTextSourceView,
)


@dataclass(frozen=True, slots=True)
class RecordEvidenceExcerpt:
    text: str
    role: str
    source_artifact_id: str
    body_sha256: str
    proof: NativeUtf8SpanProofV1
    source_authority_epoch: int

    @property
    def byte_count(self) -> int:
        return self.proof.end_byte - self.proof.start_byte


class RecordEvidenceExcerptLimitError(ValueError):
    """Selected record excerpts exceed the request's byte allowance."""


def open_record_source_catalog_if_active(
    repository: PostgresNativeSourceEvidenceRepository,
    *,
    space_id: str,
    revision_id: str,
    authorize: Callable[[Connection[Any], str, str], bool],
    domain_contract: (
        DomainContractDescriptor
        | Callable[[DomainContractRef, SemanticProfileRef], DomainContractDescriptor]
    ),
    audience_labels: Sequence[str] = (),
    evidence_ref_ids: Sequence[str] | None = None,
    source_revision: tuple[str | None, str] | None = None,
) -> NativeTextSourceAccessContext[_RecordSourceMembership] | None:
    """Authorize retained evidence, including evidence without an assertion.

    Optional evidence IDs or a source revision restrict membership before
    decoding. Supply an artifact ID when it is part of the selector. Only
    retained snapshots delegate. Normal readers still verify visibility,
    withdrawal, source origin and bytes.
    """
    with _read_snapshot(repository._database) as conn:
        if authorize(conn, space_id, revision_id) is not True:
            raise PermissionError("record source catalog access denied")
        selected = _retained_metadata(conn, space_id, revision_id)
        if selected is None:
            return None
        revision, event, head = selected
        domain = _verified_source_domain(revision, domain_contract)
        identity = _RecordSourceIdentity(
            space_id, revision_id, head.graph_schema, head.domain_contract_ref,
            head.semantic_profile_ref,
        )
        evidence = _read_catalog_evidence(
            conn, space_id, event, evidence_ref_ids, source_revision=source_revision,
        )

    def revalidate(owner: object, epoch: int) -> None:
        if owner is not repository:
            raise PermissionError("record source catalog repository changed")
        with _read_snapshot(repository._database) as conn:
            if authorize(conn, space_id, revision_id) is not True:
                raise PermissionError("record source catalog access denied")
            current = _retained_metadata(conn, space_id, revision_id)
            if current is None or current[1] != event:
                raise PermissionError("record source catalog authority changed")
            # The view stays pinned. Only prove intervening changes belonged
            # to other Worlds on this same authorized snapshot.
            current_epoch = current[2].source_epoch
            if current_epoch != epoch and (
                current_epoch < epoch or not _source_epoch_current_on_snapshot(
                    conn, space_id=space_id, acquired_epoch=epoch,
                )
            ):
                raise PermissionError("record source catalog authority changed")

    membership = _RecordSourceMembership(identity, revalidate, evidence)
    access = _open_source_context(
        repository, space_id, revision_id, membership, domain, audience_labels
    )
    if access.source_view.epoch != head.source_epoch:
        raise PermissionError("source authority changed during catalog preparation")
    return access


@contextmanager
def open_record_evidence_scope_if_active(
    repository: PostgresNativeSourceEvidenceRepository,
    *,
    space_id: str,
    revision_id: str,
    evidence_ref_ids: Sequence[str],
    authorize: Callable[[Connection[Any], str, str], bool],
    domain_contract: DomainContractDescriptor,
    audience_labels: Sequence[str] = (),
) -> Iterator[NativeTextSourceAccessContext[_AdmittedSupportMembership] | None]:
    """Open selected evidence and its source authority on one read snapshot.

    Only retained snapshots delegate. Absent and unselected IDs stay
    unavailable. Open native source bytes inside the scope.
    """
    with _read_snapshot(repository._database) as conn:
        if authorize(conn, space_id, revision_id) is not True:
            raise PermissionError("record evidence access denied")
        selection = _retained_metadata(conn, space_id, revision_id)
        if selection is None:
            yield None
            return
        revision, event, _ = selection
        domain = _verified_source_domain(revision, domain_contract)
        evidence = _read_catalog_evidence(conn, space_id, event, evidence_ref_ids)
        view = repository._open_native_source_view(
            space_id, transactions=_ScopedReadTransactions(conn),
        )
        yield NativeTextSourceAccessContext(
            space_id=space_id,
            revision_id=revision_id,
            parsed=_AdmittedSupportMembership(revision, evidence),
            source_view=view,
            audience_labels=frozenset(audience_labels),
            declared_visibility_labels=frozenset(domain.visibility_labels),
            source_annotation_schemas=frozenset(domain.source_annotation_schemas),
        )


def read_record_evidence_excerpts_if_active(
    repository: PostgresNativeSourceEvidenceRepository,
    *,
    space_id: str,
    revision_id: str,
    evidence_ref_ids: Sequence[str],
    authorize: Callable[[Connection[Any], str, str], bool],
    domain_contract: DomainContractDescriptor,
    audience_labels: Sequence[str] = (),
    max_bytes: int,
) -> dict[str, RecordEvidenceExcerpt] | None:
    """Read selected published text with the same authority as a full source open.

    A published excerpt can cover the whole source. PostgreSQL verifies the
    admitted body digest in place and sends only selected ranges. Missing or
    denied evidence is omitted. An inactive record revision delegates.
    """
    if not 0 <= max_bytes <= 2 * 1024 * 1024 or len(evidence_ref_ids) > 128:
        raise ValueError("record excerpt selection exceeds its limits")
    with open_record_evidence_scope_if_active(
        repository, space_id=space_id, revision_id=revision_id,
        evidence_ref_ids=evidence_ref_ids, authorize=authorize,
        domain_contract=domain_contract, audience_labels=audience_labels,
    ) as context:
        if context is None:
            return None
        return read_admitted_record_excerpts(context, evidence_ref_ids, max_bytes=max_bytes)


def read_admitted_record_excerpts(
    context: NativeTextSourceAccessContext,
    evidence_ref_ids: Sequence[str],
    *,
    max_bytes: int,
) -> dict[str, RecordEvidenceExcerpt] | None:
    """Read from a selected record scope already held open by the caller.

    Only published evidence in the selected scope is eligible. A non-record
    context delegates to its own source reader.
    """
    if not 0 <= max_bytes <= 2 * 1024 * 1024 or len(evidence_ref_ids) > 128:
        raise ValueError("record excerpt selection exceeds its limits")
    view = context.source_view
    if (
        not isinstance(context.parsed, _AdmittedSupportMembership)
        or not isinstance(view, _PostgresNativeTextSourceView)
        or not isinstance(view._database, _ScopedReadTransactions)
    ):
        return None

    by_key = {}
    by_id = context.parsed.evidence_by_id
    for identity in dict.fromkeys(evidence_ref_ids):
        evidence = by_id.get(identity)
        if evidence is None or not _eligible_evidence(context, evidence):
            continue
        key = (
            evidence.source_artifact_id,
            cast(str, evidence.source_revision_id),
            cast(str, evidence.source_span_ref_id),
        )
        if key in by_key:
            raise PersistenceIntegrityError("multiple evidence IDs bind one record excerpt")
        by_key[key] = evidence

    def allow(key: tuple[str, str, str], record: _NativeSpanRecord) -> bool:
        evidence = by_key[key]
        if not _metadata_allowed(context, evidence, record.artifact, record.revision):
            return False
        if record.proof.evidence_ref_id != evidence.evidence_ref_id:
            raise PersistenceIntegrityError("record excerpt evidence mismatch")
        return True

    spans = view._read_evidence_excerpt_bytes(tuple(by_key), allow=allow, max_bytes=max_bytes)
    if spans is None:
        raise RecordEvidenceExcerptLimitError("record evidence excerpts exceed the byte limit")
    excerpts = {}
    for span in spans:
        proof = span.span_proof
        if (
            not 0 <= span.authority_epoch <= view.epoch
            or len(span.span_bytes) != proof.end_byte - proof.start_byte
            or sha256(span.span_bytes).hexdigest() != proof.slice_sha256
        ):
            raise PersistenceIntegrityError("record excerpt differs from committed bytes")
        try:
            text = span.span_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise PersistenceIntegrityError("record excerpt is not valid UTF-8") from exc
        evidence = by_id[proof.evidence_ref_id]
        excerpts[proof.evidence_ref_id] = RecordEvidenceExcerpt(
            text, evidence.evidence_role, evidence.source_artifact_id, span.content_sha256,
            proof, span.authority_epoch,
        )
    return excerpts


def _read_catalog_evidence(
    conn: Connection[Any], space_id: str, event: int,
    evidence_ref_ids: Sequence[str] | None = None,
    *,
    source_revision: tuple[str | None, str] | None = None,
) -> FrozenDict[str, ParsedEvidenceRef]:
    query = """SELECT record_id, body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='evidence'
                 AND start_at<=%s AND (end_at IS NULL OR end_at>%s)"""
    parameters: tuple[Any, ...] = (space_id, event, event)
    if evidence_ref_ids is not None:
        query += " AND record_id=ANY(%s::text[])"
        parameters += (list(evidence_ref_ids),)
    if source_revision is not None:
        artifact_id, revision_id = source_revision
        query += " AND (body->'source_revision_id') @> to_jsonb(%s::text)"
        parameters += (revision_id,)
        if artifact_id is not None:
            query += " AND (body->'source_artifact_id') @> to_jsonb(%s::text)"
            parameters += (artifact_id,)
    evidence = {}
    for row in conn.execute(query + " ORDER BY position_override, record_id", parameters):
        key = row["record_id"]
        try:
            ref = _parse_evidence(EvidenceRefV3.model_validate(row["body"]))
        except ValueError as exc:
            raise PersistenceIntegrityError("invalid source catalog evidence") from exc
        if ref.evidence_ref_id != key or key in evidence:
            raise PersistenceIntegrityError("inconsistent source catalog evidence")
        evidence[key] = ref
    return FrozenDict(evidence)
