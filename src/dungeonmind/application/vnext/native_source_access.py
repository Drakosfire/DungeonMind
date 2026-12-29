"""Context-bound preview of admitted native UTF-8 source evidence."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from math import fsum
from threading import Lock
from typing import Any, Generic, TypeVar, cast

from dungeonmind.contracts.semantic_profile import SemanticProfileRef
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, DomainContractRef
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.contracts.vnext.native_source import (
    MAX_NATIVE_SPAN_SEARCH_CANDIDATES,
    MAX_NATIVE_SPAN_SEARCH_MATCHES,
    MAX_NATIVE_SPAN_SEARCH_TERMS,
    MAX_NATIVE_TEXT_PASSAGE_BATCH_BYTES,
    MAX_NATIVE_TEXT_PASSAGE_BATCH_SPANS,
    MAX_NATIVE_TEXT_PASSAGE_BYTES,
    MAX_NATIVE_TEXT_PASSAGE_WAVES,
    NativeTextSourceAccessV1,
    NativeTextSourceOriginV1,
    NativeTextSpanPin,
    NativeUtf8SpanProofV1,
)
from dungeonmind.contracts.vnext.source import SourceArtifactV3, SourceRevisionV2
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError, PersistenceUnavailableError

from ._read_artifact import (
    _parse_verified_overview_rows,
    decode_read_artifact,
    parse_verified_source_rows,
)
from .admission import _contract_visibility_visible
from .builder import (
    NATIVE_AUDIENCE_GRAPH_SCHEMA,
    _build_graph_overview,
    _build_graph_overview_from_records,
    _build_parsed_knowledge_revision_from_records,
    _decode_graph_records,
    _parsed_identity,
    build_parsed_knowledge_revision,
)
from .errors import KnowledgeReadContextIntegrityError, NativeTextSourceAccessIntegrityError
from .frozen_json import FrozenDict, thaw_json_value
from .materialization import NATIVE_VNEXT_GRAPH_SCHEMA, decode_native_graph_payload
from .model import ParsedGraphOverview, ParsedKnowledgeRevision
from .ports import (
    NativeSourceEvidenceRepository,
    NativeSpanTransferReservation,
    NativeSpanTransferReuse,
    NativeTextSourceView,
    StoredNativeSpanTerms,
    StoredNativeTextSource,
    StoredNativeTextSpan,
)
from .record_revision import RecordGraphRead, RecordGraphRequired, RecordRevision
from .records import (
    ParsedAssertion,
    ParsedDomainContractRef,
    ParsedEntity,
    ParsedEvidenceRef,
    ParsedIdentityAlias,
    ParsedKnowledgeRevisionIdentity,
    ParsedSemanticProfileRef,
    StoredKnowledgeRevision,
)

_EVICTED_RECORD_MAX_PAYLOAD_BYTES = 8_000_000


@dataclass(frozen=True, slots=True)
class NativeTextSourceMembership:
    """Verified evidence for one revision, with no structural Graph indexes."""

    identity: ParsedKnowledgeRevisionIdentity
    evidence_by_id: FrozenDict[str, ParsedEvidenceRef]

    @property
    def domain_contract_ref(self) -> ParsedDomainContractRef:
        return self.identity.domain_contract_ref

    @property
    def semantic_profile_ref(self) -> ParsedSemanticProfileRef:
        return self.identity.semantic_profile_ref

    def get_evidence(self, evidence_ref_id: str) -> ParsedEvidenceRef | None:
        return self.evidence_by_id.get(evidence_ref_id)


@dataclass(frozen=True, slots=True)
class _RecordSourceIdentity:
    """A source catalog has a revision pin but no reconstructed graph digest."""

    space_id: str
    revision_id: str
    graph_schema: str
    domain_contract_ref: ParsedDomainContractRef
    semantic_profile_ref: ParsedSemanticProfileRef


@dataclass(frozen=True, slots=True)
class _RecordSourceMembership:
    """All evidence at one retained event, independent of assertion admission."""

    identity: _RecordSourceIdentity
    revalidate: Callable[[NativeSourceEvidenceRepository, int], None] = field(
        compare=False, repr=False
    )
    evidence_by_id: FrozenDict[str, ParsedEvidenceRef]

    @property
    def domain_contract_ref(self) -> ParsedDomainContractRef:
        return self.identity.domain_contract_ref

    @property
    def semantic_profile_ref(self) -> ParsedSemanticProfileRef:
        return self.identity.semantic_profile_ref

    def get_evidence(self, evidence_ref_id: str) -> ParsedEvidenceRef | None:
        return self.evidence_by_id.get(evidence_ref_id)


@dataclass(frozen=True, slots=True)
class _AdmittedSupportMembership:
    """Only support admitted for this read. Record headers have no graph digest."""

    identity: KnowledgeRevision | RecordRevision
    evidence_by_id: FrozenDict[str, ParsedEvidenceRef]

    def get_evidence(self, evidence_ref_id: str) -> ParsedEvidenceRef | None:
        return self.evidence_by_id.get(evidence_ref_id)


_MembershipT = TypeVar(
    "_MembershipT",
    bound=(
        ParsedKnowledgeRevision
        | ParsedGraphOverview
        | NativeTextSourceMembership
        | _RecordSourceMembership
        | _AdmittedSupportMembership
    ),
    covariant=True,
)


@dataclass(frozen=True, slots=True)
class NativeTextSourceAccessContext(Generic[_MembershipT]):
    """Exact child membership, pinned source epoch and immutable visibility inputs."""

    space_id: str
    revision_id: str
    parsed: _MembershipT
    source_view: NativeTextSourceView
    audience_labels: frozenset[str]
    declared_visibility_labels: frozenset[str]
    source_annotation_schemas: frozenset[str]


@dataclass(frozen=True, slots=True)
class NativeTextPassage:
    """Exact text for one published span, excluding the rest of the source."""

    pin: NativeTextSpanPin
    text: str
    source_authority_epoch: int
    source_body_size: int  # Verified byte length, with no body payload.


@dataclass(frozen=True, slots=True)
class NativeTextPassageBatch:
    passages: tuple[NativeTextPassage | None, ...]
    complete: bool


@dataclass(frozen=True, slots=True)
class NativeTextSpanMatch:
    pin: NativeTextSpanPin
    matched_terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NativeTextSpanSearch:
    """Literal nominations for a requested scope. No source prose is returned."""

    graph_revision_id: str
    source_authority_epoch: int
    matches: tuple[NativeTextSpanMatch, ...]
    complete: bool
    scanned_spans: int
    scanned_bytes: int


_GraphRead = StoredKnowledgeRevision | RecordGraphRead


def _verified_revision_key(stored: _GraphRead) -> tuple[str, str, str]:
    # The key retains the exact envelope and body representations.
    return (
        canonical_json(stored.revision.model_dump(mode="json")),
        stored.graph_payload_sha256,
        stored._payload_json,
    )


class NativeGraphOverviewCache:
    """Keep one immutable overview, reusable only after a fresh exact revision read."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._entry: tuple[tuple[str, str, str], ParsedGraphOverview] | None = None

    def _parse_using(
        self, stored: _GraphRead, load: Callable[[], ParsedGraphOverview],
    ) -> ParsedGraphOverview:
        key = _verified_revision_key(stored)
        with self._lock:
            if self._entry is not None and self._entry[0] == key:
                return self._entry[1]
            parsed = load()
            self._entry = (key, parsed)
            return parsed


class NativeParsedRevisionCache:
    """Keep one immutable parsed graph for repeated reads of a verified revision."""

    def __init__(
        self,
        *,
        retain_evicted_records: bool = False,
        max_evicted_payload_bytes: int = _EVICTED_RECORD_MAX_PAYLOAD_BYTES,
    ) -> None:
        if type(max_evicted_payload_bytes) is not int or max_evicted_payload_bytes < 1:
            raise ValueError("max_evicted_payload_bytes must be a positive integer")
        self._max_evicted_payload_bytes = max_evicted_payload_bytes
        self._lock = Lock()
        self._retain_evicted_records = retain_evicted_records
        self._evicted_records: tuple[
            tuple[str, str, str], Callable[[], ParsedKnowledgeRevision]
        ] | None = None
        self._entry: tuple[tuple[str, str, str], ParsedKnowledgeRevision] | None = None

    def _has_parsed_pin(self, space_id: str, revision_id: str) -> bool:
        """Routing hint only. A cache hit still requires ordinary revision verification."""
        with self._lock:
            if self._entry is None:
                return False
            parsed = self._entry[1]
            return (parsed.space_id, parsed.revision_id) == (space_id, revision_id)

    def parse(self, stored: StoredKnowledgeRevision) -> ParsedKnowledgeRevision:
        return self._parse_using(stored, lambda: _parse_revision(stored))

    def _parse_using(
        self,
        stored: _GraphRead,
        load: Callable[[], ParsedKnowledgeRevision],
    ) -> ParsedKnowledgeRevision:
        key = _verified_revision_key(stored)
        with self._lock:
            if self._entry is not None and self._entry[0] == key:
                return self._entry[1]
            archived = self._evicted_records
            parsed = archived[1]() if archived is not None and archived[0] == key else load()
            if self._retain_evicted_records and self._entry is not None:
                previous_key, previous = self._entry
                if len(previous_key[2].encode("utf-8")) <= self._max_evicted_payload_bytes:
                    # Keep immutable facts only. Indexes and digest will be rebuilt.
                    self._evicted_records = (
                        previous_key,
                        partial(
                            _build_parsed_knowledge_revision_from_records,
                            previous.identity,
                            entities=previous.entities_by_id,
                            assertions=previous.assertions_by_id,
                            aliases=previous.aliases_by_id,
                            evidence=previous.evidence_by_id,
                            _stream_digest=True,
                            _reuse_frozen_records=True,
                        ),
                    )
                else:
                    self._evicted_records = None
            self._entry = (key, parsed)
            return parsed


def _parse_verified_revision(
    repository: NativeSourceEvidenceRepository,
    stored: StoredKnowledgeRevision,
) -> ParsedKnowledgeRevision:
    # Optional structural capability: existing repositories and locked views need
    # no new method or PostgreSQL dependency. Readers return current-version rows
    # only; absent/unsupported stored versions return None. A returned body that
    # claims another version violates that binding. No read generates artifacts.
    reader = getattr(repository, "get_native_read_artifact", None)
    if callable(reader):
        body = reader(stored)
        if body is not None:
            if not isinstance(body, bytes):
                raise PersistenceIntegrityError("artifact reader returned a non-byte body")
            parsed = decode_read_artifact(body, stored)
            if parsed is None:
                raise PersistenceIntegrityError("current artifact row/body format mismatch")
            return parsed
    return _parse_revision(stored)


def _parse_revision(stored: StoredKnowledgeRevision) -> ParsedKnowledgeRevision:
    return build_parsed_knowledge_revision(
        revision=stored.revision,
        decoded_content=decode_native_graph_payload(
            stored.graph_payload, graph_schema=stored.revision.graph_schema
        ),
    )


def open_native_text_source_access_context(
    *,
    repository: NativeSourceEvidenceRepository,
    space_id: str,
    revision_id: str,
    domain_contract: (
        DomainContractDescriptor
        | Callable[[DomainContractRef, SemanticProfileRef], DomainContractDescriptor]
    ),
    audience_labels: Sequence[str] = (),
    parsed_cache: NativeParsedRevisionCache | None = None,
    prefer_verified_source_rows: bool = False,
) -> NativeTextSourceAccessContext[ParsedKnowledgeRevision]:
    """Pin one exact native revision and one coherent source-authority epoch.

    A descriptor resolver receives both descriptor references from the loaded revision.
    Both descriptor forms undergo the same pin validation.
    """
    stored, load_rows = _read_context_graph(
        repository, space_id, revision_id, prefer_verified_source_rows,
    )
    domain_snapshot = _verified_source_domain(stored.revision, domain_contract)
    return _open_native_text_source_access_from_graph(
        repository, space_id, revision_id, stored, load_rows,
        domain_snapshot, audience_labels, parsed_cache=parsed_cache,
    )


def _open_native_text_source_access_from_graph(
    repository: NativeSourceEvidenceRepository,
    space_id: str,
    revision_id: str,
    stored: _GraphRead,
    load_rows: Callable[[], dict[str, Any]] | None,
    domain_snapshot: DomainContractDescriptor,
    audience_labels: Sequence[str],
    *,
    parsed_cache: NativeParsedRevisionCache | None = None,
) -> NativeTextSourceAccessContext[ParsedKnowledgeRevision]:
    def load_parsed() -> ParsedKnowledgeRevision:
        if isinstance(stored, RecordGraphRead):
            identity, entities, assertions, aliases, evidence = _record_parts(stored, load_rows)
            return _build_parsed_knowledge_revision_from_records(
                identity, entities=entities, assertions=assertions,
                aliases=aliases, evidence=evidence,
            )
        if load_rows is not None:
            take = getattr(repository, "_take_published_parse", None)
            if callable(take):
                published_parse = take(stored)
                if isinstance(published_parse, ParsedKnowledgeRevision):
                    return published_parse
            parsed_rows = parse_verified_source_rows(stored, load_rows())
            if parsed_rows is not None:
                return parsed_rows
        return _parse_verified_revision(repository, stored)

    parsed = (
        load_parsed() if parsed_cache is None else parsed_cache._parse_using(stored, load_parsed)
    )
    return _open_source_context(
        repository, space_id, revision_id, parsed, domain_snapshot, audience_labels,
    )


def open_native_graph_overview_context(
    *,
    repository: NativeSourceEvidenceRepository,
    space_id: str,
    revision_id: str | None,
    domain_contract: (
        DomainContractDescriptor
        | Callable[[DomainContractRef, SemanticProfileRef], DomainContractDescriptor]
    ),
    audience_labels: Sequence[str] = (),
    parsed_cache: NativeGraphOverviewCache | None = None,
) -> NativeTextSourceAccessContext[ParsedGraphOverview]:
    """Open verified overview facts and a fresh source-authority epoch."""
    stored, load_rows = _read_context_graph(repository, space_id, revision_id, True)
    pinned_revision_id = stored.revision.revision_id
    domain_snapshot = _verified_source_domain(stored.revision, domain_contract)

    def load() -> ParsedGraphOverview:
        if isinstance(stored, RecordGraphRead):
            identity, entities, assertions, aliases, evidence = _record_parts(stored)
            return _build_graph_overview_from_records(
                identity, entities=entities, assertions=assertions,
                aliases=aliases, evidence=evidence,
            )
        if load_rows is not None:
            parsed = _parse_verified_overview_rows(stored, load_rows())
            if parsed is not None:
                return parsed
        return _build_graph_overview(
            stored.revision,
            decode_native_graph_payload(
                stored.graph_payload, graph_schema=stored.revision.graph_schema,
            ),
        )

    parsed = load() if parsed_cache is None else parsed_cache._parse_using(stored, load)
    return _open_source_context(
        repository, space_id, pinned_revision_id, parsed, domain_snapshot, audience_labels,
    )


def _record_parts(
    stored: RecordGraphRead, load_rows: Callable[[], dict[str, Any]] | None = None,
) -> tuple[
    ParsedKnowledgeRevisionIdentity, dict[str, ParsedEntity], dict[str, ParsedAssertion],
    dict[str, ParsedIdentityAlias], dict[str, ParsedEvidenceRef],
]:
    header = stored.revision
    if load_rows is None and stored._load_parsed_rows is not None:
        records = stored._load_parsed_rows(stored)
        return _parsed_identity(header, stored.graph_payload_sha256), *records
    payload = json.loads(stored._payload_json) if load_rows is None else load_rows()
    decoded = decode_native_graph_payload(
        payload, graph_schema=header.graph_schema,
    )
    if decoded.graph_payload_sha256 != stored.graph_payload_sha256:
        raise PersistenceIntegrityError("record graph export digest mismatch")
    records = _decode_graph_records(
        header.graph_schema, decoded.entities, decoded.assertions,
        decoded.aliases, decoded.evidence,
    )
    return _parsed_identity(header, stored.graph_payload_sha256), *records


def _read_context_graph(
    repository: NativeSourceEvidenceRepository, space_id: str, revision_id: str | None,
    prefer_rows: bool,
) -> tuple[_GraphRead, Callable[[], dict[str, Any]] | None]:
    # Preserve the caller's wrappers and any access checks on normal reads.
    # Only a recognized v2 pin may request a separately verified full export.
    try:
        if revision_id is None:
            return _read_native_head_revision(repository, space_id)
        return _read_native_revision(repository, space_id, revision_id, prefer_rows)
    except RecordGraphRequired as pin:
        read = getattr(repository, "_read_record_graph", None)
        if not callable(read):
            raise
        if pin.space_id != space_id or (
            revision_id is not None and pin.revision_id != revision_id
        ):
            raise KnowledgeReadContextIntegrityError("unexpected native record pin") from pin
        stored = read(space_id, pin.revision_id)
        if not isinstance(stored, RecordGraphRead) or (
            stored.revision.space_id, stored.revision.revision_id
        ) != (space_id, pin.revision_id):
            raise KnowledgeReadContextIntegrityError("native record identity mismatch") from pin
        return stored, None


def _read_native_head_revision(
    repository: NativeSourceEvidenceRepository,
    space_id: str,
) -> tuple[StoredKnowledgeRevision, Callable[[], dict[str, Any]] | None]:
    if not space_id.strip():
        raise KnowledgeReadContextIntegrityError("native source context identity is blank")
    read_head = getattr(repository, "get_head_revision_for_native_read", None)
    if not callable(read_head):
        head = repository.get_head(space_id)
        if head is None:
            raise KnowledgeReadContextIntegrityError("native source context head is missing")
        return _read_native_revision(repository, space_id, head.head_revision_id, True)
    read_verified = cast(
        Callable[[str], tuple[StoredKnowledgeRevision | None, Callable[[], dict[str, Any]] | None]],
        read_head,
    )
    stored, load_rows = read_verified(space_id)
    if stored is None:
        raise KnowledgeReadContextIntegrityError("native source context head revision is missing")
    if stored.revision.space_id != space_id:
        raise KnowledgeReadContextIntegrityError("native source context revision identity mismatch")
    return stored, load_rows


def _read_native_revision(
    repository: NativeSourceEvidenceRepository,
    space_id: str,
    revision_id: str,
    prefer_verified_source_rows: bool,
) -> tuple[StoredKnowledgeRevision, Callable[[], dict[str, Any]] | None]:
    if not space_id.strip() or not revision_id.strip():
        raise KnowledgeReadContextIntegrityError("native source context identity is blank")
    read_rows = getattr(repository, "get_revision_for_native_read", None)
    if prefer_verified_source_rows and callable(read_rows):
        read_verified = cast(
            Callable[
                [str, str],
                tuple[StoredKnowledgeRevision | None, Callable[[], dict[str, Any]] | None],
            ],
            read_rows,
        )
        stored, load_rows = read_verified(space_id, revision_id)
    else:
        stored = repository.get_revision(space_id, revision_id)
        load_rows = None
    if stored is None:
        raise KnowledgeReadContextIntegrityError("native source context revision is missing")
    if (stored.revision.space_id, stored.revision.revision_id) != (space_id, revision_id):
        raise KnowledgeReadContextIntegrityError("native source context revision identity mismatch")
    return stored, load_rows


def _open_source_context(
    repository: NativeSourceEvidenceRepository,
    space_id: str,
    revision_id: str,
    parsed: _MembershipT,
    domain_snapshot: DomainContractDescriptor,
    audience_labels: Sequence[str],
) -> NativeTextSourceAccessContext[_MembershipT]:
    view = repository.open_native_source_view(space_id)
    return NativeTextSourceAccessContext(
        space_id=space_id,
        revision_id=revision_id,
        parsed=parsed,
        source_view=view,
        audience_labels=frozenset(audience_labels),
        declared_visibility_labels=frozenset(domain_snapshot.visibility_labels),
        source_annotation_schemas=frozenset(domain_snapshot.source_annotation_schemas),
    )


def _verified_source_domain(
    revision: KnowledgeRevision | RecordRevision,
    domain_contract: (
        DomainContractDescriptor
        | Callable[[DomainContractRef, SemanticProfileRef], DomainContractDescriptor]
    ),
) -> DomainContractDescriptor:
    if revision.graph_schema not in {NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA}:
        raise KnowledgeReadContextIntegrityError("native source context is not a native revision")
    if callable(domain_contract):
        domain_contract = domain_contract(
            revision.domain_contract_ref, revision.semantic_profile_ref
        )
    domain_snapshot = DomainContractDescriptor.model_validate(
        domain_contract.model_dump(mode="json")
    )
    if (
        domain_snapshot.domain_id != revision.domain_contract_ref.domain_id
        or domain_snapshot.domain_revision != revision.domain_contract_ref.domain_revision
        or canonical_sha256(domain_snapshot.model_dump(mode="json"))
        != revision.domain_contract_ref.descriptor_sha256
    ):
        raise KnowledgeReadContextIntegrityError("native source context domain pin mismatch")
    return domain_snapshot


def refresh_native_text_source_access_context(
    *,
    repository: NativeSourceEvidenceRepository,
    context: NativeTextSourceAccessContext[_MembershipT],
) -> NativeTextSourceAccessContext[_MembershipT]:
    """Refresh source authority without reloading immutable Graph membership.

    The repository must be the authority that opened the original context. The
    exact parsed revision and its audience/domain inputs remain pinned; only
    the source view advances. Body reads still perform normal admission checks.
    """
    _validate_refresh_identity(context)
    view = repository.open_native_source_view(context.space_id)
    return _with_refreshed_view(repository, context, view)


@contextmanager
def refresh_native_text_source_access_scope(
    *,
    repository: NativeSourceEvidenceRepository,
    context: NativeTextSourceAccessContext[_MembershipT],
) -> Iterator[NativeTextSourceAccessContext[_MembershipT]]:
    """Refresh one exact read while allowing its owner to share a read connection."""
    _validate_refresh_identity(context)
    open_scope = getattr(repository, "open_native_source_read_scope", None)
    if open_scope is None:
        view = repository.open_native_source_view(context.space_id)
        yield _with_refreshed_view(repository, context, view)
        return
    with open_scope(context.space_id) as view:
        yield _with_refreshed_view(repository, context, view)


def _validate_refresh_identity(context: NativeTextSourceAccessContext) -> None:
    if isinstance(context.parsed, _AdmittedSupportMembership):
        raise KnowledgeReadContextIntegrityError("record support requires fresh admission")
    identity = context.parsed.identity
    if (
        not context.space_id.strip()
        or not context.revision_id.strip()
        or identity.space_id != context.space_id
        or identity.revision_id != context.revision_id
        or identity.graph_schema not in {NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA}
    ):
        raise KnowledgeReadContextIntegrityError("native source context identity mismatch")


def _with_refreshed_view(
    repository: NativeSourceEvidenceRepository,
    context: NativeTextSourceAccessContext[_MembershipT],
    view: NativeTextSourceView,
) -> NativeTextSourceAccessContext[_MembershipT]:
    if isinstance(context.parsed, _RecordSourceMembership):
        context.parsed.revalidate(repository, view.epoch)
    if view.epoch < context.source_view.epoch:
        raise KnowledgeReadContextIntegrityError("native source authority epoch moved backwards")
    return replace(context, source_view=view)


@dataclass(frozen=True, slots=True)
class NativeTextSourceMetadata:
    """Authorized navigation metadata, not a body/span verification receipt."""

    source_artifact: SourceArtifactV3
    source_revision: SourceRevisionV2
    evidence_ref_ids: tuple[str, ...]
    origin: NativeTextSourceOriginV1 | None


@dataclass(frozen=True, slots=True)
class NativeTextSourceCatalog:
    """All eligible metadata in one pinned source context, without reading bodies."""

    space_id: str
    revision_id: str
    source_authority_epoch: int
    sources: tuple[NativeTextSourceMetadata, ...]
    complete: bool


def _eligible_evidence(
    context: NativeTextSourceAccessContext,
    evidence: ParsedEvidenceRef,
) -> bool:
    return (
        evidence.can_open_source
        and evidence.can_highlight_span
        and evidence.source_revision_id is not None
        and evidence.source_span_ref_id is not None
        and all(
            item.schema_term in context.source_annotation_schemas
            for item in evidence.domain_metadata
        )
    )


def _metadata_allowed(
    context: NativeTextSourceAccessContext,
    evidence: ParsedEvidenceRef,
    artifact: SourceArtifactV3,
    revision: SourceRevisionV2,
) -> bool:
    """One owner for the shared metadata identity and access decision."""
    if artifact.source_artifact_id != evidence.source_artifact_id:
        raise NativeTextSourceAccessIntegrityError("artifact identity mismatch")
    if artifact.status != "active" or artifact.current_revision_id != revision.source_revision_id:
        return False
    if revision.source_artifact_id != artifact.source_artifact_id:
        raise NativeTextSourceAccessIntegrityError("revision artifact binding mismatch")
    if revision.source_revision_id != evidence.source_revision_id:
        raise NativeTextSourceAccessIntegrityError("revision identity mismatch")
    if revision.body_storage != "dm_native_utf8_body_v1":
        raise NativeTextSourceAccessIntegrityError("body storage kind mismatch")
    return _contract_visibility_visible(
        artifact,
        audience=context.audience_labels,
        declared_labels=context.declared_visibility_labels,
    ) and all(
        item.schema_term in context.source_annotation_schemas for item in artifact.domain_metadata
    )


def list_admitted_native_text_sources(
    context: NativeTextSourceAccessContext,
    *,
    evidence_ref_ids: Sequence[str] | None = None,
) -> NativeTextSourceCatalog:
    """Discover authorized metadata; selected reads still verify bytes and proofs.

    Missing metadata yields partial discovery. Visibility exclusions do not disclose
    the excluded source or make an authorized audience's catalogue partial.
    """
    pairs = {}
    evidence_by_id = context.parsed.evidence_by_id
    candidates = (
        evidence_by_id.values()
        if evidence_ref_ids is None
        else (evidence_by_id.get(identity) for identity in dict.fromkeys(evidence_ref_ids))
    )
    for evidence in candidates:
        if evidence is not None and _eligible_evidence(context, evidence):
            pairs.setdefault((evidence.source_artifact_id, evidence.source_revision_id), []).append(
                evidence
            )
    try:
        snapshot = context.source_view.get_native_metadata_snapshot(
            artifact_ids=sorted({pair[0] for pair in pairs}),
            revision_ids=sorted({pair[1] for pair in pairs}),
        )
        complete, sources = True, []
        for (artifact_id, revision_id), evidence in sorted(pairs.items()):
            artifact, revision = (
                snapshot.provenance.get_artifact(artifact_id),
                snapshot.provenance.get_revision(revision_id),
            )
            if artifact is None or revision is None:
                complete = False
                continue
            allowed = tuple(
                sorted(
                    row.evidence_ref_id
                    for row in evidence
                    if _metadata_allowed(context, row, artifact, revision)
                )
            )
            if allowed:
                sources.append(
                    NativeTextSourceMetadata(
                        source_artifact=artifact.model_copy(deep=True),
                        source_revision=revision.model_copy(deep=True),
                        evidence_ref_ids=allowed,
                        origin=snapshot.get_origin(artifact_id, revision_id),
                    )
                )
    except PersistenceUnavailableError:
        raise
    except PersistenceIntegrityError as exc:
        raise NativeTextSourceAccessIntegrityError("source metadata integrity failed") from exc
    return NativeTextSourceCatalog(
        space_id=context.space_id,
        revision_id=context.revision_id,
        source_authority_epoch=context.source_view.epoch,
        sources=tuple(sources),
        complete=complete,
    )


def _unavailable() -> NativeTextSourceAccessV1:
    return NativeTextSourceAccessV1(status="unavailable")


def open_admitted_native_span(
    context: NativeTextSourceAccessContext,
    pin: NativeTextSpanPin,
) -> NativeTextPassage | None:
    """Reopen just one selected, authorized span in the pinned source view."""
    length = pin.end_byte - pin.start_byte
    if not 0 < length <= MAX_NATIVE_TEXT_PASSAGE_BYTES:
        return None
    evidence = context.parsed.get_evidence(pin.evidence_ref_id)
    if evidence is None or not _eligible_evidence(context, evidence) or (
        evidence.source_artifact_id, evidence.source_revision_id, evidence.source_span_ref_id
    ) != (pin.source_artifact_id, pin.source_revision_id, pin.span_id):
        return None

    load = getattr(context.source_view, "get_native_text_span", None)
    if load is None:
        raise PersistenceUnavailableError("bounded native span reads unavailable for this source")
    try:
        source: StoredNativeTextSpan | None = load(
            pin, allow=partial(_metadata_allowed, context, evidence),
        )
    except PersistenceIntegrityError as exc:
        raise NativeTextSourceAccessIntegrityError("source record integrity failed") from exc
    if source is None:
        return None
    if not pin.matches(source.span_proof, source.content_sha256):
        raise NativeTextSourceAccessIntegrityError("bounded source span differs from its pin")
    return NativeTextPassage(
        pin, _verified_native_span_text(context, source), source.authority_epoch, source.body_size,
    )


def _verified_native_span_text(
    context: NativeTextSourceAccessContext, source: StoredNativeTextSpan,
) -> str:
    proof = source.span_proof
    if (
        not 0 <= source.authority_epoch <= context.source_view.epoch
        or proof.end_byte > source.body_size
        or len(source.span_bytes) != proof.end_byte - proof.start_byte
        or len(source.span_bytes) >= source.body_size
        or len(source.span_bytes) > MAX_NATIVE_TEXT_PASSAGE_BYTES
        or hashlib.sha256(source.span_bytes).hexdigest() != proof.slice_sha256
    ):
        raise NativeTextSourceAccessIntegrityError(
            "bounded source span differs from committed bytes"
        )
    try:
        return source.span_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise NativeTextSourceAccessIntegrityError("span is not valid UTF-8") from exc


def rank_native_span_matches(
    matches: Sequence[NativeTextSpanMatch],
) -> tuple[NativeTextSpanMatch, ...]:
    """Order already authorized hits from one search scope without opening text.

    Count each term once per source revision, regardless of passage overlap.
    Distinct term count remains primary. Prefer rarer terms on ties, then
    preserve input order. This does not authorize reading any returned pin.
    """
    sources: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for match in matches:
        key = (match.pin.source_artifact_id, match.pin.source_revision_id)
        for term in match.matched_terms:
            sources[term].add(key)

    def order(match: NativeTextSpanMatch) -> tuple[int, float]:
        weight = fsum(1 / len(sources[term]) for term in match.matched_terms)
        return -len(match.matched_terms), -weight

    return tuple(sorted(matches, key=order))


def _partitioned_matches(
    context: NativeTextSourceAccessContext,
    scanned: Sequence[tuple[NativeTextSpanPin, StoredNativeSpanTerms]],
) -> set[str]:
    """Suppress a parent only with a full, equally qualified partition in this scan."""
    groups: dict[tuple[str, ...], list[NativeTextSpanMatch]] = defaultdict(list)
    for pin, row in scanned:
        evidence = context.parsed.get_evidence(pin.evidence_ref_id)
        if evidence is None:
            raise NativeTextSourceAccessIntegrityError("missing scanned passage evidence")
        key = (
            pin.source_artifact_id,
            pin.source_revision_id,
            pin.content_sha256,
            evidence.evidence_role,
            canonical_json(
                [
                    (entry.schema_term, thaw_json_value(entry.payload))
                    for entry in evidence.domain_metadata
                ]
            ),
        )
        groups[key].append(NativeTextSpanMatch(pin, tuple(row.matched_terms)))

    redundant = set()
    for group in groups.values():
        # Include zero-hit children in the geometry proof. A partial scan,
        # a gap or a term split across a boundary cannot erase a match.
        ordered = sorted(group, key=lambda match: match.pin.start_byte)
        shortest: dict[int, int] = {}
        for part in group:
            start, end = part.pin.start_byte, part.pin.end_byte
            if start not in shortest or end < shortest[start]:
                shortest[start] = end
        for parent in group:
            start, end = parent.pin.start_byte, parent.pin.end_byte
            if not parent.matched_terms or shortest[start] >= end:
                continue
            # Track every reachable boundary. A short dead end must not hide
            # another partition. One child must answer the same literal query
            # even when the consumer is only allowed to choose one hit.
            # Keep a shared passage when two children each have evidence.
            unmatched = {start}
            preserved: set[int] = set()
            for part in ordered:
                left, right = part.pin.start_byte, part.pin.end_byte
                if right > end or (left == start and right == end):
                    continue
                if not part.matched_terms:
                    if left in unmatched:
                        unmatched.add(right)
                    if left in preserved:
                        preserved.add(right)
                elif left in unmatched and set(part.matched_terms) == set(parent.matched_terms):
                    preserved.add(right)
            if end in preserved:
                redundant.add(parent.pin.evidence_ref_id)
    return redundant


def search_admitted_native_spans(
    context: NativeTextSourceAccessContext,
    evidence_ref_ids: Sequence[str],
    terms: Sequence[str],
    *,
    transfer_waves: int = 1,
    max_matches: int = MAX_NATIVE_SPAN_SEARCH_MATCHES,
    prefer_partitions: bool = False,
) -> NativeTextSpanSearch:
    """Return ranked term matches and exact pins without transferring prose to callers.

    Candidate work is bounded by the existing one-to-four passage waves in a
    single source snapshot. A caller can keep more matches for its own ordering.
    Incomplete results leave omitted evidence unexplored.

    With prefer_partitions, drop a coarser hit only when authorized children
    in this batch cover its exact interval with identical role and domain
    metadata, one child preserves all hits and the other children have none.
    Historical opens and default search retain every original reference.
    """
    if type(transfer_waves) is not int or not 1 <= transfer_waves <= MAX_NATIVE_TEXT_PASSAGE_WAVES:
        raise ValueError("invalid native passage transfer wave count")
    candidate_limit = MAX_NATIVE_SPAN_SEARCH_CANDIDATES * transfer_waves
    if type(max_matches) is not int or not 1 <= max_matches <= candidate_limit:
        raise ValueError("native span search matches exceed the candidate limit")
    if isinstance(terms, str) or not 1 <= len(terms) <= MAX_NATIVE_SPAN_SEARCH_TERMS:
        raise ValueError("native span search requires 1 to 16 literal terms")
    if any(len(term) > 64 or not re.fullmatch(r"\w+", term) for term in terms):
        raise ValueError("native span search requires word tokens up to 64 characters")
    requested_terms = tuple(sorted({term.casefold() for term in terms}))
    load = getattr(context.source_view, "read_native_evidence_terms", None)
    scanned: tuple[tuple[NativeTextSpanPin, StoredNativeSpanTerms], ...]
    scanned, complete = _read_native_evidence_rows(
        context, evidence_ref_ids[:candidate_limit],
        load=None if load is None else partial(load, terms=requested_terms),
        transfer_waves=transfer_waves,
    )
    redundant = _partitioned_matches(context, scanned) if prefer_partitions else set()
    matches = [
        NativeTextSpanMatch(pin, tuple(sorted(row.matched_terms)))
        for pin, row in scanned if row.matched_terms and pin.evidence_ref_id not in redundant
    ]
    matches.sort(key=lambda match: -len(match.matched_terms))
    return NativeTextSpanSearch(
        context.revision_id, context.source_view.epoch,
        tuple(matches[:max_matches]),
        complete and len(evidence_ref_ids) <= candidate_limit and len(matches) <= max_matches,
        len(scanned), sum(pin.end_byte - pin.start_byte for pin, _ in scanned),
    )


def open_admitted_native_evidence_spans(
    context: NativeTextSourceAccessContext,
    evidence_ref_ids: Sequence[str],
    *,
    transfer_waves: int = 1,
    reserve_transfer: NativeSpanTransferReservation | None = None,
    reuse_transfer: NativeSpanTransferReuse | None = None,
) -> NativeTextPassageBatch:
    """Open proper published spans by unique evidence IDs in caller order.

    Unavailable entries contain no text. A storage integrity error refuses
    the call. A scope or transfer limit can leave the result incomplete.
    An optional caller reservation sees the admitted artifact, revision,
    proof and full body size before any selected bytes are read. Reservations
    charge attempted transfers, including bytes made unavailable by a later
    failure. A refusal leaves its ordered slot empty and makes the batch
    incomplete. Term nomination and historical citation reopen do not reserve.

    An optional reuse hook supplies bytes for an already authorized span, or
    returns None to request the ordinary transfer. Reused bytes still count
    against the same source and wave result limits and pass the same current
    stored-body and slice integrity checks. Only fresh transfers reserve bytes.
    """
    if type(transfer_waves) is not int or not 1 <= transfer_waves <= MAX_NATIVE_TEXT_PASSAGE_WAVES:
        raise ValueError("invalid native passage transfer wave count")
    if (
        isinstance(evidence_ref_ids, str)
        or len(evidence_ref_ids) > MAX_NATIVE_TEXT_PASSAGE_BATCH_SPANS * transfer_waves
    ):
        raise ValueError("native passage batch exceeds its span limit")
    if any(not isinstance(identity, str) or not identity.strip() for identity in evidence_ref_ids):
        raise ValueError("native passage batch requires nonempty evidence IDs")
    if len(set(evidence_ref_ids)) != len(evidence_ref_ids):
        raise ValueError("native passage batch repeats an evidence ID")
    load = getattr(context.source_view, "read_native_evidence_spans", None)
    if load is not None and reserve_transfer is not None:
        load = partial(load, reserve_transfer=reserve_transfer)
    if load is not None and reuse_transfer is not None:
        load = partial(load, reuse_transfer=reuse_transfer)
    scanned: tuple[tuple[NativeTextSpanPin, StoredNativeTextSpan], ...]
    scanned, complete = _read_native_evidence_rows(
        context, evidence_ref_ids, load=load, transfer_waves=transfer_waves,
    )
    by_id = {
        pin.evidence_ref_id: NativeTextPassage(
            pin, _verified_native_span_text(context, source), source.authority_epoch,
            source.body_size,
        )
        for pin, source in scanned
    }
    return NativeTextPassageBatch(
        tuple(by_id.get(identity) for identity in evidence_ref_ids), complete,
    )


_StoredSpan = TypeVar("_StoredSpan", StoredNativeTextSpan, StoredNativeSpanTerms)


def _read_native_evidence_rows(
    context: NativeTextSourceAccessContext,
    evidence_ref_ids: Sequence[str],
    *,
    load: Callable[..., tuple[tuple[_StoredSpan, ...], bool]] | None,
    transfer_waves: int,
) -> tuple[tuple[tuple[NativeTextSpanPin, _StoredSpan], ...], bool]:
    evidence_by_key = {}
    evidence_by_id = {}
    for identity in evidence_ref_ids:
        if not isinstance(identity, str) or not identity.strip():
            continue
        evidence = context.parsed.get_evidence(identity)
        if evidence is not None and _eligible_evidence(context, evidence):
            key = (
                evidence.source_artifact_id, cast(str, evidence.source_revision_id),
                cast(str, evidence.source_span_ref_id),
            )
            evidence_by_key[key] = evidence
            evidence_by_id[evidence.evidence_ref_id] = evidence

    if not evidence_by_key:
        return (), True

    def allow(
        key: tuple[str, str, str],
        artifact: SourceArtifactV3,
        revision: SourceRevisionV2,
        proof: NativeUtf8SpanProofV1,
    ) -> bool:
        evidence = evidence_by_key[key]
        if proof.evidence_ref_id != evidence.evidence_ref_id:
            raise NativeTextSourceAccessIntegrityError("published span evidence mismatch")
        return _metadata_allowed(context, evidence, artifact, revision)

    if load is None:
        raise PersistenceUnavailableError("bounded passage batch unavailable for this source")
    try:
        scanned, complete = load(tuple(evidence_by_key), allow=allow, transfer_waves=transfer_waves)
    except PersistenceIntegrityError as exc:
        raise NativeTextSourceAccessIntegrityError("native passage batch integrity failed") from exc
    scanned_bytes = sum(
        source.span_proof.end_byte - source.span_proof.start_byte for source in scanned
    )
    if (
        len(scanned) > len(evidence_by_key)
        or scanned_bytes > MAX_NATIVE_TEXT_PASSAGE_BATCH_BYTES * transfer_waves
    ):
        raise NativeTextSourceAccessIntegrityError("native passage batch exceeded its scan limit")
    passages = []
    seen = set()
    for source in scanned:
        proof = source.span_proof
        evidence = evidence_by_id.get(proof.evidence_ref_id)
        if evidence is None or proof.evidence_ref_id in seen or (
            evidence.source_revision_id, evidence.source_span_ref_id
        ) != (
            proof.source_revision_id, proof.span_id,
        ):
            raise NativeTextSourceAccessIntegrityError("passage batch left its evidence scope")
        width = proof.end_byte - proof.start_byte
        if (
            not 0 <= source.authority_epoch <= context.source_view.epoch
            or proof.end_byte > source.body_size
            or not 0 < width < source.body_size
            or width > MAX_NATIVE_TEXT_PASSAGE_BYTES
        ):
            raise NativeTextSourceAccessIntegrityError("passage batch exceeded its span limit")
        seen.add(proof.evidence_ref_id)
        passages.append((
            NativeTextSpanPin(
                evidence_ref_id=proof.evidence_ref_id, span_id=proof.span_id,
                source_artifact_id=evidence.source_artifact_id,
                source_revision_id=proof.source_revision_id,
                content_sha256=source.content_sha256,
                start_byte=proof.start_byte, end_byte=proof.end_byte,
                slice_sha256=proof.slice_sha256,
            ),
            source,
        ))
    return tuple(passages), complete


def open_admitted_native_text(
    context: NativeTextSourceAccessContext,
    evidence_ref_id: str,
) -> NativeTextSourceAccessV1:
    """Return exact verified body bytes only through evidence in the pinned child."""
    opened, _ = _open_admitted_native_text_record(context, evidence_ref_id)
    return opened


def _open_admitted_native_text_record(
    context: NativeTextSourceAccessContext,
    evidence_ref_id: str,
) -> tuple[NativeTextSourceAccessV1, StoredNativeTextSource | None]:
    """Return the source record only after its exact evidence open succeeds."""
    if not isinstance(evidence_ref_id, str) or not evidence_ref_id.strip():
        return _unavailable(), None
    evidence = context.parsed.get_evidence(evidence_ref_id)
    if evidence is None or not _eligible_evidence(context, evidence):
        return _unavailable(), None

    try:
        source = context.source_view.get_native_text_source(
            source_artifact_id=evidence.source_artifact_id,
            # _eligible_evidence established both frozen fields are non-None.
            source_revision_id=cast(str, evidence.source_revision_id),
            span_id=cast(str, evidence.source_span_ref_id),
        )
    except PersistenceUnavailableError:
        raise
    except PersistenceIntegrityError as exc:
        raise NativeTextSourceAccessIntegrityError("source record integrity failed") from exc
    opened = _verify_opened_source(context, evidence, source)
    return opened, source if opened.status == "available" else None


def open_admitted_native_text_batch(
    context: NativeTextSourceAccessContext,
    evidence_ref_ids: Sequence[str],
) -> tuple[NativeTextSourceAccessV1, ...]:
    """Open evidence in caller order using one pinned source view."""
    load = getattr(context.source_view, "get_native_text_sources", None)
    records = _open_admitted_native_text_records(context, evidence_ref_ids, load=load)
    return tuple(opened for opened, _ in records)


def _open_admitted_native_text_records(
    context: NativeTextSourceAccessContext,
    evidence_ref_ids: Sequence[str],
    *,
    load: Callable[
        [Sequence[tuple[str, str, str]]], Sequence[StoredNativeTextSource | None]
    ] | None,
) -> tuple[tuple[NativeTextSourceAccessV1, StoredNativeTextSource | None], ...]:
    if load is None:
        return tuple(_open_admitted_native_text_record(context, item) for item in evidence_ref_ids)

    results: list[tuple[NativeTextSourceAccessV1, StoredNativeTextSource | None]] = [
        (_unavailable(), None) for _ in evidence_ref_ids
    ]
    eligible = []
    for index, evidence_id in enumerate(evidence_ref_ids):
        if not isinstance(evidence_id, str) or not evidence_id.strip():
            continue
        evidence = context.parsed.get_evidence(evidence_id)
        if evidence is not None and _eligible_evidence(context, evidence):
            eligible.append((index, evidence))
    if not eligible:
        return tuple(results)

    try:
        sources = load(tuple(
            (
                evidence.source_artifact_id,
                cast(str, evidence.source_revision_id),
                cast(str, evidence.source_span_ref_id),
            )
            for _, evidence in eligible
        ))
    except PersistenceIntegrityError as exc:
        raise NativeTextSourceAccessIntegrityError("source record integrity failed") from exc
    verified_bodies: dict[int, tuple[str, str]] = {}
    for (index, evidence), source in zip(eligible, sources, strict=True):
        opened = _verify_opened_source(context, evidence, source, verified_bodies)
        results[index] = opened, source if opened.status == "available" else None
    return tuple(results)


def _verify_opened_source(
    context: NativeTextSourceAccessContext,
    evidence: ParsedEvidenceRef,
    source: StoredNativeTextSource | None,
    verified_bodies: dict[int, tuple[str, str]] | None = None,
) -> NativeTextSourceAccessV1:
    if source is None:
        return _unavailable()

    artifact = source.source_artifact
    revision = source.source_revision
    proof = source.span_proof
    if not _metadata_allowed(context, evidence, artifact, revision):
        return _unavailable()
    if proof.source_revision_id != revision.source_revision_id:
        raise NativeTextSourceAccessIntegrityError("span revision binding mismatch")
    if proof.evidence_ref_id != evidence.evidence_ref_id:
        raise NativeTextSourceAccessIntegrityError("span evidence binding mismatch")
    if proof.span_id != evidence.source_span_ref_id:
        raise NativeTextSourceAccessIntegrityError("span identity mismatch")

    body = source.body_bytes
    cached_body = None if verified_bodies is None else verified_bodies.get(id(body))
    try:
        if cached_body is None:
            body_digest = hashlib.sha256(body).hexdigest()
            body_text = body.decode("utf-8", errors="strict")
            if verified_bodies is not None:
                verified_bodies[id(body)] = (body_digest, body_text)
        else:
            body_digest, body_text = cached_body
        if body_digest != revision.content_sha256:
            raise NativeTextSourceAccessIntegrityError("body digest mismatch")
        if proof.end_byte > len(body):
            raise NativeTextSourceAccessIntegrityError("span exceeds body bounds")
        selected = body[proof.start_byte : proof.end_byte]
        selected.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise NativeTextSourceAccessIntegrityError(
            "stored body or span is not valid UTF-8"
        ) from exc
    if hashlib.sha256(selected).hexdigest() != proof.slice_sha256:
        raise NativeTextSourceAccessIntegrityError("span digest mismatch")

    return NativeTextSourceAccessV1(
        status="available",
        evidence_ref_id=evidence.evidence_ref_id,
        source_artifact_id=artifact.source_artifact_id,
        source_revision_id=revision.source_revision_id,
        body_sha256=body_digest,
        body_text=body_text,
        span_start_byte=proof.start_byte,
        span_end_byte=proof.end_byte,
        span_sha256=proof.slice_sha256,
        source_authority_epoch=source.authority_epoch,
    )
