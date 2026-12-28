"""Accepted record creations with a verified native source as evidence."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from psycopg import Connection

from dungeonmind.application.vnext.converted_passage import ConvertedPassageIntent
from dungeonmind.application.vnext.materialization import GovernedPublicationIdentity
from dungeonmind.application.vnext.native_source_admission import NativeSourceWriteParts
from dungeonmind.application.vnext.record_add import (
    AddDependencies,
    AddLookup,
    RecordAdd,
    plan_record_add,
)
from dungeonmind.application.vnext.record_document import DocumentPassageIntent, PdfPassageIntent
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.contracts.vnext.contribution import ContributionDisposition
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeSourceAdmissionReceiptV2,
)
from dungeonmind.contracts.vnext.prospective import (
    KnowledgeProspectivePublicationResult,
    ProspectiveKnowledgeContribution,
    ProspectiveKnowledgeContributionV2,
)
from dungeonmind.contracts.vnext.source import EvidenceRefV3
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_admission import RecordAdmissionUse
from .record_append import (
    RecordAppend,
    RecordTransition,
    _header,
    _verify_transition,
    commit_record_append,
    read_record_append,
)
from .record_converted_passage import ConvertedPassage, _use_converted_passage
from .record_document import RecordDocumentUse
from .record_extension_passage import RecordExtensionUse
from .record_head import _current_record_parent, _registered_header
from .record_pdf_support import RecordPdfUse
from .record_source import RecordSourceCommand, _read_source
from .vnext_knowledge import _insert_prospective_result, _read_head, _read_result_row

if TYPE_CHECKING:
    from .record_neighborhood import (
        RecordConnectedAdmission,
        RecordLinkAdmission,
        RecordTargetAdmission,
    )

_Source = (
    RecordSourceCommand | RecordAdmissionUse | RecordExtensionUse | RecordDocumentUse | RecordPdfUse
)
_SourceIntent = (
    RecordPublicationIntent | ConvertedPassageIntent | DocumentPassageIntent | PdfPassageIntent
)
_Verified = RecordTransition | ConvertedPassage | DocumentPassageIntent | PdfPassageIntent
_Contribution = ProspectiveKnowledgeContribution | ProspectiveKnowledgeContributionV2


class NativeSourceReceiptUnavailable(PermissionError):
    """The exact source has no active receipt."""


def _evidence_bodies(
    conn: Connection[Any], lookup: AddLookup, step: int | None
) -> dict[str, Any]:
    if not lookup.evidence_ids:
        return {}
    query = """
        SELECT record_id,body FROM dungeonmind.knowledge_record_versions
        WHERE space_id=%s AND kind='evidence' AND record_id=ANY(%s::text[])
    """
    params = (lookup.space_id, sorted(lookup.evidence_ids))
    if step is None:
        rows = conn.execute(query + " AND end_at IS NULL", params)
    else:
        rows = conn.execute(
            query + " AND int8range(start_at,end_at,'[)') @> %s::bigint", (*params, step)
        )
    return {row["record_id"]: row["body"] for row in rows}


def _membership(conn: Connection[Any], lookup: AddLookup, step: int | None) -> AddDependencies:
    if not lookup.entity_ids and not lookup.assertion_ids:
        return AddDependencies(lookup, frozenset(), frozenset(), ())

    query = """
        SELECT kind,record_id FROM dungeonmind.knowledge_record_versions
        WHERE space_id=%s AND (
            (kind='entities' AND record_id=ANY(%s::text[]))
            OR (kind='assertions' AND record_id=ANY(%s::text[]))
        )
    """
    params = (lookup.space_id, sorted(lookup.entity_ids), sorted(lookup.assertion_ids))
    if step is None:
        rows = conn.execute(query + " AND end_at IS NULL", params)
    else:
        rows = conn.execute(
            query + " AND int8range(start_at,end_at,'[)') @> %s::bigint", (*params, step)
        )
    found: dict[str, set[str]] = {"entities": set(), "assertions": set()}
    for row in rows:
        found[row["kind"]].add(row["record_id"])
    return AddDependencies(lookup, frozenset(found["entities"]), frozenset(found["assertions"]), ())


def _dependencies(
    conn: Connection[Any],
    lookup: AddLookup,
    source: _Verified,
    step: int | None,
    admission: _Source,
) -> AddDependencies:
    """Use current keys for an ordinary edit and exact historical membership for recovery."""

    if isinstance(
        admission, (RecordAdmissionUse, RecordExtensionUse)
    ) and lookup.evidence_ids != frozenset({admission.selection.evidence_ref_id}):
        raise PermissionError("dependent edit must cite exactly the selected passage")

    if (
        isinstance(admission, RecordDocumentUse)
        and lookup.evidence_ids != admission.evidence_ref_ids
    ):
        raise PermissionError("dependent edit must cite exactly the selected document passages")

    evidence = []
    bodies = _evidence_bodies(conn, lookup, step)
    for key, body in sorted(bodies.items()):
        if isinstance(source, ConvertedPassage):
            if (
                key != source.intent.evidence_ref_id
                or canonical_sha256(EvidenceRefV3.model_validate(body).model_dump(mode="json"))
                != source.intent.evidence_sha256
            ):
                raise PersistenceIntegrityError("evidence differs from converted source")
        elif isinstance(source, RecordTransition) and source.opened.get(("evidence", key)) != (
            None,
            canonical_sha256(body),
        ):
            raise PersistenceIntegrityError("evidence differs from verified source")
        evidence.append(EvidenceRefV3.model_validate(body))
    if isinstance(source, (DocumentPassageIntent, PdfPassageIntent)):
        accepted = {
            item.evidence_ref_id: canonical_sha256(item.model_dump(mode="json"))
            for item in evidence
            if item.evidence_role == "support" and item.can_open_source and item.can_highlight_span
        }
        if (
            accepted.keys() != lookup.evidence_ids
            or canonical_sha256(accepted) != source.evidence_sha256
        ):
            raise PersistenceIntegrityError("document evidence differs from selection")
    matched = _membership(conn, lookup, step)
    return AddDependencies(lookup, matched.entity_ids, matched.assertion_ids, tuple(evidence))


def _verified_source(
    conn: Connection[Any],
    space: str,
    source: RecordSourceCommand,
    intent: RecordPublicationIntent,
    *,
    require_open: bool = False,
) -> tuple[RecordTransition, NativeSourceAdmissionReceiptV2, NativeSourceWriteParts]:
    if intent.space_id != space:
        raise PersistenceIntegrityError("foreign source admission")
    request, parts = source._pinned_source(intent)
    source._check(conn, request)
    transition = _verify_transition(conn, intent, require_open=require_open)
    if transition is None:
        raise NativeSourceReceiptUnavailable("source evidence unavailable")
    receipt = _read_source(conn, intent, request, transition)
    if receipt is None:
        raise NativeSourceReceiptUnavailable("source evidence unavailable")
    return transition, receipt, parts


def _edit_source(
    conn: Connection[Any],
    space: str,
    revision: str,
    source: _Source,
    intent: _SourceIntent,
    *,
    publication_id: str | None = None,
) -> _Verified:
    if isinstance(source, RecordPdfUse) or isinstance(intent, PdfPassageIntent):
        if (
            not isinstance(source, RecordPdfUse)
            or not isinstance(intent, PdfPassageIntent)
            or intent.space_id != space
            or intent.parent_revision_id != revision
            or type(intent.source_epoch) is not int
            or source._verify(conn, publication_id=publication_id) != intent
        ):
            raise PersistenceIntegrityError("PDF support differs from reviewed selection")
        return intent
    if isinstance(source, RecordDocumentUse) or isinstance(intent, DocumentPassageIntent):
        if (
            not isinstance(source, RecordDocumentUse)
            or not isinstance(intent, DocumentPassageIntent)
            or intent.space_id != space
            or intent.parent_revision_id != revision
            or type(intent.source_epoch) is not int
            or source._verify(conn, publication_id=publication_id) != intent
        ):
            raise PersistenceIntegrityError("document differs from reviewed selection")
        return intent
    if isinstance(intent, ConvertedPassageIntent):
        if not isinstance(source, RecordAdmissionUse):
            raise PersistenceIntegrityError("converted passage requires an existing selection")
        return _use_converted_passage(conn, space, revision, source, intent)
    if isinstance(source, (RecordAdmissionUse, RecordExtensionUse)):
        return source._transition(conn, space, revision, intent)
    transition, _, _ = _verified_source(conn, space, source, intent)
    return transition


@dataclass(frozen=True, slots=True)
class RecordPreparation:
    """Selected current dependencies and their exact parent. No write grant."""

    parent: KnowledgeRevision | RecordRevision
    source_intent: _SourceIntent
    dependencies: AddDependencies


def read_record_preparation(
    database: PostgresDatabase,
    *,
    space_id: str,
    expected_parent_revision_id: str,
    entity_ids: frozenset[str],
    evidence_ref_ids: frozenset[str],
    source: _Source,
    source_intent: _SourceIntent,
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
        transition = _edit_source(
            conn, space_id, expected_parent_revision_id, source, source_intent
        )
        if isinstance(transition, (ConvertedPassage, DocumentPassageIntent, PdfPassageIntent)):
            parent, _ = _registered_header(conn, space_id, expected_parent_revision_id)
        else:
            parent = _current_record_parent(conn, space_id, expected_parent_revision_id)
        return RecordPreparation(
            parent, source_intent, _dependencies(conn, lookup, transition, None, source)
        )


def read_native_source_preparation(
    database: PostgresDatabase,
    *,
    entity_ids: frozenset[str],
    source: RecordSourceCommand,
    source_intent: RecordPublicationIntent,
    authorize: Callable[[Connection[Any], AddLookup, NativeSourceAdmissionReceiptV2], bool],
) -> tuple[RecordPreparation, NativeSourceAdmissionReceiptV2]:
    """Read an exact native receipt and the current edit dependencies together.

    The source command authorizes the admission. The caller checks the exact
    dependency lookup against the verified receipt before Core reads its rows.
    """
    space = source_intent.space_id
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        transition, receipt, _ = _verified_source(conn, space, source, source_intent)
        revision = transition.revision.revision_id
        lookup = AddLookup(
            space,
            revision,
            frozenset(entity_ids),
            frozenset(),
            frozenset(binding.evidence_ref_id for binding in receipt.bindings),
        )
        if authorize(conn, lookup, receipt.model_copy(deep=True)) is not True:
            raise PermissionError("record preparation denied")
        parent, _ = _registered_header(
            conn, space, revision, verified_header=(transition.revision, transition.event_id)
        )
        dependencies = _dependencies(conn, lookup, transition, None, source)
        return RecordPreparation(parent, source_intent, dependencies), receipt


def _result(plan: RecordAdd, publication_id: str) -> KnowledgeProspectivePublicationResult:
    return KnowledgeProspectivePublicationResult(
        space_id=plan.revision.space_id,
        publication_id=publication_id,
        prospective_request_sha256=plan.revision.command_sha256,
        published_revision_id=plan.revision.revision_id,
        results=list(plan.bindings),
    )


def _verify_result(
    conn: Connection[Any],
    intent: RecordPublicationIntent,
    stored: RecordTransition,
    expected: KnowledgeProspectivePublicationResult,
) -> KnowledgeProspectivePublicationResult:
    row = _read_result_row(conn, intent.space_id, intent.publication_id)
    if row is None:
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


@dataclass(frozen=True, slots=True)
class WithdrawnRecordCommit:
    """Historical result for the authorized coordinator. No source bindings or visible facts."""

    publication: RecordPublicationIntent
    result: KnowledgeProspectivePublicationResult
    withdrawal_epoch: int


@dataclass(frozen=True)
class RecordAddCommand:
    """Plan, dispatch and reconcile a creation with explicit access and evidence pins."""

    contribution: _Contribution
    dispositions: tuple[ContributionDisposition, ...]
    publication: GovernedPublicationIdentity
    publication_id: str
    domain_contract: DomainContractDescriptor
    semantic_profile: SemanticProfileDescriptorV2
    source: _Source
    source_intent: _SourceIntent
    authorize: Callable[[Connection[Any], _Contribution], bool]
    # When a coordinator has reviewed a record parent, bind the complete
    # header on every plan, including locked dispatch and historical retry.
    expected_parent_header_sha256: str | None = None
    link_admission: (
        RecordLinkAdmission | RecordConnectedAdmission | RecordTargetAdmission | None
    ) = None

    def _check_access(self, conn: Connection[Any], contribution: _Contribution) -> None:
        if self.authorize(conn, contribution.model_copy(deep=True)) is not True:
            raise PermissionError("record creation denied")

    def _authorized_contribution(self, conn: Connection[Any]) -> _Contribution:
        contribution = self.contribution.model_copy(deep=True)
        self._check_access(conn, contribution)
        return contribution

    def _checked_source(self, conn: Connection[Any], space: str) -> _Verified:
        return _edit_source(
            conn,
            space,
            self.publication.expected_parent_revision_id,
            self.source,
            self.source_intent,
            publication_id=self.publication_id,
        )

    def _plan(self, conn: Connection[Any]) -> RecordAdd:
        contribution = self._authorized_contribution(conn)
        source = self._checked_source(conn, contribution.space_id)
        return self._plan_against(conn, contribution, source)

    def _dependency_parent(
        self, conn: Connection[Any], space: str, source: _Verified
    ) -> tuple[KnowledgeRevision | RecordRevision, int | None]:
        rid = self.publication.expected_parent_revision_id
        parent: KnowledgeRevision | RecordRevision
        if (
            isinstance(source, RecordTransition)
            and source.revision.space_id == space
            and source.revision.revision_id == rid
        ):
            parent, step = source.revision, source.event_id
        else:
            parent, step = _header(conn, space, rid)
        self._check_dependency_parent(parent, source)
        head = _read_head(conn, space)
        if head is None:
            raise PersistenceIntegrityError("missing publication head")
        historical = None if head.head_revision_id == rid else step
        return parent, historical

    def _check_dependency_parent(
        self, parent: KnowledgeRevision | RecordRevision, source: _Verified
    ) -> None:
        if isinstance(source, (ConvertedPassage, DocumentPassageIntent, PdfPassageIntent)):
            proof = (
                source
                if isinstance(source, (DocumentPassageIntent, PdfPassageIntent))
                else source.intent
            )
            if (
                self.expected_parent_header_sha256 is not None
                or canonical_sha256(parent.model_dump(mode="json")) != proof.parent_envelope_sha256
            ):
                raise PersistenceIntegrityError("dependent edit requires one exact parent proof")
        elif (
            isinstance(self.source, (RecordAdmissionUse, RecordExtensionUse))
            and self.expected_parent_header_sha256 is None
        ):
            raise PersistenceIntegrityError("dependent edit requires a reviewed parent header")
        if self.expected_parent_header_sha256 is not None and (
            not isinstance(parent, RecordRevision)
            or parent.header_sha256 != self.expected_parent_header_sha256
        ):
            raise PersistenceIntegrityError("reviewed record parent header mismatch")

    def _plan_against(
        self,
        conn: Connection[Any],
        contribution: _Contribution,
        source: _Verified,
        *,
        locked_parent: KnowledgeRevision | RecordRevision | None = None,
    ) -> RecordAdd:
        if locked_parent is None:
            parent, historical = self._dependency_parent(conn, contribution.space_id, source)
        else:
            self._check_dependency_parent(locked_parent, source)
            parent, historical = locked_parent, None
        return plan_record_add(
            parent=parent,
            prospective_contribution=contribution,
            dispositions=self.dispositions,
            publication=self.publication,
            publication_id=self.publication_id,
            domain_contract=self.domain_contract,
            semantic_profile=self.semantic_profile,
            read=lambda lookup: _dependencies(conn, lookup, source, historical, self.source),
        )

    def _check_intent(self, plan: RecordAdd, intent: RecordPublicationIntent) -> None:
        if RecordPublicationIntent.from_plan(self.publication_id, plan.revision) != intent:
            raise PersistenceIntegrityError("record creation differs from prepared intent")

    def prepare(self, database: PostgresDatabase) -> RecordPublicationIntent:
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            plan = self._plan(conn)
            return RecordPublicationIntent.from_plan(self.publication_id, plan.revision)

    def prepare_with_readback(
        self, database: PostgresDatabase
    ) -> tuple[RecordPublicationIntent, Callable[[], KnowledgeProspectivePublicationResult | None]]:
        """Prepare an exact append and bind an independent result read to that plan."""
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            contribution = self._authorized_contribution(conn)
            source = self._checked_source(conn, contribution.space_id)
            plan = self._plan_against(conn, contribution, source)
            intent = RecordPublicationIntent.from_plan(self.publication_id, plan.revision)
            expected = _result(plan, self.publication_id)
            parent, dependencies = plan.parent, plan.dependencies

        def check(conn: Connection[Any]) -> None:
            self._check_access(conn, contribution)
            source = self._checked_source(conn, intent.space_id)
            current, step = self._dependency_parent(conn, intent.space_id, source)
            # The immutable plan is usable only with the same parent and inputs.
            # Access and source authority are checked anew on the reader's snapshot.
            if current != parent or (
                _dependencies(conn, dependencies.lookup, source, step, self.source) != dependencies
            ):
                raise PersistenceIntegrityError("record readback dependencies differ from plan")

        def verify(
            conn: Connection[Any], stored: RecordTransition
        ) -> KnowledgeProspectivePublicationResult:
            return _verify_result(conn, intent, stored, expected).model_copy(deep=True)

        def read() -> KnowledgeProspectivePublicationResult | None:
            return read_record_append(
                database, intent=intent, check_access=check, verify_companion=verify
            )

        return intent, read

    def dispatch(self, database: PostgresDatabase, intent: RecordPublicationIntent) -> None:
        if (intent.space_id, intent.publication_id) != (
            self.contribution.space_id, self.publication_id
        ):
            raise PersistenceIntegrityError("record creation differs from prepared intent")
        authorized: tuple[_Contribution, _Verified] | None = None
        planned_new_child = False

        def check(conn: Connection[Any]) -> None:
            nonlocal authorized
            contribution = self._authorized_contribution(conn)
            authorized = contribution, self._checked_source(conn, contribution.space_id)

        def build(
            conn: Connection[Any],
            parent: KnowledgeRevision | RecordRevision | None = None,
        ) -> RecordAdd:
            if authorized is None:
                raise PersistenceIntegrityError("missing authorized creation inputs")
            contribution, source = authorized
            plan = self._plan_against(conn, contribution, source, locked_parent=parent)
            self._check_intent(plan, intent)
            return plan

        def locked(
            conn: Connection[Any], parent: KnowledgeRevision | RecordRevision
        ) -> RecordAppend:
            nonlocal planned_new_child
            plan = build(conn, parent)
            planned_new_child = True
            if self.link_admission is not None:
                self.link_admission.check_locked(
                    conn, plan, self.domain_contract, self.semantic_profile
                )
            result = _result(plan, self.publication_id)
            return RecordAppend(
                plan.revision, plan.rows, lambda c, _: _insert_prospective_result(c, result)
            )

        def verify_locked(conn: Connection[Any], _stored: RecordTransition) -> None:
            # A replay may target a historical parent. Check its original
            # dependencies and exact intent without granting a new append.
            if not planned_new_child:
                build(conn)

        commit_record_append(
            database,
            intent=intent,
            expected_parent_revision_id=self.publication.expected_parent_revision_id,
            check_access=check,
            plan_locked=locked,
            verify_locked_transition=verify_locked,
        )

    def read(
        self, database: PostgresDatabase, intent: RecordPublicationIntent
    ) -> KnowledgeProspectivePublicationResult | None:
        expected: KnowledgeProspectivePublicationResult | None = None

        def check(conn: Connection[Any]) -> None:
            nonlocal expected
            plan = self._plan(conn)
            self._check_intent(plan, intent)
            expected = _result(plan, self.publication_id)

        def verify(
            conn: Connection[Any], stored: RecordTransition
        ) -> KnowledgeProspectivePublicationResult:
            if expected is None:
                raise PersistenceIntegrityError("missing prospective plan")
            return _verify_result(conn, intent, stored, expected)

        return read_record_append(
            database, intent=intent, check_access=check, verify_companion=verify
        )

    def read_withdrawn_commit(
        self,
        database: PostgresDatabase,
        *,
        source_receipt: NativeSourceAdmissionReceiptV1 | NativeSourceAdmissionReceiptV2,
    ) -> WithdrawnRecordCommit | None:
        """Reconcile a prior publication only after the original source was withdrawn.

        Absence of the change is not authority to dispatch. No active-source
        read, preparation or writer may use this recovery path.
        """
        receipt = source_receipt.model_copy(deep=True)
        with database.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            contribution = self._authorized_contribution(conn)
            pin = self.source_intent
            if pin.space_id != contribution.space_id:
                raise PersistenceIntegrityError("foreign source admission")
            source: _Verified | None
            if isinstance(pin, PdfPassageIntent) or isinstance(self.source, RecordPdfUse):
                raise PermissionError("a text receipt cannot recover PDF support")
            if isinstance(pin, DocumentPassageIntent) or isinstance(self.source, RecordDocumentUse):
                if (
                    not isinstance(pin, DocumentPassageIntent)
                    or not isinstance(self.source, RecordDocumentUse)
                    or type(pin.source_epoch) is not int
                    or pin.parent_revision_id != self.publication.expected_parent_revision_id
                    or self.source._verify(conn, receipt) != pin
                ):
                    raise PersistenceIntegrityError("withdrawn document differs from review")
                source = pin
            elif isinstance(pin, ConvertedPassageIntent):
                if not isinstance(self.source, RecordAdmissionUse) or not isinstance(
                    receipt, NativeSourceAdmissionReceiptV1
                ):
                    raise PersistenceIntegrityError("expected converted passage and v1 journal")
                source = _use_converted_passage(
                    conn,
                    contribution.space_id,
                    self.publication.expected_parent_revision_id,
                    self.source,
                    pin,
                    withdrawn_receipt=receipt,
                )
            elif isinstance(self.source, RecordExtensionUse):
                source = self.source._transition(
                    conn,
                    contribution.space_id,
                    self.publication.expected_parent_revision_id,
                    pin,
                    withdrawn_receipt=receipt,
                )
            elif not isinstance(receipt, NativeSourceAdmissionReceiptV2):
                raise PersistenceIntegrityError("expected record source journal")
            elif isinstance(self.source, RecordAdmissionUse):
                source = self.source._transition(
                    conn,
                    contribution.space_id,
                    self.publication.expected_parent_revision_id,
                    pin,
                    withdrawn_receipt=receipt,
                )
            else:
                request = self.source._pinned_request(pin)
                self.source._check(conn, request)
                source = _verify_transition(conn, pin)
                if source is None:
                    raise PersistenceIntegrityError("missing source publication")
                # None from _read_source is meaningful only after the transition,
                # original receipt, bytes and span proofs have all been checked.
                if _read_source(conn, pin, request, source, expected_receipt=receipt) is not None:
                    raise PermissionError("source is still active")
            row = conn.execute(
                """SELECT source_authority_epoch
                   FROM dungeonmind.knowledge_native_source_withdrawals
                   WHERE space_id=%s AND source_artifact_id=%s AND source_revision_id=%s""",
                (pin.space_id, receipt.source_artifact_id, receipt.source_revision_id),
            ).fetchone()
            if row is None or row["source_authority_epoch"] <= receipt.source_authority_epoch:
                raise PersistenceIntegrityError("invalid source withdrawal epoch")
            if isinstance(
                self.source, (RecordAdmissionUse, RecordExtensionUse, RecordDocumentUse)
            ) and (self.source.selection.source_epoch >= row["source_authority_epoch"]):
                raise PersistenceIntegrityError("passage was not admitted before withdrawal")
            plan = self._plan_against(conn, contribution, source)
            intent = RecordPublicationIntent.from_plan(self.publication_id, plan.revision)
            stored = _verify_transition(conn, intent)
            if stored is None:
                return None
            result = _verify_result(conn, intent, stored, _result(plan, self.publication_id))
            return WithdrawnRecordCommit(intent, result, row["source_authority_epoch"])
