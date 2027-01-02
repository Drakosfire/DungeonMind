"""Authorized display facts from versioned records at the current head."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from json import loads
from typing import Any

from psycopg import Connection
from pydantic import TypeAdapter, ValidationError

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, DomainAdmissionPolicy
from dungeonmind.application.vnext.builder import _parse_assertion_metadata
from dungeonmind.application.vnext.frozen_json import canonical_json_text
from dungeonmind.application.vnext.provenance import KnowledgeProvenanceSnapshot
from dungeonmind.application.vnext.records import (
    ParsedAssertion,
    ParsedAssertionMetadata,
    ParsedAssertionValue,
    ParsedEntityRefValue,
    ParsedLiteralValue,
    ParsedTermRefValue,
)
from dungeonmind.contracts.vnext.common import NonBlankId, QualifiedTerm
from dungeonmind.contracts.vnext.domain import (
    AssertionMetadata,
    AssertionMetadataV2,
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
)
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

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
_ID: TypeAdapter[str] = TypeAdapter(NonBlankId)
_TERM: TypeAdapter[str] = TypeAdapter(QualifiedTerm)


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


def _display_projection_readable(conn: Connection[Any]) -> bool:
    available = conn.execute(
        """SELECT has_table_privilege(
               to_regclass('dungeonmind.knowledge_assertion_display_versions'), 'SELECT'
           ) AS readable"""
    ).fetchone()
    return bool(available and available["readable"])


def _display_assertions(
    conn: Connection[Any],
    space: str,
    name_predicate: str,
    policy: DomainAdmissionPolicy,
    *,
    audience: bool,
) -> list[dict[str, Any]]:
    # The compact facts omit arbitrary payloads. Only the exact default policy
    # is known not to inspect them. Other policies keep the full record path.
    if type(policy) is not AlwaysAdmitPolicy:
        return _current_assertions(conn, space)
    if not _display_projection_readable(conn):
        return _current_assertions(conn, space)

    rows = conn.execute(
        """
        SELECT record.record_id,
               CASE WHEN display.record_id IS NULL THEN record.body END AS body,
               display.projection - 'metadata' AS projection,
               display.projection->>'metadata' AS metadata_text,
               CASE WHEN display.projection->>'predicate'=%s THEN display.literal_text END AS label
          FROM dungeonmind.knowledge_record_versions AS record
          LEFT JOIN dungeonmind.knowledge_assertion_display_versions AS display
            ON display.space_id=record.space_id AND display.kind=record.kind
           AND display.record_id=record.record_id AND display.start_at=record.start_at
           AND display.projection_version=1
         WHERE record.space_id=%s AND record.kind='assertions' AND record.end_at IS NULL
         ORDER BY record.record_id
        """,
        (name_predicate, space),
    ).fetchall()
    _parse_display_rows(rows, audience=audience)
    return rows


def _validate_display_metadata(
    metadata_text: str,
    metadata_model: type[AssertionMetadata] | type[AssertionMetadataV2],
    *,
    prefer_json: bool,
) -> AssertionMetadata | AssertionMetadataV2:
    if prefer_json:
        try:
            metadata = metadata_model.model_validate_json(metadata_text)
        except ValidationError:
            # Older rows can omit null extension payloads. Apply the same
            # normalization as the ordinary display reader.
            pass
        else:
            if "domain_metadata" not in metadata.model_fields_set:
                raise ValueError("missing display domain metadata")
            return metadata

    body = loads(metadata_text)
    for entry in body["domain_metadata"]:
        entry.setdefault("payload", None)
    temporal = body["temporal_scope"]
    if temporal["kind"] == "domain_ref":
        temporal.setdefault("payload", None)
    return metadata_model.model_validate(body)


def _parse_display_rows(
    rows: list[dict[str, Any]],
    *,
    audience: bool,
    defer_payload_hash: bool = False,
) -> None:
    metadata_model = AssertionMetadataV2 if audience else AssertionMetadata
    schema_version = "dm_assertion_v2" if audience else "dm_assertion_v1"
    metadata_by_text: dict[str, ParsedAssertionMetadata] = {}

    @cache
    def entity(value: str) -> ParsedEntityRefValue:
        return ParsedEntityRefValue(entity_id=_ID.validate_python(value))

    @cache
    def term(value: str) -> ParsedTermRefValue:
        return ParsedTermRefValue(term=_TERM.validate_python(value))

    @cache
    def literal(label: str | None) -> ParsedLiteralValue:
        if label is not None and type(label) is not str:
            raise ValueError("expected a text display label")
        return ParsedLiteralValue(value=label, canonical_json_text=canonical_json_text(label))

    for row in rows:
        fact = row.pop("projection")
        label = row.pop("label")
        metadata_text = row.pop("metadata_text")
        if fact is None:
            continue
        try:
            if (
                fact.keys() != {"schema_version", "subject_entity_id", "predicate", "value"}
                or fact["schema_version"] != schema_version
            ):
                raise ValueError("unexpected display assertion schema")
            assertion_id = _ID.validate_python(row["record_id"])
            subject = entity(fact["subject_entity_id"]).entity_id
            predicate = term(fact["predicate"]).term
            value = fact["value"]
            kind = value["kind"]
            parsed_value: ParsedAssertionValue
            if kind == "entity_ref" and value.keys() == {"kind", "entity_id"}:
                parsed_value = entity(value["entity_id"])
            elif kind == "term_ref" and value.keys() == {"kind", "term"}:
                parsed_value = term(value["term"])
            elif kind == "literal" and value.keys() == {"kind"}:
                parsed_value = literal(label)
            else:
                raise ValueError("unexpected display assertion value")

            metadata = metadata_by_text.get(metadata_text)
            if metadata is None:
                metadata = _parse_assertion_metadata(
                    _validate_display_metadata(
                        metadata_text, metadata_model, prefer_json=defer_payload_hash,
                    ),
                    assertion_id=assertion_id,
                    defer_payload_hash=defer_payload_hash,
                )
                metadata_by_text[metadata_text] = metadata
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise PersistenceIntegrityError("malformed assertion display projection") from exc
        # Candidate admission still checks current entity, evidence, and source records.
        row["body"] = ParsedAssertion(assertion_id, subject, predicate, parsed_value, metadata)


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
            _display_assertions(
                conn,
                head.space_id,
                name_predicate,
                domain_policy,
                audience=isinstance(projection, ProjectionRequestV2),
            ),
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
