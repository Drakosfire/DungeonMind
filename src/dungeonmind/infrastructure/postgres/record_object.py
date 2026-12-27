"""Read the still-visible claims of one verified creation."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from typing import Any, TypeVar

from psycopg import Connection

from dungeonmind.application.vnext.admission import (
    DomainAdmissionPolicy,
    project_assertion_evidence,
)
from dungeonmind.application.vnext.builder import (
    NATIVE_AUDIENCE_GRAPH_SCHEMA,
    _parse_assertion_rows,
    _parse_evidence,
)
from dungeonmind.application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from dungeonmind.application.vnext.native_source_admission import NativeSourceWriteParts
from dungeonmind.application.vnext.provenance import InMemoryKnowledgeSourceReader
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.application.vnext.records import (
    ParsedAssertion,
    ParsedDomainContractRef,
    ParsedEvidenceRef,
    ParsedSemanticProfileRef,
)
from dungeonmind.contracts.vnext.domain import Assertion, AssertionV2, Entity, EntityRefValue
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_add import _verified_source
from .record_append import _verify_transition
from .record_connected import ConnectedCreation
from .record_head import RecordHead, _record_metadata, _registered_header
from .record_source import RecordSourceCommand
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView

_Projection = ProjectionRequest | ProjectionRequestV2


@dataclass(frozen=True, slots=True)
class RecordObjectSelection:
    """Pins from verified confirmation. No labels, values or access grants."""

    publication: RecordPublicationIntent
    entity_id: str
    assertion_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class AdmittedRecordObject:
    """Only this creation's claims, never a complete object catalogue."""

    space_id: str
    child_revision_id: str
    current_revision_id: str
    source_epoch: int
    entity_id: str
    assertions: tuple[ParsedAssertion, ...]


@dataclass(frozen=True, slots=True)
class RecordRelationshipSelection:
    """One verified relationship binding and its exact directed intent."""

    publication: RecordPublicationIntent
    assertion_id: str
    source_id: str
    predicate: str
    target_id: str


@dataclass(frozen=True, slots=True)
class AdmittedRecordRelationship:
    space_id: str
    child_revision_id: str
    current_revision_id: str
    source_epoch: int
    assertion: ParsedAssertion


@dataclass(frozen=True, slots=True)
class RecordConnectedSelection:
    publication: RecordPublicationIntent
    entity_id: str
    assertion_ids: frozenset[str]
    relationship_id: str
    intent: ConnectedCreation


@dataclass(frozen=True, slots=True)
class AdmittedConnectedCreation:
    creation: AdmittedRecordObject
    relationship: ParsedAssertion


_Selection = TypeVar(
    "_Selection", RecordObjectSelection, RecordRelationshipSelection, RecordConnectedSelection
)


def _existing_endpoints(
    conn: Connection[Any], space_id: str, event_id: int, keys: set[str]
) -> set[str]:
    # Only the inherited IDs must already have existed. Never read their labels.
    rows = conn.execute(
        """SELECT record_id, body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='entities' AND record_id=ANY(%s::text[])
             AND end_at IS NULL AND start_at < %s""",
        (space_id, sorted(keys), event_id),
    ).fetchall()
    if (
        len(rows) != len(keys)
        or {r["record_id"] for r in rows} != keys
        or any(Entity.model_validate(r["body"]).entity_id != r["record_id"] for r in rows)
    ):
        raise PersistenceIntegrityError("relationship endpoint membership changed")
    return keys


@dataclass(frozen=True, slots=True)
class _Facts:
    space_id: str
    revision_id: str
    domain_contract_ref: ParsedDomainContractRef
    semantic_profile_ref: ParsedSemanticProfileRef
    assertions: Mapping[str, ParsedAssertion]
    evidence: Mapping[str, ParsedEvidenceRef]

    @property
    def assertion_evidence(self) -> Mapping[str, tuple[str, ...]]:
        return {key: row.metadata.evidence_ref_ids for key, row in self.assertions.items()}

    def get_assertion(self, assertion_id: str) -> ParsedAssertion | None:
        return self.assertions.get(assertion_id)

    def get_evidence(self, evidence_ref_id: str) -> ParsedEvidenceRef | None:
        return self.evidence.get(evidence_ref_id)


@dataclass(frozen=True, slots=True)
class _CreationRead:
    child: RecordRevision
    child_event: int
    current: RecordHead
    current_event: int
    assertions: tuple[ParsedAssertion, ...]
    source_parts: NativeSourceWriteParts


def read_admitted_record_object(
    database: PostgresDatabase,
    *,
    selection: RecordObjectSelection,
    request: _Projection,
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    domain_policy: DomainAdmissionPolicy,
    authorize: Callable[[Connection[Any], RecordObjectSelection, _Projection], bool],
) -> AdmittedRecordObject | None:
    """Check both the exact committed child and today's visibility in one read snapshot.

    The trusted host authorizes the original receipt, World and projection and
    supplies a read-scoped source verifier. Return no partial result when any
    of the original facts is hidden. A missing receipt is not proof of failure.
    """
    if not isinstance(selection, RecordObjectSelection):
        raise PersistenceIntegrityError("expected an object selection")
    result = _read_creation(
        _creation_snapshot(database),
        selection,
        request,
        source,
        source_intent,
        domain_policy,
        authorize,
    )
    if result is None:
        return None
    return AdmittedRecordObject(
        selection.publication.space_id,
        result.child.revision_id,
        result.current.revision_id,
        result.current.source_epoch,
        selection.entity_id,
        result.assertions,
    )


def read_admitted_record_relationship(
    database: PostgresDatabase,
    *,
    selection: RecordRelationshipSelection,
    request: _Projection,
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    domain_policy: DomainAdmissionPolicy,
    authorize: Callable[[Connection[Any], RecordRelationshipSelection, _Projection], bool],
) -> AdmittedRecordRelationship | None:
    """Read one exact edge between existing entities, without disclosing endpoint labels."""
    if not isinstance(selection, RecordRelationshipSelection):
        raise PersistenceIntegrityError("expected a relationship selection")
    result = _read_creation(
        _creation_snapshot(database),
        selection,
        request,
        source,
        source_intent,
        domain_policy,
        authorize,
    )
    if result is None:
        return None
    (assertion,) = result.assertions
    return AdmittedRecordRelationship(
        selection.publication.space_id,
        result.child.revision_id,
        result.current.revision_id,
        result.current.source_epoch,
        assertion,
    )


def read_admitted_connected_creation(
    database: PostgresDatabase,
    *,
    selection: RecordConnectedSelection,
    request: _Projection,
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], RecordConnectedSelection, _Projection], bool],
) -> AdmittedConnectedCreation | None:
    """Return all admitted direct facts and the exact edge together or neither."""
    result = _read_connected_creation(
        _creation_snapshot(database),
        selection=selection,
        request=request,
        source=source,
        source_intent=source_intent,
        domain_policy=domain_policy,
        source_projection=source_projection,
        authorize=authorize,
    )
    return None if result is None else result[0]


def _read_connected_creation(
    transaction: AbstractContextManager[Connection[Any]],
    *,
    selection: RecordConnectedSelection,
    request: _Projection,
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], RecordConnectedSelection, _Projection], bool],
) -> tuple[AdmittedConnectedCreation, _CreationRead] | None:
    """Return all admitted direct facts and the exact edge together or neither."""
    # The endpoint reader also depends on this module's shared fact index.
    from .record_neighborhood import _require_local_policy

    _require_local_policy(domain_policy, source_projection)
    if (
        not isinstance(selection, RecordConnectedSelection)
        or not isinstance(selection.intent, ConnectedCreation)
        or not isinstance(selection.assertion_ids, frozenset)
        or not selection.assertion_ids
        or selection.relationship_id in selection.assertion_ids
    ):
        raise PersistenceIntegrityError("invalid connected creation selection")
    result = _read_creation(
        transaction,
        selection,
        request,
        source,
        source_intent,
        domain_policy,
        authorize,
        source_projection=source_projection,
    )
    if result is None:
        return None
    claims = {row.assertion_id: row for row in result.assertions}
    edge = claims.pop(selection.relationship_id, None)
    if edge is None or claims.keys() != selection.assertion_ids:
        raise PersistenceIntegrityError("incomplete connected creation result")
    creation = AdmittedRecordObject(
        selection.publication.space_id,
        result.child.revision_id,
        result.current.revision_id,
        result.current.source_epoch,
        selection.entity_id,
        tuple(claims.values()),
    )
    return AdmittedConnectedCreation(creation, edge), result


@contextmanager
def _creation_snapshot(database: PostgresDatabase) -> Iterator[Connection[Any]]:
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield conn


def _read_creation(
    transaction: AbstractContextManager[Connection[Any]],
    selection: _Selection,
    request: _Projection,
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    domain_policy: DomainAdmissionPolicy,
    authorize: Callable[[Connection[Any], _Selection, _Projection], bool],
    *,
    source_projection: NativeSourceReadProjection | None = None,
) -> _CreationRead | None:
    pin = selection.publication
    if isinstance(selection, (RecordObjectSelection, RecordConnectedSelection)):
        assertion_ids = selection.assertion_ids
        if isinstance(selection, RecordConnectedSelection):
            assertion_ids = assertion_ids | {selection.relationship_id}
        expected = {("entities", selection.entity_id)}
    else:
        assertion_ids = frozenset({selection.assertion_id})
        expected = set()
    expected.update(("assertions", key) for key in assertion_ids)
    projection = type(request).model_validate(request.model_dump(mode="json"))
    if projection.space_id != pin.space_id or not assertion_ids:
        raise PersistenceIntegrityError("invalid creation selection")
    with transaction as conn:
        if authorize(conn, selection, projection.model_copy(deep=True)) is not True:
            raise PermissionError("record creation read denied")
        current, current_event = _registered_header(conn, pin.space_id, projection.revision_id)
        if not isinstance(current, RecordRevision):
            raise PersistenceIntegrityError("invalid current record parent")
        stored = _verify_transition(
            conn, pin, require_open=True, verified_current=(current, current_event)
        )
        if stored is None:
            return None
        child = stored.revision
        audience = isinstance(projection, ProjectionRequestV2)
        if (
            stored.closed
            or set(stored.opened) != expected
            or child.domain_contract_ref != current.domain_contract_ref
            or child.semantic_profile_ref != current.semantic_profile_ref
            or child.graph_schema != current.graph_schema
            or child.graph_schema
            != (NATIVE_AUDIENCE_GRAPH_SCHEMA if audience else NATIVE_VNEXT_GRAPH_SCHEMA)
        ):
            raise PersistenceIntegrityError("creation does not match selection or current schema")
        bodies = stored.current
        if bodies is None:
            raise PersistenceIntegrityError("missing current creation records")
        _, _, parts = _verified_source(conn, pin.space_id, source, source_intent, require_open=True)
        evidence = {row.evidence_ref_id: _parse_evidence(row) for row in parts.evidence}
        model = AssertionV2 if audience else Assertion
        claims = [model.model_validate(bodies["assertions", key]) for key in sorted(assertion_ids)]
        if any(not row.metadata.evidence_ref_ids for row in claims):
            raise PersistenceIntegrityError("expected evidence-backed claims")
        if isinstance(selection, (RecordObjectSelection, RecordConnectedSelection)):
            entity = Entity.model_validate(bodies["entities", selection.entity_id])
            if entity.entity_id != selection.entity_id:
                raise PersistenceIntegrityError("creation entity identity drift")
            entities = {entity.entity_id}
            if isinstance(selection, RecordConnectedSelection):
                link = selection.intent.verify(entity.entity_id, claims)
                if link != selection.relationship_id:
                    raise PersistenceIntegrityError("connected creation relationship ID drift")
                entities.update(
                    _existing_endpoints(
                        conn, pin.space_id, stored.event_id, {selection.intent.existing_id}
                    )
                )
            elif any(isinstance(row.value, EntityRefValue) for row in claims):
                raise PersistenceIntegrityError("expected standalone object facts")
        else:
            (edge,) = claims
            if (
                not isinstance(edge.value, EntityRefValue)
                or edge.subject_entity_id != selection.source_id
                or edge.predicate != selection.predicate
                or edge.value.entity_id != selection.target_id
            ):
                raise PersistenceIntegrityError("relationship differs from directed intent")
            entities = _existing_endpoints(
                conn, pin.space_id, stored.event_id, {selection.source_id, selection.target_id}
            )
        assertions = _parse_assertion_rows(claims, entities, evidence, audience_schema=audience)
        if assertions.keys() != assertion_ids:
            raise PersistenceIntegrityError("creation assertion identity drift")
        head = _record_metadata(conn, current)
        facts = _Facts(
            head.space_id,
            head.revision_id,
            head.domain_contract_ref,
            head.semantic_profile_ref,
            assertions,
            evidence,
        )
        # Never query a different source epoch outside this transaction.
        # These two values were checked against the persisted bytes and receipt.
        provenance = (
            _PostgresNativeTextSourceView(
                _ScopedReadTransactions(conn), pin.space_id, head.source_epoch, source_projection
            )
            if source_projection is not None
            else InMemoryKnowledgeSourceReader(
                artifacts={parts.artifact.source_artifact_id: parts.artifact},
                revisions={parts.revision.source_revision_id: parts.revision},
            )
        )

        def visible_at(revision_id: str) -> tuple[ParsedAssertion, ...] | None:
            context = KnowledgeReadContext(
                parsed=replace(facts, revision_id=revision_id),
                request=projection.model_copy(update={"revision_id": revision_id}),
                domain_contract=source.domain_contract,
                semantic_profile=source.semantic_profile,
                domain_policy=domain_policy,
                source_reader=provenance,
            )
            admitted = context.admit_candidates(tuple(assertions))
            if admitted.excluded:
                return None
            groups = dict(admitted.independent_evidence)
            return tuple(
                project_assertion_evidence(assertions[key], groups)
                for key in admitted.admitted_assertion_ids
            )

        visible = visible_at(current.revision_id)
        if visible is None or (
            child.revision_id != current.revision_id and visible_at(child.revision_id) != visible
        ):
            return None
        return _CreationRead(child, stored.event_id, head, current_event, visible, parts)
