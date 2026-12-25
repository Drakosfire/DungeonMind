"""Withdraw a verified relationship's exclusive source under the publication locks."""

from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.admission import DomainAdmissionPolicy
from dungeonmind.application.vnext.native_source_admission import build_native_source_write_parts
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_append import _header
from .record_object import RecordRelationshipSelection, _read_creation
from .record_source import RecordSourceCommand
from .record_support import _exclusive_record_support
from .vnext_sources import _lock_native_epoch, _withdraw_locked


class RecordLinkChanged(RuntimeError):
    """The requested inverse cannot safely withdraw this source."""


def withdraw_record_link(
    database: PostgresDatabase,
    *,
    selection: RecordRelationshipSelection,
    request: ProjectionRequest | ProjectionRequestV2,
    expected_epoch: int,
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    domain_policy: DomainAdmissionPolicy,
    authorize: Callable[
        [Connection[Any], RecordRelationshipSelection, ProjectionRequest | ProjectionRequestV2],
        bool,
    ],
) -> int:
    """Only for an active link. Recover lost replies through the original withdrawn proof."""
    if (
        not isinstance(selection, RecordRelationshipSelection)
        or not request.revision_id
        or type(expected_epoch) is not int
        or expected_epoch < 0
        or request.space_id != selection.publication.space_id
        or source_intent.space_id != request.space_id
    ):
        raise ValueError("pinned relationship, current head and epoch required")
    request = request.model_copy(deep=True)
    space = request.space_id
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        _lock_native_epoch(conn)
        if not conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE", (space,)
        ).fetchone():
            raise PersistenceIntegrityError("missing record space")
        verified = _read_creation(
            nullcontext(conn), selection, request, source, source_intent, domain_policy, authorize
        )
        if verified is None or verified[2] != expected_epoch:
            raise RecordLinkChanged("relationship or source authority changed")
        # An adjacent single-span admission followed by just this assertion
        # establishes exclusivity at the original child. Check current use below.
        child, _ = _header(conn, space, verified[0])
        if child.parent_revision_id != source_intent.expected_published_revision_id:
            raise RecordLinkChanged("relationship requires its own source revision")
        parts = build_native_source_write_parts(request=source._pinned_request(source_intent))
        if len(parts.evidence) != 1:
            raise RecordLinkChanged("expected exclusive relationship evidence")
        (evidence,) = parts.evidence
        (edge,) = verified[3]
        if edge.metadata.evidence_ref_ids != (
            evidence.evidence_ref_id,
        ) or not _exclusive_record_support(
            conn,
            space_id=space,
            source_artifact_id=parts.artifact.source_artifact_id,
            source_revision_id=parts.revision.source_revision_id,
            evidence_ref_id=evidence.evidence_ref_id,
            assertion_id=selection.assertion_id,
        ):
            raise RecordLinkChanged("expected exclusive relationship evidence")
        epoch = _withdraw_locked(
            conn, (space, parts.artifact.source_artifact_id, parts.revision.source_revision_id)
        )
        if epoch != expected_epoch + 1:
            raise PersistenceIntegrityError("unexpected source withdrawal epoch")
        if authorize(conn, selection, request.model_copy(deep=True)) is not True:
            raise PermissionError("record link withdrawal denied")
        return epoch
