"""Read the still-visible claims of one verified standalone creation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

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

from .database import PostgresDatabase
from .record_add import _current_record_parent, _verified_source
from .record_append import _verify_transition
from .record_source import RecordSourceCommand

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
    pin = selection.publication
    projection = type(request).model_validate(request.model_dump(mode="json"))
    if projection.space_id != pin.space_id or not selection.assertion_ids:
        raise PersistenceIntegrityError("invalid record object selection")
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, selection, projection.model_copy(deep=True)) is not True:
            raise PermissionError("record object read denied")
        current = _current_record_parent(conn, pin.space_id, projection.revision_id)
        stored = _verify_transition(conn, pin, require_open=True)
        if stored is None:
            return None
        child = stored.revision
        expected = {("entities", selection.entity_id)}
        expected.update(("assertions", key) for key in selection.assertion_ids)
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
        if (
            Entity.model_validate(bodies["entities", selection.entity_id]).entity_id
            != selection.entity_id
        ):
            raise PersistenceIntegrityError("creation entity identity drift")
        _verified_source(conn, pin.space_id, source, source_intent, require_open=True)
        parts = build_native_source_write_parts(request=source._pinned_request(source_intent))
        evidence = {row.evidence_ref_id: _parse_evidence(row) for row in parts.evidence}
        model = AssertionV2 if audience else Assertion
        claims = [
            model.model_validate(bodies["assertions", key])
            for key in sorted(selection.assertion_ids)
        ]
        if any(
            isinstance(row.value, EntityRefValue) or not row.metadata.evidence_ref_ids
            for row in claims
        ):
            raise PersistenceIntegrityError("expected standalone evidence-backed facts")
        assertions = _parse_assertion_rows(
            claims, {selection.entity_id}, evidence, audience_schema=audience
        )
        if assertions.keys() != selection.assertion_ids:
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
        provenance = InMemoryKnowledgeSourceReader(
            artifacts={parts.artifact.source_artifact_id: parts.artifact},
            revisions={parts.revision.source_revision_id: parts.revision},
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
        return AdmittedRecordObject(
            pin.space_id,
            child.revision_id,
            current.revision_id,
            epoch,
            selection.entity_id,
            visible,
        )
