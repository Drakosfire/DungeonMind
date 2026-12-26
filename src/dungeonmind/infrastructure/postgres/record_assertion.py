"""Open an assertion at its retained publication event under today's source authority."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.admission import DomainAdmissionPolicy
from dungeonmind.application.vnext.builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from dungeonmind.application.vnext.evidence_reads import (
    AssertionEvidenceResult,
    EvidenceReadService,
)
from dungeonmind.application.vnext.frozen_json import FrozenDict
from dungeonmind.application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from dungeonmind.application.vnext.native_source_access import (
    NativeTextSourceAccessContext,
    _AdmittedSupportMembership,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_head import RecordHead, _retained_metadata
from .record_neighborhood import _candidate_facts, _read_snapshot, _require_local_policy
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView


@dataclass(frozen=True, slots=True)
class RecordAssertionProjection:
    request: ProjectionRequest | ProjectionRequestV2
    domain_contract: DomainContractDescriptor
    semantic_profile: SemanticProfileDescriptorV2
    domain_policy: DomainAdmissionPolicy


def read_record_assertion_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    assertion_id: str,
    authorize: Callable[[Connection[Any], str, str, str], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> AssertionEvidenceResult | None:
    """Only a retained snapshot delegates to the snapshot reader.

    The host authorizes the exact pin and ID before metadata selection and supplies
    the caller's scope and audience for the descriptors stored on that revision.
    Record versions are protected by the same database constraints as endpoint reads.
    Full lineage validation belongs to conversion and canonical export.
    """
    with open_record_assertion_if_active(
        database,
        space_id=space_id,
        revision_id=revision_id,
        assertion_id=assertion_id,
        authorize=authorize,
        project=project,
        source_projection=source_projection,
    ) as selected:
        return None if selected is None else selected.result


@dataclass(frozen=True, slots=True)
class RecordAssertionRead:
    result: AssertionEvidenceResult
    support: NativeTextSourceAccessContext[_AdmittedSupportMembership]


@contextmanager
def open_record_assertion_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    assertion_id: str,
    authorize: Callable[[Connection[Any], str, str, str], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> Iterator[RecordAssertionRead | None]:
    """Open current, admitted support within the same authorized read transaction.

    Use the support view only inside this scope. A retained snapshot yields None.
    A hidden or missing assertion yields an unavailable result with no source members.
    """
    with open_record_assertions_if_active(
        database,
        space_id=space_id,
        revision_id=revision_id,
        assertion_ids=(assertion_id,),
        authorize=lambda conn, space, revision, ids: authorize(conn, space, revision, ids[0]),
        project=project,
        source_projection=source_projection,
    ) as batch:
        yield None if batch is None else RecordAssertionRead(batch.results[0], batch.support)


@dataclass(frozen=True, slots=True)
class RecordAssertionBatch:
    results: tuple[AssertionEvidenceResult, ...]
    support: NativeTextSourceAccessContext[_AdmittedSupportMembership]


@contextmanager
def open_record_assertions_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    assertion_ids: tuple[str, ...],
    authorize: Callable[[Connection[Any], str, str, tuple[str, ...]], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> Iterator[RecordAssertionBatch | None]:
    """Open one ordered grant with a common snapshot and admitted support view.

    Only a retained snapshot yields None. Consume the view within the scope and
    request the unique passages for the entire grant in one bounded batch.
    """
    if (
        type(assertion_ids) is not tuple
        or not assertion_ids
        or any(not isinstance(key, str) or not key for key in assertion_ids)
        or len(set(assertion_ids)) != len(assertion_ids)
    ):
        raise ValueError("expected distinct assertion IDs")
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, assertion_ids) is not True:
            raise PermissionError("record assertion access denied")
        selection = _retained_selection(conn, space_id, revision_id, project, source_projection)
        if selection is None:
            yield None
            return
        revision, event, pin, projection = selection
        request = projection.request
        audience = isinstance(request, ProjectionRequestV2)
        rows = conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='assertions' AND record_id=ANY(%s)
                 AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
            (space_id, list(assertion_ids), event, event),
        ).fetchall()
        if len({row["record_id"] for row in rows}) != len(rows):
            raise PersistenceIntegrityError("overlapping assertion versions")
        facts = _candidate_facts(conn, pin, rows, audience=audience, event=event)
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), space_id, pin.source_epoch, source_projection
        )
        context = KnowledgeReadContext(
            parsed=facts,
            request=request,
            domain_contract=projection.domain_contract,
            semantic_profile=projection.semantic_profile,
            domain_policy=projection.domain_policy,
            source_reader=view,
        )
        results = EvidenceReadService().get_assertions_evidence(context, assertion_ids)
        # Only post-admission support can authorize a source open. The raw candidate
        # may have evidence removed by independent support or visibility rules.
        members = FrozenDict(
            {
                ref.evidence_ref_id: ref
                for result in results
                if result.available and result.completeness.status == "complete"
                for ref in result.evidence
                if ref.evidence_role == "support"
            }
        )
        domain = context.domain_contract
        yield RecordAssertionBatch(
            results,
            NativeTextSourceAccessContext(
                space_id=space_id,
                revision_id=revision_id,
                parsed=_AdmittedSupportMembership(revision, members),
                source_view=view,
                audience_labels=frozenset(context.request.audience_labels),
                declared_visibility_labels=frozenset(domain.visibility_labels),
                source_annotation_schemas=frozenset(domain.source_annotation_schemas),
            ),
        )


def _retained_selection(
    conn: Connection[Any],
    space_id: str,
    revision_id: str,
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> tuple[KnowledgeRevision | RecordRevision, int, RecordHead, RecordAssertionProjection] | None:
    """After the caller authorizes the selected IDs, resolve the exact publication."""
    selected = _retained_metadata(conn, space_id, revision_id)
    if selected is None:
        return None
    revision, event, pin = selected
    projection = project(pin)
    request = projection.request
    audience = isinstance(request, ProjectionRequestV2)
    schema = NATIVE_AUDIENCE_GRAPH_SCHEMA if audience else NATIVE_VNEXT_GRAPH_SCHEMA
    if (request.space_id, request.revision_id, schema) != (
        space_id,
        revision_id,
        pin.graph_schema,
    ):
        raise PersistenceIntegrityError("record assertion projection mismatch")
    _require_local_policy(projection.domain_policy, source_projection)
    return revision, event, pin, projection
