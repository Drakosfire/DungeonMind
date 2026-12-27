"""Source discovery on retained record versions without constructing a Graph."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.builder import _parse_evidence
from dungeonmind.application.vnext.frozen_json import FrozenDict
from dungeonmind.application.vnext.native_source_access import (
    NativeTextSourceAccessContext,
    _AdmittedSupportMembership,
    _open_source_context,
    _RecordSourceIdentity,
    _RecordSourceMembership,
    _verified_source_domain,
)
from dungeonmind.application.vnext.records import ParsedEvidenceRef
from dungeonmind.contracts.semantic_profile import SemanticProfileRef
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, DomainContractRef
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import _ScopedReadTransactions
from .record_head import _retained_metadata
from .record_neighborhood import _read_snapshot
from .vnext_sources import PostgresNativeSourceEvidenceRepository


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
) -> NativeTextSourceAccessContext[_RecordSourceMembership] | None:
    """Authorize the independent corpus, including unreferenced evidence.

    Only retained snapshots delegate. Use the normal native source readers
    for visibility, withdrawal, origin and byte verification. A selected
    assertion or passage alone never grants catalog access.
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
        evidence = _read_catalog_evidence(conn, space_id, event)

    def revalidate(owner: object, epoch: int) -> None:
        if owner is not repository:
            raise PermissionError("record source catalog repository changed")
        with _read_snapshot(repository._database) as conn:
            if authorize(conn, space_id, revision_id) is not True:
                raise PermissionError("record source catalog access denied")
            current = _retained_metadata(conn, space_id, revision_id)
            if current is None or current[1] != event or current[2].source_epoch != epoch:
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


def _read_catalog_evidence(
    conn: Connection[Any], space_id: str, event: int,
    evidence_ref_ids: Sequence[str] | None = None,
) -> FrozenDict[str, ParsedEvidenceRef]:
    query = """SELECT record_id, body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='evidence'
                 AND start_at<=%s AND (end_at IS NULL OR end_at>%s)"""
    parameters: tuple[Any, ...] = (space_id, event, event)
    if evidence_ref_ids is not None:
        query += " AND record_id=ANY(%s::text[])"
        parameters += (list(evidence_ref_ids),)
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
