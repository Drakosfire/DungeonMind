"""Exact-pin search and claim reads over sealed PostgreSQL projections."""

from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, cast

from psycopg import Connection, sql
from pydantic import TypeAdapter

from dungeonmind.application.vnext._read_artifact import (
    _decode_authenticated_fact_rows,
    _DecodedFacts,
)
from dungeonmind.application.vnext._selective_read_proof import (
    SOURCE_SUPPORT_DIRECTORY,
    SOURCE_SUPPORT_PAGE,
    SOURCE_SUPPORT_PAGE_SIZE,
    SUBJECT_ASSERTION_COUNT,
    SUBJECT_ASSERTION_PARTITION,
    SelectiveReadProof,
    event_partition_matches,
    open_selective_read_proof,
    source_support_key,
    verify_selective_buckets,
    verify_selective_records,
)
from dungeonmind.application.vnext.admission import (
    AlwaysAdmitPolicy,
    DomainAdmissionPolicy,
    evidence_refs_pass,
    has_support_evidence,
    predicate_value_kind_allowed,
    visibility_visible,
)
from dungeonmind.application.vnext.builder import _parse_revision_identity, _parse_visibility
from dungeonmind.application.vnext.entity_reads import (
    CompleteEntityLookupResult,
    EntityClaimsResult,
    EntityReadService,
)
from dungeonmind.application.vnext.event_passage_reads import (
    MAX_EVENT_PASSAGE_ASSERTION_EVIDENCE,
    MAX_EVENT_PASSAGE_PAGES,
    MAX_EVENT_PASSAGE_SUBJECT_ASSERTIONS,
    MAX_EVENT_PASSAGE_SUBJECTS,
    EventPassage,
    EventPassageRequest,
    EventPassageResult,
    EventPassageTerms,
    _bounded_passages,
    _event_labels,
    _placement,
)
from dungeonmind.application.vnext.evidence_reads import (
    AssertionEvidenceResult,
    EvidenceReadService,
)
from dungeonmind.application.vnext.frozen_json import FrozenDict
from dungeonmind.application.vnext.native_source_access import (
    NativeTextSourceAccessContext,
    NativeTextSourceMembership,
    _contract_visibility_visible,
    _eligible_evidence,
    _metadata_allowed,
    _verified_source_domain,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.records import (
    ParsedAssertion,
    ParsedEntity,
    ParsedEntityRefValue,
    ParsedEvidenceRef,
    ParsedIdentityAlias,
)
from dungeonmind.application.vnext.search import (
    SearchReadService,
    SearchResult,
    _require_limit,
    _require_query,
)
from dungeonmind.application.vnext.search_normalize import tokenize_search_text
from dungeonmind.contracts.semantic_profile import SemanticProfileRef
from dungeonmind.contracts.vnext.common import ScopeBinding, VisibilityRequirement
from dungeonmind.contracts.vnext.domain import (
    DomainContractDescriptor,
    DomainContractRef,
    SemanticProfileDescriptorV2,
)
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError, PersistenceUnavailableError

from ._selective_fact_cache import Fact, SelectiveFactCache
from ._selective_query_facts import _SelectiveQueryFacts
from ._selective_revision import _fetch, _load_activation
from ._selective_search_rank import read_bounded_search
from .database import PostgresDatabase
from .selective_native_sources import _read_membership, _source_context
from .vnext_knowledge import SCHEMA
from .vnext_sources import PostgresNativeSourceEvidenceRepository

_PARTITION_SCOPE = TypeAdapter(list[ScopeBinding])
_PARTITION_VISIBILITY = TypeAdapter(VisibilityRequirement)


@dataclass(frozen=True, slots=True)
class RetainedSelectiveQuery:
    """Verified immutable facts retained by the composer before its query closes."""

    _complete: Mapping[str, KnowledgeReadContext[_SelectiveQueryFacts]]
    _claims: Mapping[str, KnowledgeReadContext[_SelectiveQueryFacts]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def get_complete_entity(self, entity_id: str) -> CompleteEntityLookupResult:
        """Repeat ordinary complete-entity admission for a captured query entity."""
        context = self._complete.get(entity_id)
        if context is None:
            raise PersistenceIntegrityError("entity was not captured by the selective query")
        return EntityReadService().get_complete_entity(context, entity_id)

    def get_entity_claim(self, entity_id: str) -> EntityClaimsResult:
        """Reauthorize claims for an entity captured during discovery."""
        context = self._claims.get(entity_id) or self._complete.get(entity_id)
        if context is None:
            raise PersistenceIntegrityError(
                "entity claims were not captured by the selective query"
            )
        return EntityReadService().get_entity_claims(context, (entity_id,))[0]

    def get_assertions_evidence(
        self, assertion_ids: Sequence[str],
    ) -> tuple[AssertionEvidenceResult, ...]:
        """Build ordered exact evidence from the query's already verified facts."""
        if not assertion_ids:
            return ()
        contexts = tuple({
            id(context): context
            for captures in (self._complete, self._claims)
            for context in captures.values()
        }.values())
        preferred = next((
            context for context in contexts
            if all(context.parsed.get_assertion(key) is not None for key in assertion_ids)
        ), None)
        if preferred is not None:
            return EvidenceReadService().get_assertions_evidence(preferred, assertion_ids)
        return self._read_across_waves(contexts, assertion_ids)

    @staticmethod
    def _read_across_waves(
        contexts: Sequence[KnowledgeReadContext[_SelectiveQueryFacts]],
        assertion_ids: Sequence[str],
    ) -> tuple[AssertionEvidenceResult, ...]:
        if not contexts:
            raise PersistenceIntegrityError("no entity facts were captured by the query")
        assertions = {}
        for key in dict.fromkeys(assertion_ids):
            for context in contexts:
                row = context.parsed.get_assertion(key)
                if row is not None:
                    assertions[key] = row
                    break
            else:
                raise PersistenceIntegrityError("assertion was not captured by the selective query")
        evidence = {}
        entities = {}
        for context in contexts:
            evidence.update(context.parsed._evidence)
            entities.update(context.parsed._entities)
        required_entities = {row.subject_entity_id for row in assertions.values()}
        required_entities.update(
            row.value.entity_id for row in assertions.values()
            if isinstance(row.value, ParsedEntityRefValue)
        )
        required_evidence = {
            key for row in assertions.values() for key in row.metadata.evidence_ref_ids
        }
        retained = contexts[0]
        facts = _SelectiveQueryFacts.from_decoded(
            retained.parsed.identity,
            _DecodedFacts(
                entities=tuple(entities[key] for key in required_entities),
                assertions=tuple(assertions.values()),
                aliases=(),
                evidence=tuple(evidence[key] for key in required_evidence),
            ),
            {},
        )
        context = KnowledgeReadContext(
            parsed=facts,
            request=retained.request,
            domain_contract=retained.domain_contract,
            semantic_profile=retained.semantic_profile,
            domain_policy=retained.domain_policy,
            source_reader=retained.source_reader,
        )
        return EvidenceReadService().get_assertions_evidence(context, assertion_ids)


class SelectiveQueryRead:
    """Scoped operations on one verified projection and coherent source view."""

    def __init__(
        self,
        connection: Connection[Any],
        revision: KnowledgeRevision,
        proof: SelectiveReadProof,
        request: ProjectionRequest | ProjectionRequestV2,
        domain_contract: DomainContractDescriptor,
        semantic_profile: SemanticProfileDescriptorV2,
        domain_policy: DomainAdmissionPolicy,
        source_context: NativeTextSourceAccessContext,
        fact_cache: SelectiveFactCache | None = None,
        *,
        _verified_evidence: Mapping[str, ParsedEvidenceRef] | None = None,
    ) -> None:
        self._connection = connection
        self._revision = revision
        self._proof = proof
        self._request = request.model_copy(deep=True)
        self._domain = domain_contract.model_copy(deep=True)
        self._profile = semantic_profile.model_copy(deep=True)
        self._policy = domain_policy
        self._source_context = source_context
        self._fact_cache = fact_cache
        self._verified_evidence = _verified_evidence
        self._pin = (revision.space_id, revision.revision_id)
        self._closed = False
        self._complete: dict[str, KnowledgeReadContext[_SelectiveQueryFacts]] = {}
        self._claims: dict[str, KnowledgeReadContext[_SelectiveQueryFacts]] = {}

    def search_entities(self, query: str, *, limit: int = 20) -> SearchResult:
        """Read sealed predicate, term and lexical postings before ordinary search."""
        raw, normalized = _require_query(query)
        limit = _require_limit(limit)
        postings = {}
        for family, keys in (
            ("predicate", (normalized,)),
            ("term", (normalized,)),
            ("lexical", tuple(dict.fromkeys(tokenize_search_text(normalized)))),
        ):
            for key, values in zip(keys, self._buckets(family, keys), strict=True):
                postings[family, key] = frozenset(values)
        assertion_ids = {identity for values in postings.values() for identity in values}

        def read_wave(
            subjects: set[str], buckets: Mapping[tuple[str, str], tuple[str, ...]],
        ) -> SearchResult:
            selected = {identity for values in buckets.values() for identity in values}
            context = self._context(
                selected, entity_ids={raw} if raw in subjects else set(), postings=buckets,
            )
            return SearchReadService().search_entities(context, query, limit=limit)

        if type(self._policy) is AlwaysAdmitPolicy and 0 < limit < 128 and len(assertion_ids) > 256:
            return read_bounded_search(
                raw_query=raw,
                normalized_query=normalized,
                limit=limit,
                exact_entity_exists=raw in self._proof.records["entities"],
                postings=postings,
                subject_assertions=self._verified_search_subjects(assertion_ids),
                read_wave=read_wave,
            )
        return read_wave({raw}, {key: tuple(sorted(values)) for key, values in postings.items()})

    def _verified_search_subjects(self, assertion_ids: set[str]) -> dict[str, set[str]]:
        # Fast assignments from JSONB are a hint. Each assignment must be backed
        # by the exact assertion directory and the publisher's sealed subject posting.
        if not assertion_ids <= self._proof.records["assertions"].keys():
            raise PersistenceIntegrityError("selective search posting references an unknown claim")
        rows = self._connection.execute(
            sql.SQL("""
                SELECT key, value->>'subject_entity_id' AS subject
                FROM {}.selective_read_records
                WHERE space_id=%s AND revision_id=%s AND family='assertions' AND key=ANY(%s)
            """).format(sql.Identifier(SCHEMA)),
            (*self._pin, sorted(assertion_ids)),
        ).fetchall()
        if len(rows) != len(assertion_ids) or {row["key"] for row in rows} != assertion_ids:
            raise PersistenceIntegrityError("selective search subject assignments are incomplete")
        by_subject: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            subject = row["subject"]
            if not isinstance(subject, str) or subject not in self._proof.records["entities"]:
                raise PersistenceIntegrityError("selective search subject is invalid")
            by_subject[subject].add(row["key"])
        subjects = tuple(sorted(by_subject))
        for subject, certified in zip(subjects, self._buckets("subject", subjects), strict=True):
            if not by_subject[subject] <= set(certified):
                raise PersistenceIntegrityError("selective search subject assignment seal mismatch")
        return dict(by_subject)

    def get_complete_entities(
        self, entity_ids: Sequence[str],
    ) -> tuple[CompleteEntityLookupResult, ...]:
        """Fetch the complete subject, incoming relationship and alias closures."""
        context = self._entity_context(entity_ids, include_aliases=True)
        results = EntityReadService().get_complete_entities(context, entity_ids)
        self._complete.update(dict.fromkeys(entity_ids, context))
        return results

    def get_entity_claims(self, entity_ids: Sequence[str]) -> tuple[EntityClaimsResult, ...]:
        """Fetch the exact subject and incoming claim closures for discovery."""
        context = self._entity_context(entity_ids, include_aliases=False)
        results = EntityReadService().get_entity_claims(context, entity_ids)
        self._claims.update(dict.fromkeys(entity_ids, context))
        return results

    def _entity_context(
        self, entity_ids: Sequence[str], *, include_aliases: bool,
    ) -> KnowledgeReadContext[_SelectiveQueryFacts]:
        keys = tuple(dict.fromkeys(entity_ids))
        assertion_ids = self._posting_ids("subject", keys)
        assertion_ids.update(
            entry[0] for bucket in self._buckets("incoming", keys) for entry in bucket
        )
        return self._context(
            assertion_ids,
            entity_ids=set(keys),
            alias_ids=self._posting_ids("aliases", keys) if include_aliases else None,
        )

    def retain_complete_facts(self) -> RetainedSelectiveQuery:
        """Release the projection transaction before handling controller input."""
        self._assert_open()
        return RetainedSelectiveQuery(
            MappingProxyType(self._complete.copy()), MappingProxyType(self._claims.copy()),
        )

    def get_assertions_evidence(
        self, assertion_ids: Sequence[str],
    ) -> tuple[AssertionEvidenceResult, ...]:
        """Evaluate exact assertion membership and support through ordinary admission."""
        context = self._context(set(assertion_ids))
        return EvidenceReadService().get_assertions_evidence(context, assertion_ids)

    def _buckets(self, family: str, keys: Sequence[str]) -> list[list[Any]]:
        self._assert_open()
        requested = tuple(dict.fromkeys(keys))
        fetched = dict(_fetch(
            self._connection, self._pin, "selective_read_buckets", family, requested,
        ))
        rows = [(key, fetched.get(key, [])) for key in requested]
        if any(not isinstance(value, list) for _, value in rows):
            raise PersistenceIntegrityError("selective posting bucket is not an array")
        verify_selective_buckets(self._proof, family, requested, rows)
        return [value for _, value in rows]

    def _read_event_passages(self, request: EventPassageRequest) -> EventPassageResult:
        """Read only scoped postings and reapply policy in the current read scope."""
        self._assert_open()
        request = EventPassageRequest.model_validate(request.model_dump())
        if request.graph_revision_id != self._revision.revision_id:
            raise ValueError("event passage Graph pin does not match the read scope")
        terms = request.terms
        if (
            not predicate_value_kind_allowed(
                terms.placement_predicate, "entity_ref", semantic_profile=self._profile,
            )
            or not predicate_value_kind_allowed(
                terms.label_predicate, "literal", semantic_profile=self._profile,
            )
            or terms.observed_claim_mode not in self._domain.claim_modes
            or terms.temporal_schema not in self._domain.temporal_extension_schemas
        ):
            raise ValueError("event passage terms are outside the pinned descriptors")

        context = self._source_context
        view = context.source_view
        lookup = getattr(view, "get_native_span_metadata", None)
        if lookup is None:
            raise PersistenceUnavailableError("event passage requires native span metadata")
        pins = {
            source_support_key(pin.source_artifact_id, pin.source_revision_id): pin
            for pin in request.sources
        }
        if len(pins) != len(request.sources):
            raise ValueError("event passage source pins must be unique")
        metadata = view.get_native_metadata_snapshot(
            artifact_ids=[pin.source_artifact_id for pin in pins.values()],
            revision_ids=[pin.source_revision_id for pin in pins.values()],
        ).provenance
        for pin in pins.values():
            artifact = metadata.get_artifact(pin.source_artifact_id)
            revision = metadata.get_revision(pin.source_revision_id)
            if (
                artifact is None or revision is None
                or artifact.status != "active"
                or artifact.current_revision_id != pin.source_revision_id
                or revision.source_artifact_id != pin.source_artifact_id
                or revision.content_sha256 != pin.content_sha256
                or revision.body_storage != "dm_native_utf8_body_v1"
                or not _contract_visibility_visible(
                    artifact, audience=context.audience_labels,
                    declared_labels=context.declared_visibility_labels,
                )
                or any(item.schema_term not in context.source_annotation_schemas
                       for item in artifact.domain_metadata)
            ):
                raise ValueError("event passage source pin is unavailable")

        custom_policy = type(self._policy) is not AlwaysAdmitPolicy
        postings, complete = self._source_support(
            tuple(pins), terms=terms, max_pages=None if custom_policy else MAX_EVENT_PASSAGE_PAGES,
        )
        if custom_policy:
            admitted = self._admit_event_assertions({key for _, key, _ in postings})
            allowed = tuple(posting for posting in postings if posting[1] in admitted)
            posting_limit = MAX_EVENT_PASSAGE_PAGES * SOURCE_SUPPORT_PAGE_SIZE
            complete &= len(allowed) <= posting_limit
            postings = allowed[:posting_limit]
        matches = {
            fact.assertion_id: fact
            for fact in cast(tuple[ParsedAssertion, ...], self._decoded(
                "assertions", {assertion_id for _, assertion_id, _ in postings},
            ))
            if _placement(fact, terms)
        }
        source_ranks = {
            source_support_key(pin.source_artifact_id, pin.source_revision_id): position
            for position, pin in enumerate(request.source_priority)
        }
        unranked = len(source_ranks)
        subject_ranks: dict[str, int] = {}
        for source_key, assertion_id, _ in postings:
            fact = matches.get(assertion_id)
            if fact is not None:
                subject = fact.subject_entity_id
                subject_ranks[subject] = min(
                    subject_ranks.get(subject, unranked), source_ranks.get(source_key, unranked),
                )
        subjects = sorted(subject_ranks, key=lambda subject: (subject_ranks[subject], subject))
        complete &= len(subjects) <= MAX_EVENT_PASSAGE_SUBJECTS
        subjects = subjects[:MAX_EVENT_PASSAGE_SUBJECTS]
        directories = self._buckets(SUBJECT_ASSERTION_COUNT, subjects)
        included = {}
        groups_by_subject = self._admitted_partitions(directories, terms, include_labels=True)
        for subject, groups in zip(subjects, groups_by_subject, strict=True):
            if (
                not custom_policy
                and sum(count for _, count in groups) > MAX_EVENT_PASSAGE_SUBJECT_ASSERTIONS
            ):
                complete = False
                continue
            for group, count in groups:
                included[canonical_sha256([subject, group])] = count
        ids = set()
        for count, members in zip(
            included.values(), self._buckets(SUBJECT_ASSERTION_PARTITION, tuple(included)),
            strict=True,
        ):
            if len(members) != count or not all(isinstance(member, str) for member in members):
                raise PersistenceIntegrityError("selective subject assertion partition is invalid")
            ids.update(members)
        if custom_policy:
            ids = self._admit_event_assertions(ids)
        relevant = [
            fact for fact in cast(tuple[ParsedAssertion, ...], self._decoded("assertions", ids))
            if _placement(fact, terms) or fact.predicate == terms.label_predicate
        ]
        counts: dict[str, int] = defaultdict(int)
        for fact in relevant:
            counts[fact.subject_entity_id] += 1
        oversized = {
            fact.subject_entity_id for fact in relevant
            if len(fact.metadata.evidence_ref_ids) > MAX_EVENT_PASSAGE_ASSERTION_EVIDENCE
            or counts[fact.subject_entity_id] > MAX_EVENT_PASSAGE_SUBJECT_ASSERTIONS
        }
        complete &= not oversized
        relevant = [fact for fact in relevant if fact.subject_entity_id not in oversized]
        evidence_results = self.get_assertions_evidence(
            tuple(fact.assertion_id for fact in relevant),
        )
        visible = {item.requested_assertion_id: item for item in evidence_results if item.available}
        uncertain = {
            fact.subject_entity_id for fact in relevant
            if fact.assertion_id in visible
            and visible[fact.assertion_id].completeness.status != "complete"
        }
        complete &= not uncertain
        labels = _event_labels([
            fact for fact in relevant
            if fact.assertion_id in visible and fact.subject_entity_id not in uncertain
        ], terms)
        evidence = {
            (item.requested_assertion_id, ref.evidence_ref_id): ref
            for item in visible.values()
            for ref in item.evidence
        }
        pending = []
        for source_key, assertion_id, evidence_id in postings:
            fact = matches.get(assertion_id)
            if fact is None or fact.subject_entity_id not in labels or assertion_id not in visible:
                continue
            ref = evidence.get((assertion_id, evidence_id))
            if (
                ref is None or ref.evidence_role != "support"
                or not _eligible_evidence(context, ref)
                or ref.source_span_ref_id is None
            ):
                continue
            pin = pins[source_key]
            if (ref.source_artifact_id, ref.source_revision_id) != (
                pin.source_artifact_id, pin.source_revision_id,
            ):
                raise PersistenceIntegrityError("event passage posting source binding mismatch")
            pending.append((fact, ref, pin, ref.source_span_ref_id))

        records = lookup([
            (pin.source_artifact_id, pin.source_revision_id, span)
            for _, _, pin, span in pending
        ])
        passages = []
        for (fact, ref, pin, span), record in zip(pending, records, strict=True):
            if record is None:
                complete = False
                continue
            if not _metadata_allowed(context, ref, record.artifact, record.revision):
                continue
            proof = record.proof
            if (
                proof.span_id != span or proof.evidence_ref_id != ref.evidence_ref_id
                or proof.source_revision_id != pin.source_revision_id
                or record.revision.content_sha256 != pin.content_sha256
                or proof.end_byte > record.body_size
            ):
                raise PersistenceIntegrityError("event passage span binding mismatch")
            assert isinstance(fact.value, ParsedEntityRefValue)
            passages.append(EventPassage(
                fact.subject_entity_id, labels[fact.subject_entity_id], fact.assertion_id,
                fact.value.entity_id, ref.evidence_ref_id, pin.source_artifact_id,
                pin.source_revision_id, pin.content_sha256, span, proof.start_byte,
                proof.end_byte, proof.slice_sha256,
            ))
        passages.sort(key=_event_passage_identity_order)
        if source_ranks:
            passages.sort(key=lambda row: source_ranks.get(
                source_support_key(row.source_artifact_id, row.source_revision_id), unranked,
            ))
        selected, within_limit = _bounded_passages(passages, request.limit)
        if source_ranks:
            selected = tuple(sorted(selected, key=_event_passage_identity_order))
        return EventPassageResult(
            request.graph_revision_id, view.epoch, complete and within_limit, selected,
        )

    def _source_support(
        self, source_keys: Sequence[str], *, terms: EventPassageTerms, max_pages: int | None,
    ) -> tuple[tuple[tuple[str, str, str], ...], bool]:
        """Read verified source-key/assertion/evidence postings within a page budget."""
        if SOURCE_SUPPORT_DIRECTORY not in self._proof.buckets:
            raise PersistenceIntegrityError("source support requires projection reactivation")
        keys = sorted(set(source_keys))
        directory = self._buckets(SOURCE_SUPPORT_DIRECTORY, keys)
        def pages_for_source(
            key: str, entries: Sequence[tuple[str, int]],
        ) -> Iterator[tuple[str, str, int]]:
            for group, count in entries:
                for start in range(0, count, SOURCE_SUPPORT_PAGE_SIZE):
                    offset = start // SOURCE_SUPPORT_PAGE_SIZE
                    size = min(SOURCE_SUPPORT_PAGE_SIZE, count - start)
                    yield key, f"{key}:{group}:{offset}", size

        admitted = self._admitted_partitions(directory, terms)
        total_pages = sum(
            (count + SOURCE_SUPPORT_PAGE_SIZE - 1) // SOURCE_SUPPORT_PAGE_SIZE
            for entries in admitted for _, count in entries
        )
        page_limit = total_pages if max_pages is None else max_pages
        remaining = deque(
            pages_for_source(key, entries)
            for key, entries in zip(keys, admitted, strict=True) if entries
        )
        requests = []
        while remaining and len(requests) < page_limit:
            source_pages = remaining.popleft()
            page = next(source_pages, None)
            if page is not None:
                requests.append(page)
                remaining.append(source_pages)
        buckets = self._buckets(SOURCE_SUPPORT_PAGE, [page for _, page, _ in requests])
        result = []
        for (key, _, size), bucket in zip(requests, buckets, strict=True):
            if len(bucket) != size:
                raise PersistenceIntegrityError("selective source support page length mismatch")
            for pair in bucket:
                if not isinstance(pair, list) or len(pair) != 2 or not all(
                    isinstance(value, str) for value in pair
                ):
                    raise PersistenceIntegrityError("selective source support posting is malformed")
                result.append((key, pair[0], pair[1]))
        return tuple(result), total_pages <= page_limit

    def _admit_event_assertions(self, ids: set[str]) -> set[str]:
        if not ids:
            return set()
        context = self._context(ids)
        return set(context.admit_candidates(sorted(ids)).admitted_assertion_ids)

    def _admitted_partitions(
        self, directories: Sequence[Sequence[Any]], terms: EventPassageTerms, *,
        include_labels: bool = False,
    ) -> list[list[tuple[str, int]]]:
        candidates: list[list[tuple[str, int, Sequence[Sequence[str]], bool]]] = []
        dependency_ids: set[str] = set()
        for entries in directories:
            groups = []
            for group, selector, count in entries:
                if group != canonical_sha256(selector) or type(count) is not int or count <= 0:
                    raise PersistenceIntegrityError("selective assertion partition is invalid")
                if event_partition_matches(
                    selector, terms, include_labels=include_labels,
                ) and self._source_partition_visible(selector):
                    evidence = tuple(selector["evidence_ref_ids"])
                    alternatives = selector.get("evidence_groups")
                    groups.append((
                        group, count, alternatives or (evidence,), alternatives is not None,
                    ))
                    dependency_ids.update(evidence)
            candidates.append(groups)
        if not dependency_ids:
            return [[(group, count) for group, count, _, _ in groups] for groups in candidates]

        evidence_rows = cast(
            tuple[ParsedEvidenceRef, ...], self._decoded("evidence", dependency_ids),
        )
        parsed = _SelectiveQueryFacts.from_decoded(
            _parse_revision_identity(self._revision),
            _DecodedFacts(entities=(), assertions=(), aliases=(), evidence=evidence_rows),
            {},
        )
        provenance = self._source_context.source_view.get_provenance_snapshot(
            artifact_ids=sorted({ref.source_artifact_id for ref in evidence_rows}),
            revision_ids=sorted({
                ref.source_revision_id for ref in evidence_rows if ref.source_revision_id
            }),
        )
        audience = frozenset(self._request.audience_labels)
        declared = frozenset(self._domain.visibility_labels)
        memo: dict[str, str | None] = {}
        return [
            [
                (group, count) for group, count, evidence, independent in groups
                if any(
                    (not independent or has_support_evidence(parsed, refs))
                    and evidence_refs_pass(
                        refs, parsed=parsed, provenance=provenance, audience=audience,
                        declared_labels=declared, domain_contract=self._domain, memo=memo,
                    ) is None
                    for refs in evidence
                )
            ]
            for groups in candidates
        ]

    def _source_partition_visible(self, selector: Mapping[str, Any]) -> bool:
        if (
            selector["claim_mode"] not in self._domain.claim_modes
            or (selector["temporal_schema"] is not None
            and selector["temporal_schema"] not in self._domain.temporal_extension_schemas)
            or any(
                schema not in self._domain.domain_metadata_schemas
                for schema in selector["metadata_schemas"]
            )
        ):
            return False
        request = self._request
        if isinstance(request, ProjectionRequestV2):
            if selector["lifecycle"] != "active":
                return False
        elif selector["standing"] not in request.standing_selector:
            return False
        try:
            scope = _PARTITION_SCOPE.validate_python(selector["scope"])
            visibility = _parse_visibility(
                _PARTITION_VISIBILITY.validate_python(selector["visibility"]),
                record="source support partition",
            )
        except ValueError as exc:
            raise PersistenceIntegrityError(
                "selective source support partition is malformed",
            ) from exc
        requested = request.scope_selector
        exact = {(binding.axis, binding.value) for binding in requested.bindings}
        if not scope and not requested.include_unscoped:
            return False
        if any(
            binding.axis not in self._domain.scope_axes
            or ((binding.axis, binding.value) not in exact
            and binding.axis not in requested.wildcard_axes)
            for binding in scope
        ):
            return False
        return visibility_visible(
            visibility,
            audience=frozenset(request.audience_labels),
            declared_labels=frozenset(self._domain.visibility_labels),
        )

    def _posting_ids(self, family: str, keys: Sequence[str]) -> set[str]:
        return {item for bucket in self._buckets(family, keys) for item in bucket}

    def _facts(self, family: str, identifiers: set[str]) -> list[dict[str, Any]]:
        self._assert_open()
        keys = sorted(identifiers)
        rows = _fetch(self._connection, self._pin, "selective_read_records", family, keys)
        verify_selective_records(self._proof, family, keys, rows)
        return [value for _, value in rows]

    def _decoded(self, family: str, identifiers: set[str]) -> tuple[Fact, ...]:
        self._assert_open()
        keys = sorted(identifiers)
        # Only the combined opener supplies this directory. It verified all
        # evidence records against this reader's projection in this transaction.
        evidence = self._verified_evidence
        if family == "evidence" and evidence is not None:
            return tuple(evidence[key] for key in keys if key in evidence)
        cache = self._fact_cache
        seals = self._proof.records[family]
        found = {} if cache is None else cache._read(self._pin, family, keys, seals)
        rows = self._facts(family, identifiers - found.keys())
        key_field = {
            "assertions": "assertion_id", "aliases": "alias_id", "entities": "entity_id",
            "evidence": "evidence_ref_id",
        }[family]
        if not rows:
            return tuple(found[key] for key in keys if key in found)
        wire_sizes = (
            {row[key_field]: len(repr(row).encode("utf-8")) for row in rows}
            if cache is not None else {}
        )
        inputs = {name: [] for name in ("assertions", "aliases", "entities", "evidence")}
        inputs[family] = rows
        decoded = _decode_authenticated_fact_rows(
            inputs, graph_schema=self._revision.graph_schema
        )
        if decoded is None:
            raise PersistenceIntegrityError("selective query facts are invalid")
        verified = {getattr(record, key_field): record for record in getattr(decoded, family)}
        if cache is not None:
            cache._remember(
                self._pin, family, {key: (fact, wire_sizes[key]) for key, fact in verified.items()},
                seals,
            )
        found.update(verified)
        return tuple(found[key] for key in keys if key in found)

    def _context(
        self,
        assertion_ids: set[str],
        *,
        entity_ids: set[str] | None = None,
        alias_ids: set[str] | None = None,
        postings: Mapping[tuple[str, str], tuple[str, ...]] | None = None,
    ) -> KnowledgeReadContext[_SelectiveQueryFacts]:
        assertions = cast(tuple[ParsedAssertion, ...], self._decoded("assertions", assertion_ids))
        aliases = cast(
            tuple[ParsedIdentityAlias, ...], self._decoded("aliases", alias_ids or set()),
        )
        entities = set() if entity_ids is None else set(entity_ids)
        evidence_ids: set[str] = set()
        for assertion in assertions:
            entities.add(assertion.subject_entity_id)
            if isinstance(assertion.value, ParsedEntityRefValue):
                entities.add(assertion.value.entity_id)
            evidence_ids.update(assertion.metadata.evidence_ref_ids)
        for alias in aliases:
            entities.add(alias.entity_id)
            evidence_ids.update(alias.evidence_ref_ids)
        decoded = _DecodedFacts(
            entities=cast(tuple[ParsedEntity, ...], self._decoded("entities", entities)),
            assertions=assertions,
            aliases=aliases,
            evidence=cast(tuple[ParsedEvidenceRef, ...], self._decoded("evidence", evidence_ids)),
        )
        parsed = _SelectiveQueryFacts.from_decoded(
            _parse_revision_identity(self._revision), decoded, postings or {},
        )
        return KnowledgeReadContext(
            parsed=parsed,
            request=self._request,
            domain_contract=self._domain,
            semantic_profile=self._profile,
            domain_policy=self._policy,
            source_reader=self._source_context.source_view,
        )

    def _assert_open(self) -> None:
        if self._closed:
            raise PersistenceUnavailableError("selective query scope is closed")


def _event_passage_identity_order(row: EventPassage) -> tuple[str, str, int, int, str, str, str]:
    return (
        row.source_artifact_id, row.source_revision_id, row.start_byte, row.end_byte,
        row.event_id, row.placement_assertion_id, row.evidence_ref_id,
    )


def read_selective_event_passages(
    repository: PostgresNativeSourceEvidenceRepository,
    *,
    request: ProjectionRequest | ProjectionRequestV2,
    passage_request: EventPassageRequest,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_audience_labels: Sequence[str],
) -> EventPassageResult:
    """Open the current source scope and one exact, authenticated Graph projection."""
    if request.revision_id is None or request.revision_id != passage_request.graph_revision_id:
        raise ValueError("event passage Graph pin does not match the read scope")
    pin = (request.space_id, request.revision_id)
    with repository._database.transaction() as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        activation = _load_activation(connection, pin)
        if activation is None:
            raise PersistenceUnavailableError("event passage projection is unavailable")
        revision, digest, content = activation
        proof = open_selective_read_proof(content, expected_sha256=digest, revision=revision)
        if proof.event_terms is None:
            raise PersistenceUnavailableError("event passage projection requires reactivation")
        if proof.event_terms != passage_request.terms:
            raise ValueError("event passage terms do not match the activated projection")
        domain = _verified_source_domain(revision, domain_contract)
        # The Event query authenticates only the evidence reached by source postings.
        membership = NativeTextSourceMembership(_parse_revision_identity(revision), FrozenDict([]))
        source = _source_context(repository, membership, domain, source_audience_labels)
        reader = SelectiveQueryRead(
            connection, revision, proof, request, domain, semantic_profile, domain_policy, source,
        )
        try:
            return reader._read_event_passages(passage_request)
        finally:
            reader._closed = True


@contextmanager
def open_selective_query(
    database: PostgresDatabase,
    *,
    request: ProjectionRequest | ProjectionRequestV2,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_context: NativeTextSourceAccessContext,
) -> Iterator[SelectiveQueryRead | None]:
    """Keep one authenticated projection transaction across a query's read waves.

    The source authority remains pinned to the caller's acquisition epoch.
    Release this scope before provider or controller waits.
    """
    if request.revision_id is None:
        raise ValueError("selective query requires an exact revision")
    pin = (request.space_id, request.revision_id)
    if pin != (source_context.space_id, source_context.revision_id):
        raise PersistenceIntegrityError("selective query and source pins differ")
    with database.transaction() as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        activation = _load_activation(connection, pin)
        if activation is None:
            yield None
            return
        revision, digest, content = activation
        if _parse_revision_identity(revision) != source_context.parsed.identity:
            raise PersistenceIntegrityError("selective query and source revisions differ")
        proof = open_selective_read_proof(content, expected_sha256=digest, revision=revision)
        reader = SelectiveQueryRead(
            connection, revision, proof, request, domain_contract, semantic_profile, domain_policy,
            source_context,
        )
        try:
            yield reader
        finally:
            reader._closed = True


@contextmanager
def open_selective_source_query(
    repository: PostgresNativeSourceEvidenceRepository,
    *,
    request: ProjectionRequest | ProjectionRequestV2,
    resolve_descriptors: Callable[
        [DomainContractRef, SemanticProfileRef],
        tuple[DomainContractDescriptor, SemanticProfileDescriptorV2],
    ],
    domain_policy: DomainAdmissionPolicy,
    source_audience_labels: Sequence[str] = (),
    fact_cache: SelectiveFactCache | None = None,
    request_for_schema: Callable[[str], ProjectionRequest | ProjectionRequestV2] | None = None,
) -> Iterator[
    tuple[NativeTextSourceAccessContext[NativeTextSourceMembership], SelectiveQueryRead] | None
]:
    """Open source membership and query access from one exact projection proof."""
    if request.revision_id is None:
        raise ValueError("selective query requires an exact revision")
    pin = (request.space_id, request.revision_id)
    with repository._database.transaction() as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        activation = _load_activation(connection, pin)
        if activation is None:
            yield None
            return
        revision, digest, content = activation
        proof = open_selective_read_proof(content, expected_sha256=digest, revision=revision)
        if request_for_schema is not None:
            request = request_for_schema(revision.graph_schema)
            if (request.space_id, request.revision_id) != pin:
                raise PersistenceIntegrityError("selective query schema factory changed its pin")
        domain, profile = resolve_descriptors(
            revision.domain_contract_ref, revision.semantic_profile_ref,
        )
        domain = _verified_source_domain(revision, domain)
        membership = _read_membership(connection, revision, proof)
        source = _source_context(repository, membership, domain, source_audience_labels)
        reader = SelectiveQueryRead(
            connection, revision, proof, request, domain, profile, domain_policy, source,
            fact_cache=fact_cache,
            _verified_evidence=membership.evidence_by_id,
        )
        try:
            yield source, reader
        finally:
            reader._closed = True
