"""Revision-local completeness proofs for a derived selective read projection.

A publisher derives this directory from verified immutable revision facts.
Readers authenticate it against an expected digest obtained from the authority
that activated the projection. The projection cannot authenticate itself.
Source admission and current source visibility are checked separately.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from typing import Any, Literal

from dungeonmind.contracts.base import DungeonMindModel
from dungeonmind.contracts.vnext.common import Sha256Hex
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError, PersistenceUnavailableError

from ._read_artifact import parse_verified_source_rows
from .builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from .event_passage_reads import (
    MAX_EVENT_PASSAGE_SOURCES,
    MAX_EVENT_PASSAGE_SUBJECTS,
    EventPassageTerms,
)
from .materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from .model import ParsedKnowledgeRevision
from .records import ParsedEntityRefValue, StoredKnowledgeRevision

_RECORD_IDS = {
    "entities": "entity_id",
    "assertions": "assertion_id",
    "aliases": "alias_id",
    "evidence": "evidence_ref_id",
}
_EMPTY_BUCKET_DIGEST = canonical_sha256([])


_BUCKET_FAMILIES = frozenset(
    ("lexical", "predicate", "term", "subject", "aliases", "outgoing", "incoming")
)
SOURCE_SUPPORT_PAGE_SIZE = 32
SOURCE_SUPPORT_DIRECTORY = "source_support_directory"
SOURCE_SUPPORT_PAGE = "source_support_page"
SUBJECT_ASSERTION_COUNT = "subject_assertion_count"
SUBJECT_ASSERTION_PARTITION = "subject_assertion_partition"
_SOURCE_SUPPORT_FAMILIES = {
    SOURCE_SUPPORT_DIRECTORY, SOURCE_SUPPORT_PAGE, SUBJECT_ASSERTION_COUNT,
    SUBJECT_ASSERTION_PARTITION,
}
_V2_BUCKET_FAMILIES = _BUCKET_FAMILIES | _SOURCE_SUPPORT_FAMILIES
_MAX_EVENT_DIRECTORY_MEMBERS = 16_384
_MAX_EVENT_DIRECTORY_ENTRIES = 8_192
_MAX_EVENT_DIRECTORY_DEPENDENCIES = 16_384
_MAX_EVENT_DIRECTORY_BYTES = 4 * 1024 * 1024


class _SelectiveReadProofWire(DungeonMindModel):
    format_version: Literal["dm_selective_read_proof_v1", "dm_selective_read_proof_v2"]
    space_id: str
    revision_id: str
    revision_sha256: Sha256Hex
    payload_sha256: Sha256Hex
    event_terms: EventPassageTerms | None = None
    records: dict[str, dict[str, Sha256Hex]]
    buckets: dict[str, dict[str, Sha256Hex]]


@dataclass(frozen=True, slots=True)
class SelectiveReadProof:
    """Authenticated, deeply immutable seal directory for the checked pin."""

    event_terms: EventPassageTerms | None
    records: Mapping[str, Mapping[str, str]]
    buckets: Mapping[str, Mapping[str, str]]


@dataclass(frozen=True, slots=True)
class SelectiveReadProjection:
    proof: bytes
    records: dict[str, dict[str, dict[str, Any]]]
    buckets: dict[str, dict[str, list[Any]]]


def build_selective_read_proof(stored: StoredKnowledgeRevision) -> bytes:
    return build_selective_read_projection(stored).proof


def build_selective_read_projection(
    stored: StoredKnowledgeRevision, *, event_terms: EventPassageTerms | None = None,
) -> SelectiveReadProjection:
    """Derive the published rows and their seals from one verified revision."""
    revision = stored.revision
    if (
        revision.graph_schema not in {NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA}
        or revision.graph_payload_sha256 != stored.graph_payload_sha256
    ):
        raise PersistenceIntegrityError("selective proof requires an exact native revision")
    rows = stored.graph_payload
    records = {table: {row[key]: row for row in rows[table]} for table, key in _RECORD_IDS.items()}
    parsed = parse_verified_source_rows(stored, rows)
    if parsed is None:
        raise PersistenceIntegrityError("selective proof requires native revision facts")
    buckets: dict[str, dict[str, list[Any]]] = {
        name: {key: list(ids) for key, ids in index.items() if ids}
        for name, index in (
            ("lexical", parsed.lexical_assertion_index),
            ("predicate", parsed.predicate_assertion_index),
            ("term", parsed.term_ref_assertion_index),
            ("subject", parsed.assertions_by_subject),
            ("aliases", parsed.aliases_by_entity),
        )
    }
    for name, index in (
        ("outgoing", parsed.entity_ref_outgoing_assertions),
        ("incoming", parsed.entity_ref_incoming_assertions),
    ):
        edges: dict[str, list[Any]] = {}
        for key, ids in index.items():
            if not ids:
                continue
            entries = []
            for identifier in ids:
                assertion = parsed.assertions_by_id[identifier]
                if not isinstance(assertion.value, ParsedEntityRefValue):
                    raise PersistenceIntegrityError("selective edge bucket contains a non-edge")
                entries.append([identifier, assertion.subject_entity_id, assertion.value.entity_id])
            edges[key] = entries
        buckets[name] = edges

    if event_terms is not None:
        selectors = {
            key: _partition_selector(
                assertion, parsed.assertions_by_id[key].metadata.evidence_groups,
            )
            for key, assertion in records["assertions"].items()
        }
        placement = {
            key: value for key, value in selectors.items()
            if event_partition_matches(value, event_terms, include_labels=False)
        }
        subjects = {
            key: value for key, value in selectors.items()
            if event_partition_matches(value, event_terms, include_labels=True)
        }
        buckets.update(_source_support_buckets(parsed, placement))
        buckets.update(_subject_assertion_buckets(parsed, subjects))
        _qualify_event_directory(
            buckets[SOURCE_SUPPORT_DIRECTORY], max_keys=MAX_EVENT_PASSAGE_SOURCES,
        )
        _qualify_event_directory(
            buckets[SUBJECT_ASSERTION_COUNT], max_keys=MAX_EVENT_PASSAGE_SUBJECTS,
        )

    proof = _SelectiveReadProofWire(
        format_version=(
            "dm_selective_read_proof_v2"
            if event_terms is not None else "dm_selective_read_proof_v1"
        ),
        space_id=revision.space_id,
        revision_id=revision.revision_id,
        revision_sha256=canonical_sha256(revision.model_dump(mode="json")),
        payload_sha256=stored.graph_payload_sha256,
        event_terms=event_terms,
        records={
            table: {key: canonical_sha256(row) for key, row in values.items()}
            for table, values in records.items()
        },
        buckets={
            family: {key: canonical_sha256(ids) for key, ids in values.items()}
            for family, values in buckets.items()
        },
    )


    return SelectiveReadProjection(
        proof=canonical_json(proof.model_dump(mode="json", exclude_none=True)).encode("utf-8"),
        records=records,
        buckets=buckets,
    )


def _qualify_event_directory(
    directory: Mapping[str, Sequence[Any]], *, max_keys: int,
) -> None:
    """Bound the worst allowed read shape before any Event activation is written.

    Each metric uses its own worst-case choice of keys. Dependency accounting
    charges each reference even if the query can reuse a previously verified row.
    """
    widths = []
    members = []
    references = []
    sizes = []
    for entries in directory.values():
        widths.append(len(entries))
        members.append(sum(count for _, _, count in entries))
        references.append(sum(len(selector["evidence_ref_ids"]) for _, selector, _ in entries))
        sizes.append(len(canonical_json(entries).encode("utf-8")))

    for values, maximum, label in (
        (widths, _MAX_EVENT_DIRECTORY_ENTRIES, "partitions"),
        (members, _MAX_EVENT_DIRECTORY_MEMBERS, "candidate members"),
        (references, _MAX_EVENT_DIRECTORY_DEPENDENCIES, "evidence references"),
        (sizes, _MAX_EVENT_DIRECTORY_BYTES, "directory bytes"),
    ):
        if sum(sorted(values, reverse=True)[:max_keys]) > maximum:
            raise PersistenceUnavailableError(f"Event projection exceeds the {label} ceiling")


def source_support_key(artifact_id: str, revision_id: str) -> str:
    return canonical_sha256([artifact_id, revision_id])


def _source_support_buckets(
    parsed: ParsedKnowledgeRevision, selectors: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, list[Any]]]:
    postings: dict[str, dict[str, list[list[str]]]] = {}
    partitions: dict[str, dict[str, Any]] = {}
    for evidence_id, evidence in parsed.evidence_by_id.items():
        if (
            evidence.evidence_role != "support"
            or not evidence.can_open_source
            or not evidence.can_highlight_span
            or not evidence.source_revision_id
            or not evidence.source_span_ref_id
        ):
            continue
        key = source_support_key(evidence.source_artifact_id, evidence.source_revision_id)
        for assertion_id in parsed.evidence_supporters.get(evidence_id, ()):
            selector = selectors.get(assertion_id)
            if selector is None:
                continue
            if "evidence_groups" in selector:
                # A posting can rely only on a complete group containing its own span.
                groups = [group for group in selector["evidence_groups"] if evidence_id in group]
                if not groups:
                    continue
                selector = {
                    **selector, "evidence_groups": groups,
                    "evidence_ref_ids": sorted({ref for group in groups for ref in group}),
                }
            group = canonical_sha256(selector)
            partitions[group] = selector
            postings.setdefault(key, {}).setdefault(group, []).append([assertion_id, evidence_id])
    directory: dict[str, list[Any]] = {}
    pages: dict[str, list[Any]] = {}
    for key, groups in postings.items():
        directory[key] = []
        for group, entries in sorted(groups.items()):
            entries.sort()
            directory[key].append([group, partitions[group], len(entries)])
            for offset in range(0, len(entries), SOURCE_SUPPORT_PAGE_SIZE):
                page = offset // SOURCE_SUPPORT_PAGE_SIZE
                pages[f"{key}:{group}:{page}"] = entries[offset:offset + SOURCE_SUPPORT_PAGE_SIZE]
    return {SOURCE_SUPPORT_DIRECTORY: directory, SOURCE_SUPPORT_PAGE: pages}


def _partition_selector(
    assertion: Mapping[str, Any], evidence_groups: tuple[tuple[str, ...], ...] | None,
) -> dict[str, Any]:
    metadata = assertion["metadata"]
    value = assertion["value"]
    temporal = metadata["temporal_scope"]
    selector = {
        **{
            name: metadata.get(name)
            for name in ("scope", "visibility", "standing", "lifecycle", "evidence_ref_ids")
        },
        "predicate": assertion["predicate"],
        "value_kind": value["kind"],
        "self_edge": value.get("entity_id") == assertion["subject_entity_id"],
        "claim_mode": metadata["claim_mode"],
        "metadata_schemas": sorted({item["schema"] for item in metadata["domain_metadata"]}),
        "temporal_schema": temporal.get("schema") if temporal["kind"] == "domain_ref" else None,
    }
    if evidence_groups is not None:
        selector["evidence_groups"] = [list(group) for group in evidence_groups]
    return selector


def event_partition_matches(
    selector: Mapping[str, Any], terms: EventPassageTerms, *, include_labels: bool,
) -> bool:
    return (
        selector["predicate"] == terms.placement_predicate
        and selector["value_kind"] == "entity_ref"
        and not selector["self_edge"]
        and selector["claim_mode"] == terms.observed_claim_mode
        and selector["temporal_schema"] == terms.temporal_schema
    ) or (
        include_labels and selector["predicate"] == terms.label_predicate
        and selector["value_kind"] == "literal"
    )


def _subject_assertion_buckets(
    parsed: ParsedKnowledgeRevision, selectors: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, list[Any]]]:
    directory: dict[str, list[Any]] = {}
    partitions: dict[str, list[Any]] = {}
    for subject, ids in parsed.assertions_by_subject.items():
        groups: dict[str, tuple[dict[str, Any], list[str]]] = {}
        for identifier in ids:
            selector = selectors.get(identifier)
            if selector is None:
                continue
            group = canonical_sha256(selector)
            groups.setdefault(group, (selector, []))[1].append(identifier)
        entries = []
        for group, (selector, members) in sorted(groups.items()):
            key = canonical_sha256([subject, group])
            entries.append([group, selector, len(members)])
            partitions[key] = sorted(members)
        if entries:
            directory[subject] = entries
    return {SUBJECT_ASSERTION_COUNT: directory, SUBJECT_ASSERTION_PARTITION: partitions}


def open_selective_read_proof(
    content: bytes,
    *,
    expected_sha256: str,
    revision: KnowledgeRevision,
) -> SelectiveReadProof:
    if sha256(content).hexdigest() != expected_sha256:
        raise PersistenceIntegrityError("selective proof digest mismatch")
    try:
        proof = _SelectiveReadProofWire.model_validate_json(content)
    except ValueError as exc:
        raise PersistenceIntegrityError("selective proof is malformed") from exc
    if (proof.space_id, proof.revision_id, proof.revision_sha256, proof.payload_sha256) != (
        revision.space_id,
        revision.revision_id,
        canonical_sha256(revision.model_dump(mode="json")),
        revision.graph_payload_sha256,
    ):
        raise PersistenceIntegrityError("selective proof revision binding mismatch")
    if (proof.event_terms is not None) != (proof.format_version == "dm_selective_read_proof_v2"):
        raise PersistenceIntegrityError("selective proof Event vocabulary binding mismatch")
    families = (
        _V2_BUCKET_FAMILIES
        if proof.format_version == "dm_selective_read_proof_v2"
        else _BUCKET_FAMILIES
    )
    if proof.records.keys() != _RECORD_IDS.keys() or proof.buckets.keys() != families:
        raise PersistenceIntegrityError("selective proof families are incomplete or unknown")
    return SelectiveReadProof(
        event_terms=proof.event_terms,
        records=MappingProxyType(
            {key: MappingProxyType(value) for key, value in proof.records.items()}
        ),
        buckets=MappingProxyType(
            {key: MappingProxyType(value) for key, value in proof.buckets.items()}
        ),
    )


def verify_selective_buckets(
    proof: SelectiveReadProof,
    family: str,
    requested: Sequence[str],
    rows: Sequence[tuple[str, Sequence[Any]]],
) -> None:
    """Validate the complete ordered collection for each requested key."""
    seals = proof.buckets[family]
    keys = set(requested)
    if len(rows) != len(keys) or {key for key, _ in rows} != keys:
        raise PersistenceIntegrityError("selective posting buckets missing or duplicated")
    for key, ordered in rows:
        if canonical_sha256(list(ordered)) != seals.get(key, _EMPTY_BUCKET_DIGEST):
            raise PersistenceIntegrityError("selective posting bucket seal mismatch")


def verify_selective_records(
    proof: SelectiveReadProof,
    table: str,
    requested: Sequence[str],
    rows: Sequence[tuple[str, Mapping[str, Any]]],
) -> None:
    """Validate selected facts, including authenticated absence of a record."""
    seals = proof.records[table]
    expected = set(requested) & seals.keys()
    if len(rows) != len(expected) or {key for key, _ in rows} != expected:
        raise PersistenceIntegrityError("selective records missing or unexpected")
    for key, record in rows:
        if not isinstance(record, Mapping):
            raise PersistenceIntegrityError("selective record is not an object")
        if canonical_sha256(dict(record)) != seals[key]:
            raise PersistenceIntegrityError("selective record seal mismatch")
