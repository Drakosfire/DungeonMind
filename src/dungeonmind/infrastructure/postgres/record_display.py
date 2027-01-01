"""Authorized display facts from versioned records at the current head."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.admission import DomainAdmissionPolicy
from dungeonmind.application.vnext.provenance import KnowledgeProvenanceSnapshot
from dungeonmind.application.vnext.records import (
    ParsedEntityRefValue,
    ParsedLiteralValue,
    ParsedTermRefValue,
)
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2

from .database import PostgresDatabase
from .record_head import RecordHead
from .record_neighborhood import (
    DirectedRecordLink,
    _admit_rows,
    _candidate_snapshot,
    _read_snapshot,
)
from .vnext_sources import NativeSourceReadProjection

_Projection = ProjectionRequest | ProjectionRequestV2


@dataclass(frozen=True, slots=True)
class RecordDisplayText:
    assertion_id: str
    entity_id: str
    value: str


@dataclass(frozen=True, slots=True)
class RecordDisplayProvenance:
    artifact_ids: tuple[str, ...]
    revision_ids: tuple[str, ...]
    fingerprint: str


@dataclass(frozen=True, slots=True)
class VisibleRecordDisplay:
    head: RecordHead
    entity_ids: tuple[str, ...]
    admitted_assertion_count: int
    names: tuple[RecordDisplayText, ...]
    classifications: tuple[RecordDisplayText, ...]
    relationships: tuple[DirectedRecordLink, ...]
    provenance: RecordDisplayProvenance


def _current_assertions(conn: Connection[Any], space: str) -> list[dict[str, Any]]:
    return conn.execute(
        """SELECT record_id, body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
           ORDER BY record_id""",
        (space,),
    ).fetchall()


def read_visible_record_display(
    database: PostgresDatabase,
    *,
    name_predicate: str,
    classification_predicate: str,
    request: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], _Projection], bool],
) -> VisibleRecordDisplay:
    """Read the complete display for an authorized current scope and source epoch.

    All admitted assertions contribute presence and coverage. Only names,
    classifications and directed relationships carry claim values into the
    result. The result identifies the live read view and is separate from
    Core's canonical historical export.
    """
    selectors = (name_predicate, classification_predicate)
    if any(type(term) is not str or not term.strip() or term.strip() != term for term in selectors):
        raise ValueError("expected exact display predicates")
    if name_predicate == classification_predicate:
        raise ValueError("expected distinct display predicates")

    provenance: list[KnowledgeProvenanceSnapshot] = []
    with _candidate_snapshot(
        _read_snapshot(database),
        request=request,
        authorize=authorize,
        domain_policy=domain_policy,
        source_projection=source_projection,
    ) as (conn, head, projection):
        claims = _admit_rows(
            conn,
            head,
            _current_assertions(conn, head.space_id),
            projection,
            domain_contract,
            semantic_profile,
            domain_policy,
            source_projection,
            capture_provenance=provenance.append,
        )
    (snapshot,) = provenance
    entities: set[str] = set()
    names: list[RecordDisplayText] = []
    classifications: list[RecordDisplayText] = []
    links: list[DirectedRecordLink] = []
    for claim in claims:
        subject = claim.subject_entity_id
        entities.add(subject)
        value = claim.value
        if isinstance(value, ParsedEntityRefValue):
            entities.add(value.entity_id)
            links.append(
                DirectedRecordLink(claim.assertion_id, subject, claim.predicate, value.entity_id)
            )
        elif (
            claim.predicate == name_predicate
            and isinstance(value, ParsedLiteralValue)
            and isinstance(value.value, str)
        ):
            names.append(RecordDisplayText(claim.assertion_id, subject, value.value))
        elif claim.predicate == classification_predicate and isinstance(value, ParsedTermRefValue):
            classifications.append(RecordDisplayText(claim.assertion_id, subject, value.term))
    return VisibleRecordDisplay(
        head,
        tuple(sorted(entities)),
        len(claims),
        tuple(names),
        tuple(classifications),
        tuple(links),
        RecordDisplayProvenance(
            snapshot.requested_artifact_ids,
            snapshot.requested_revision_ids,
            snapshot.fingerprint,
        ),
    )
