"""Accepted record creations with a verified native text admission as evidence."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.application.vnext.materialization import GovernedPublicationIdentity
from dungeonmind.application.vnext.record_add import (
    AddDependencies,
    AddLookup,
    RecordAdd,
    plan_record_add,
)
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.contracts.vnext.contribution import ContributionDisposition
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.prospective import (
    KnowledgeProspectivePublicationResult,
    ProspectiveKnowledgeContribution,
    ProspectiveKnowledgeContributionV2,
)
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_append import (
    RecordAppend,
    RecordTransition,
    _header,
    _verify_transition,
    commit_record_append,
    read_record_append,
)
from .record_source import RecordSourceCommand, _read_source
from .vnext_knowledge import _insert_prospective_result, _read_head, _read_result_row

_Contribution = ProspectiveKnowledgeContribution | ProspectiveKnowledgeContributionV2


def _dependencies(
    conn: Connection[Any],
    lookup: AddLookup,
    source: RecordTransition,
    step: int | None,
) -> AddDependencies:
    """Use current keys for an ordinary edit and exact historical membership for recovery."""

    def matches(kind: str, keys: frozenset[str]) -> dict[str, Any]:
        if not keys:
            return {}
        query = """
            SELECT record_id,body FROM dungeonmind.knowledge_record_versions
            WHERE space_id=%s AND kind=%s AND record_id=ANY(%s::text[])
        """
        params = (lookup.space_id, kind, sorted(keys))
        if step is None:
            rows = conn.execute(query + " AND end_at IS NULL", params)
        else:
            rows = conn.execute(
                query + " AND int8range(start_at,end_at,'[)') @> %s::bigint", (*params, step)
            )
        return {row["record_id"]: row["body"] for row in rows}

    evidence = []
    for key, body in matches("evidence", lookup.evidence_ids).items():
        if source.opened.get(("evidence", key)) != (None, canonical_sha256(body)):
            raise PersistenceIntegrityError("evidence differs from verified source")
        evidence.append(EvidenceRefV3.model_validate(body))
    return AddDependencies(
        lookup,
        frozenset(matches("entities", lookup.entity_ids)),
        frozenset(matches("assertions", lookup.assertion_ids)),
        tuple(evidence),
    )


def _verified_source(
    conn: Connection[Any],
    space: str,
    source: RecordSourceCommand,
    intent: RecordPublicationIntent,
    *,
    require_open: bool = False,
) -> RecordTransition:
    if intent.space_id != space:
        raise PersistenceIntegrityError("foreign source admission")
    request = source._pinned_request(intent)
    source._check(conn, request)
    transition = _verify_transition(conn, intent, require_open=require_open)
    if transition is None or _read_source(conn, intent, request, transition) is None:
        raise PermissionError("source evidence unavailable")
    return transition


@dataclass(frozen=True, slots=True)
class RecordPreparation:
    """Selected current dependencies and their exact parent. No graph digest or write grant."""

    parent: RecordRevision
    source_intent: RecordPublicationIntent
    dependencies: AddDependencies


def _current_record_parent(
    conn: Connection[Any], space_id: str, expected_parent_revision_id: str | None
) -> RecordRevision:
    head = _read_head(conn, space_id)
    if expected_parent_revision_id is not None and (
        head is None or head.head_revision_id != expected_parent_revision_id
    ):
        raise KnowledgeStaleParentRevisionError(
            space_id=space_id,
            expected_parent_revision_id=expected_parent_revision_id,
            actual_head_revision_id=head.head_revision_id if head else None,
        )
    if head is None:
        raise PersistenceIntegrityError("missing record head")
    parent, step = _header(conn, space_id, head.head_revision_id)
    if (
        not isinstance(parent, RecordRevision)
        or parent.created_at != head.updated_at
        or not conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_graph_storage g
               WHERE g.space_id=%s AND g.record_backed AND NOT EXISTS (
                   SELECT FROM dungeonmind.knowledge_head_events e
                   WHERE e.space_id=g.space_id AND e.event_id>%s
               )""",
            (space_id, step),
        ).fetchone()
    ):
        raise PersistenceIntegrityError("invalid current record parent")
    return parent


def read_record_preparation(
    database: PostgresDatabase,
    *,
    space_id: str,
    expected_parent_revision_id: str,
    entity_ids: frozenset[str],
    evidence_ref_ids: frozenset[str],
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    authorize: Callable[[Connection[Any], AddLookup], bool],
) -> RecordPreparation:
    """Read only the named endpoints and evidence of one authorized native Add.

    A trusted caller must check access to the exact lookup in this snapshot.
    Missing IDs remain absent. The writer repeats access and dependency checks
    under lock, including collision checks for identities allocated by Core.
    """
    if not expected_parent_revision_id:
        raise PersistenceIntegrityError("missing preparation parent")
    lookup = AddLookup(
        space_id,
        expected_parent_revision_id,
        frozenset(entity_ids),
        frozenset(),
        frozenset(evidence_ref_ids),
    )
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, lookup) is not True:
            raise PermissionError("record preparation denied")
        transition = _verified_source(conn, space_id, source, source_intent)
        parent = _current_record_parent(conn, space_id, expected_parent_revision_id)
        return RecordPreparation(
            parent, source_intent, _dependencies(conn, lookup, transition, None)
        )


def _result(plan: RecordAdd, publication_id: str) -> KnowledgeProspectivePublicationResult:
    return KnowledgeProspectivePublicationResult(
        space_id=plan.revision.space_id,
        publication_id=publication_id,
        prospective_request_sha256=plan.revision.command_sha256,
        published_revision_id=plan.revision.revision_id,
        results=list(plan.bindings),
    )


@dataclass(frozen=True)
class RecordAddCommand:
    """Plan, dispatch and reconcile a creation with explicit access and evidence pins."""

    contribution: _Contribution
    dispositions: tuple[ContributionDisposition, ...]
    publication: GovernedPublicationIdentity
    publication_id: str
    domain_contract: DomainContractDescriptor
    semantic_profile: SemanticProfileDescriptorV2
    source: RecordSourceCommand
    source_intent: RecordPublicationIntent
    authorize: Callable[[Connection[Any], _Contribution], bool]
    # When a coordinator has reviewed a record parent, bind the complete
    # header on every plan, including locked dispatch and historical retry.
    expected_parent_header_sha256: str | None = None

    def _plan(self, conn: Connection[Any]) -> RecordAdd:
        contribution = self.contribution.model_copy(deep=True)
        if self.authorize(conn, contribution.model_copy(deep=True)) is not True:
            raise PermissionError("record creation denied")
        space = contribution.space_id
        source = _verified_source(conn, space, self.source, self.source_intent)
        rid = self.publication.expected_parent_revision_id
        parent, step = _header(conn, space, rid)
        if self.expected_parent_header_sha256 is not None and (
            not isinstance(parent, RecordRevision)
            or parent.header_sha256 != self.expected_parent_header_sha256
        ):
            raise PersistenceIntegrityError("reviewed record parent header mismatch")
        head = _read_head(conn, space)
        if head is None:
            raise PersistenceIntegrityError("missing publication head")
        historical = None if head.head_revision_id == rid else step
        return plan_record_add(
            parent=parent,
            prospective_contribution=contribution,
            dispositions=self.dispositions,
            publication=self.publication,
            publication_id=self.publication_id,
            domain_contract=self.domain_contract,
            semantic_profile=self.semantic_profile,
            read=lambda lookup: _dependencies(conn, lookup, source, historical),
        )

    def _pinned_plan(self, conn: Connection[Any], intent: RecordPublicationIntent) -> RecordAdd:
        plan = self._plan(conn)
        if RecordPublicationIntent.from_plan(self.publication_id, plan.revision) != intent:
            raise PersistenceIntegrityError("record creation differs from prepared intent")
        return plan

    def prepare(self, database: PostgresDatabase) -> RecordPublicationIntent:
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            plan = self._plan(conn)
            return RecordPublicationIntent.from_plan(self.publication_id, plan.revision)

    def dispatch(self, database: PostgresDatabase, intent: RecordPublicationIntent) -> None:
        plan: RecordAdd | None = None

        def check(conn: Connection[Any]) -> None:
            nonlocal plan
            plan = self._pinned_plan(conn, intent)

        def locked(
            conn: Connection[Any], parent: KnowledgeRevision | RecordRevision
        ) -> RecordAppend:
            if plan is None or parent.revision_id != plan.revision.parent_revision_id:
                raise PersistenceIntegrityError("record creation parent drift")
            result = _result(plan, self.publication_id)
            return RecordAppend(
                plan.revision, plan.rows, lambda c, _: _insert_prospective_result(c, result)
            )

        commit_record_append(
            database,
            intent=intent,
            expected_parent_revision_id=self.publication.expected_parent_revision_id,
            check_access=check,
            plan_locked=locked,
        )

    def read(
        self, database: PostgresDatabase, intent: RecordPublicationIntent
    ) -> KnowledgeProspectivePublicationResult | None:
        expected: KnowledgeProspectivePublicationResult | None = None

        def check(conn: Connection[Any]) -> None:
            nonlocal expected
            expected = _result(self._pinned_plan(conn, intent), self.publication_id)

        def verify(
            conn: Connection[Any], stored: RecordTransition
        ) -> KnowledgeProspectivePublicationResult:
            row = _read_result_row(conn, intent.space_id, intent.publication_id)
            if row is None or expected is None:
                raise PersistenceIntegrityError("missing prospective result")
            fingerprint = row.pop("record_fingerprint")
            row["results"] = row.pop("result_bindings")
            if (
                fingerprint != canonical_sha256(row)
                or fingerprint != canonical_sha256(expected.model_dump(mode="json"))
                or expected.published_revision_id != stored.revision.revision_id
            ):
                raise PersistenceIntegrityError("prospective result differs from prepared records")
            return expected

        return read_record_append(
            database, intent=intent, check_access=check, verify_companion=verify
        )
