"""Read the still-visible claims of one verified standalone creation."""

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
from dungeonmind.application.vnext.native_source_admission import build_native_source_write_parts
from dungeonmind.application.vnext.provenance import InMemoryKnowledgeSourceReader
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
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
from .record_head import _current_record_parent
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


_Selection = TypeVar("_Selection", RecordObjectSelection, RecordRelationshipSelection)


def _existing_endpoints(conn: Connection[Any], selection: RecordRelationshipSelection) -> set[str]:
    # Both identities must have existed before the edge and still be open.
    # Read no labels or other claims from either endpoint.
    pin = selection.publication
    keys = {selection.source_id, selection.target_id}
    rows = conn.execute(
        """SELECT record_id, body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='entities' AND record_id=ANY(%s::text[])
             AND end_at IS NULL AND start_at < (
                 SELECT event_id FROM dungeonmind.knowledge_head_events
                 WHERE space_id=%s AND target_revision_id=%s AND event_kind='publish'
             )""",
        (pin.space_id, sorted(keys), pin.space_id, pin.expected_published_revision_id),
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

    def get_assertion(self, assertion_id: str) -> ParsedAssertion | None:
        return self.assertions.get(assertion_id)

    def get_evidence(self, evidence_ref_id: str) -> ParsedEvidenceRef | None:
        return self.evidence.get(evidence_ref_id)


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
    child, current, epoch, assertions = result
    return AdmittedRecordObject(
        selection.publication.space_id, child, current, epoch, selection.entity_id, assertions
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
    child, current, epoch, (assertion,) = result
    return AdmittedRecordRelationship(
        selection.publication.space_id, child, current, epoch, assertion
    )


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
) -> tuple[str, str, int, tuple[ParsedAssertion, ...]] | None:
    pin = selection.publication
    if isinstance(selection, RecordObjectSelection):
        assertion_ids = selection.assertion_ids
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
        current = _current_record_parent(conn, pin.space_id, projection.revision_id)
        stored = _verify_transition(conn, pin, require_open=True)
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
        _verified_source(conn, pin.space_id, source, source_intent, require_open=True)
        parts = build_native_source_write_parts(request=source._pinned_request(source_intent))
        evidence = {row.evidence_ref_id: _parse_evidence(row) for row in parts.evidence}
        model = AssertionV2 if audience else Assertion
        claims = [model.model_validate(bodies["assertions", key]) for key in sorted(assertion_ids)]
        if any(not row.metadata.evidence_ref_ids for row in claims):
            raise PersistenceIntegrityError("expected evidence-backed claims")
        if isinstance(selection, RecordObjectSelection):
            entity = Entity.model_validate(bodies["entities", selection.entity_id])
            if entity.entity_id != selection.entity_id or any(
                isinstance(row.value, EntityRefValue) for row in claims
            ):
                raise PersistenceIntegrityError("expected standalone object facts")
            entities = {entity.entity_id}
        else:
            (edge,) = claims
            if (
                not isinstance(edge.value, EntityRefValue)
                or edge.subject_entity_id != selection.source_id
                or edge.predicate != selection.predicate
                or edge.value.entity_id != selection.target_id
            ):
                raise PersistenceIntegrityError("relationship differs from directed intent")
            entities = _existing_endpoints(conn, selection)
        assertions = _parse_assertion_rows(claims, entities, evidence, audience_schema=audience)
        if assertions.keys() != assertion_ids:
            raise PersistenceIntegrityError("creation assertion identity drift")
        epoch = conn.execute(
            "SELECT epoch FROM dungeonmind.knowledge_native_source_authority WHERE singleton_id=1"
        ).fetchone()["epoch"]
        facts = _Facts(
            pin.space_id,
            current.revision_id,
            ParsedDomainContractRef(
                **current.domain_contract_ref.model_dump(exclude={"schema_version"})
            ),
            ParsedSemanticProfileRef(
                **current.semantic_profile_ref.model_dump(exclude={"schema_version"})
            ),
            assertions,
            evidence,
        )
        # Never query a different source epoch outside this transaction.
        # These two values were checked against the persisted bytes and receipt.
        provenance = (
            _PostgresNativeTextSourceView(
                _ScopedReadTransactions(conn), pin.space_id, epoch, source_projection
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
        return child.revision_id, current.revision_id, epoch, visible
