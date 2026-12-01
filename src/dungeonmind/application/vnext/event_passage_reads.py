"""Compact navigation metadata from an exact, authorized Graph read."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Self

from pydantic import Field, model_validator

from dungeonmind.contracts.base import DungeonMindModel
from dungeonmind.contracts.vnext.common import NonBlankId, QualifiedTerm, Sha256Hex
from dungeonmind.domain.canonical import canonical_json

from .frozen_json import thaw_json_value
from .records import (
    ParsedAssertion,
    ParsedDomainTemporalScope,
    ParsedEntityRefValue,
    ParsedLiteralValue,
)

MAX_EVENT_PASSAGE_SOURCES = 48
MAX_EVENT_PASSAGE_PAGES = 64
MAX_EVENT_PASSAGE_SUBJECTS = 128
MAX_EVENT_PASSAGE_SUBJECT_ASSERTIONS = 32
MAX_EVENT_PASSAGE_ASSERTION_EVIDENCE = 16
MAX_EVENT_PASSAGE_RESULTS = 32
MAX_EVENT_PASSAGE_RESULT_BYTES = 32_768


class EventPassageSourcePin(DungeonMindModel):
    source_artifact_id: NonBlankId
    source_revision_id: NonBlankId
    content_sha256: Sha256Hex

    def identity(self) -> tuple[str, str, str]:
        return self.source_artifact_id, self.source_revision_id, self.content_sha256


class EventPassageTerms(DungeonMindModel):
    """Placement and label terms from the caller's verified domain/profile."""

    placement_predicate: QualifiedTerm
    label_predicate: QualifiedTerm
    observed_claim_mode: QualifiedTerm
    temporal_schema: QualifiedTerm


class EventPassageRequest(DungeonMindModel):
    graph_revision_id: NonBlankId
    sources: tuple[EventPassageSourcePin, ...] = Field(max_length=MAX_EVENT_PASSAGE_SOURCES)
    terms: EventPassageTerms
    source_priority: tuple[EventPassageSourcePin, ...] = Field(
        default=(), max_length=MAX_EVENT_PASSAGE_SOURCES,
    )
    limit: int = Field(default=MAX_EVENT_PASSAGE_RESULTS, ge=1, le=MAX_EVENT_PASSAGE_RESULTS)


    @model_validator(mode="after")
    def _validate_source_priority(self) -> Self:
        scope = {pin.identity() for pin in self.sources}
        priority = tuple(pin.identity() for pin in self.source_priority)
        if len(priority) != len(set(priority)):
            raise ValueError("event passage source priority pins must be unique")
        if any(pin not in scope for pin in priority):
            raise ValueError("event passage source priority pin is outside the exact request scope")
        return self

@dataclass(frozen=True, slots=True)
class EventPassage:
    event_id: str
    label: str
    placement_assertion_id: str
    timeline_entity_id: str
    evidence_ref_id: str
    source_artifact_id: str
    source_revision_id: str
    content_sha256: str
    span_id: str
    start_byte: int
    end_byte: int
    slice_sha256: str


@dataclass(frozen=True, slots=True)
class EventPassageResult:
    graph_revision_id: str
    source_authority_epoch: int
    complete: bool
    passages: tuple[EventPassage, ...]


def _bounded_passages(
    passages: Sequence[EventPassage], limit: int,
) -> tuple[tuple[EventPassage, ...], bool]:
    # Count the compact canonical JSON array, including separators and brackets.
    size = 2
    selected: list[EventPassage] = []
    for passage in passages[:limit]:
        size += len(canonical_json(asdict(passage)).encode("utf-8")) + bool(selected)
        if size > MAX_EVENT_PASSAGE_RESULT_BYTES:
            break
        selected.append(passage)
    return tuple(selected), len(selected) == len(passages)


def _observed(assertion: ParsedAssertion, terms: EventPassageTerms) -> bool:
    temporal = assertion.metadata.temporal_scope
    return (
        assertion.metadata.claim_mode == terms.observed_claim_mode
        and isinstance(temporal, ParsedDomainTemporalScope)
        and temporal.schema_term == terms.temporal_schema
    )


def _placement(assertion: ParsedAssertion, terms: EventPassageTerms) -> bool:
    return (
        assertion.predicate == terms.placement_predicate
        and _observed(assertion, terms)
        and isinstance(assertion.value, ParsedEntityRefValue)
        and assertion.value.entity_id != assertion.subject_entity_id
    )


def _event_labels(
    assertions: Sequence[ParsedAssertion], terms: EventPassageTerms,
) -> dict[str, str]:
    placements: dict[str, set[tuple[str, str]]] = defaultdict(set)
    labels: dict[str, set[str]] = defaultdict(set)
    for assertion in assertions:
        value = assertion.value
        if _placement(assertion, terms) and isinstance(value, ParsedEntityRefValue):
            temporal = assertion.metadata.temporal_scope
            assert isinstance(temporal, ParsedDomainTemporalScope)
            placements[assertion.subject_entity_id].add(
                (value.entity_id, canonical_json(thaw_json_value(temporal.payload)))
            )
        if (
            assertion.predicate == terms.label_predicate
            and isinstance(value, ParsedLiteralValue)
            and isinstance(value.value, str)
            and value.value.strip()
        ):
            labels[assertion.subject_entity_id].add(value.value)
    return {
        event: next(iter(names))
        for event, names in labels.items()
        if len(names) == 1 and len(placements[event]) == 1
    }
