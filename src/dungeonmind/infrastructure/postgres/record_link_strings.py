"""Admit strings at a verified link's child under current source authority."""

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.admission import DomainAdmissionPolicy
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.records import ParsedLiteralValue
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_append import _header
from .record_head import _read_record_head
from .record_literal import _subject_strings_at
from .record_neighborhood import _candidate_facts, _require_local_policy
from .record_object import (
    AdmittedRecordRelationship,
    RecordRelationshipSelection,
    _creation_snapshot,
    _read_creation,
)
from .record_source import RecordSourceCommand
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView

_Projection = ProjectionRequest | ProjectionRequestV2


@dataclass(frozen=True, slots=True)
class AdmittedLinkStrings:
    relationship: AdmittedRecordRelationship
    source_values: tuple[str, ...]
    target_values: tuple[str, ...]


def read_admitted_link_strings(
    database: PostgresDatabase,
    *,
    selection: RecordRelationshipSelection,
    predicate: str,
    request: _Projection,
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], RecordRelationshipSelection, str, _Projection], bool],
) -> AdmittedLinkStrings | None:
    """Authorize the directed link and one predicate at its exact child, in one snapshot."""
    if not isinstance(selection, RecordRelationshipSelection) or not predicate.strip():
        raise ValueError("relationship and string predicate required")
    _require_local_policy(domain_policy, source_projection)
    projection = type(request).model_validate(request.model_dump(mode="json"))
    with _creation_snapshot(database) as conn:
        verified = _read_creation(
            nullcontext(conn),
            selection,
            projection,
            source,
            source_intent,
            domain_policy,
            lambda c, key, scope: authorize(c, key, predicate, scope),
            source_projection=source_projection,
        )
        if verified is None:
            return None
        child, current, epoch, (edge,) = verified
        space = projection.space_id
        _, event = _header(conn, space, child)
        head = _read_record_head(conn, space, current)
        ids = frozenset((selection.source_id, selection.target_id))
        rows = _subject_strings_at(conn, space, event, ids, predicate)
        facts = _candidate_facts(
            conn,
            replace(head, revision_id=child),
            rows,
            audience=isinstance(projection, ProjectionRequestV2),
            event=event,
        )
        context = KnowledgeReadContext(
            parsed=facts,
            request=projection.model_copy(update={"revision_id": child}),
            domain_contract=source.domain_contract,
            semantic_profile=source.semantic_profile,
            domain_policy=domain_policy,
            source_reader=_PostgresNativeTextSourceView(
                _ScopedReadTransactions(conn), space, epoch, source_projection
            ),
        )
        values: dict[str, set[str]] = {key: set() for key in ids}
        for key in context.admit_candidates(tuple(facts.assertions)).admitted_assertion_ids:
            claim = facts.assertions[key]
            if (
                claim.subject_entity_id not in ids
                or claim.predicate != predicate
                or not isinstance(claim.value, ParsedLiteralValue)
                or not isinstance(claim.value.value, str)
            ):
                raise PersistenceIntegrityError("unexpected endpoint string")
            values[claim.subject_entity_id].add(claim.value.value)
        return AdmittedLinkStrings(
            AdmittedRecordRelationship(space, child, current, epoch, edge),
            tuple(sorted(values[selection.source_id])),
            tuple(sorted(values[selection.target_id])),
        )
