"""Open an assertion at its retained publication event under today's source authority."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.admission import DomainAdmissionPolicy
from dungeonmind.application.vnext.builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from dungeonmind.application.vnext.errors import KnowledgeReadContextIntegrityError
from dungeonmind.application.vnext.evidence_reads import (
    AssertionEvidenceResult,
    EvidenceReadService,
)
from dungeonmind.application.vnext.frozen_json import FrozenDict
from dungeonmind.application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from dungeonmind.application.vnext.native_source_access import (
    NativeTextSourceAccessContext,
    _AssertionSupportMembership,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_append import _header
from .record_head import RecordHead, _record_metadata, _registered_header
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
    support: NativeTextSourceAccessContext[_AssertionSupportMembership]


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
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, assertion_id) is not True:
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
               WHERE space_id=%s AND kind='assertions' AND record_id=%s
                 AND start_at<=%s AND (end_at IS NULL OR end_at>%s)""",
            (space_id, assertion_id, event, event),
        ).fetchall()
        if len(rows) > 1:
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
        result = EvidenceReadService().get_assertion_evidence(context, assertion_id)
        # Only post-admission support can authorize a source open. The raw candidate
        # may have evidence removed by independent support or visibility rules.
        members = FrozenDict(
            [
                (ref.evidence_ref_id, ref)
                for ref in result.evidence
                if result.available
                and result.completeness.status == "complete"
                and ref.evidence_role == "support"
            ]
        )
        domain = context.domain_contract
        yield RecordAssertionRead(
            result,
            NativeTextSourceAccessContext(
                space_id=space_id,
                revision_id=revision_id,
                parsed=_AssertionSupportMembership(revision, members),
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
    row = conn.execute(
        """SELECT schema_version, graph_payload IS NOT NULL AS has_snapshot
           FROM dungeonmind.knowledge_revisions
           WHERE space_id=%s AND revision_id=%s AND retired_payload_sha256 IS NULL""",
        (space_id, revision_id),
    ).fetchone()
    if row is None:
        raise KnowledgeReadContextIntegrityError("missing retained graph revision")
    if row["has_snapshot"]:
        if row["schema_version"] != "dm_knowledge_revision_v1":
            raise PersistenceIntegrityError("unexpected snapshot revision")
        return None
    _registered_header(conn, space_id, None)
    revision, event = _header(conn, space_id, revision_id)
    pin = _record_metadata(conn, revision)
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
