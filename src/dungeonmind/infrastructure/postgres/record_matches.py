"""Uncapped word matches and scoped direct facts at one authorized graph head."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.admission import DomainAdmissionPolicy
from dungeonmind.application.vnext.records import ParsedLiteralValue, ParsedTermRefValue
from dungeonmind.contracts.vnext.domain import DomainContractDescriptor, SemanticProfileDescriptorV2
from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_head import RecordHead
from .record_literal import _word_candidates
from .record_neighborhood import _admit_rows, _read_snapshot, _require_local_policy, _selection_head
from .vnext_sources import NativeSourceReadProjection

_Projection = ProjectionRequest | ProjectionRequestV2
_Values = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class RecordMatchQuery:
    message: str
    name_predicate: str
    term_predicate: str
    detail_predicate: str


@dataclass(frozen=True, slots=True)
class VisibleRecordMatches:
    """Pairs of subject ID and admitted value. No raw evidence or neighboring edges."""

    head: RecordHead
    names: _Values
    terms: _Values
    details: _Values


def _direct(
    conn: Connection[Any], space: str, ids: frozenset[str], predicate: str, kind: str
) -> list[dict[str, Any]]:
    if not ids:
        return []
    return conn.execute(
        """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
             AND (body->>'subject_entity_id') COLLATE "C" = ANY(%s::text[])
             AND (body->>'predicate') COLLATE "C" = %s
             AND body#>>'{value,kind}'=%s""",
        (space, sorted(ids), predicate, kind),
    ).fetchall()


def read_visible_record_matches(
    database: PostgresDatabase,
    *,
    query: RecordMatchQuery,
    request: _Projection,
    domain_contract: DomainContractDescriptor,
    semantic_profile: SemanticProfileDescriptorV2,
    domain_policy: DomainAdmissionPolicy,
    source_projection: NativeSourceReadProjection,
    authorize: Callable[[Connection[Any], RecordMatchQuery, _Projection], bool],
    detail_subjects: Callable[[_Values], frozenset[str]],
) -> VisibleRecordMatches:
    """The host selects which admitted matches need details without starting a new read."""
    projection = type(request).model_validate(request.model_dump(mode="json"))
    if (
        not projection.revision_id
        or not isinstance(query.message, str)
        or not all(
            isinstance(p, str) and p.strip()
            for p in (query.name_predicate, query.term_predicate, query.detail_predicate)
        )
    ):
        raise ValueError("pinned match query required")
    _require_local_policy(domain_policy, source_projection)
    with _read_snapshot(database) as conn:
        if authorize(conn, query, projection.model_copy(deep=True)) is not True:
            raise PermissionError("record match selection denied")
        space = projection.space_id
        head = _selection_head(conn, projection)

        def values(rows: list[dict[str, Any]], predicate: str, *, terms: bool = False) -> _Values:
            admitted = _admit_rows(
                conn,
                head,
                rows,
                projection,
                domain_contract,
                semantic_profile,
                domain_policy,
                source_projection,
            )
            pairs = []
            for claim in admitted:
                if claim.predicate != predicate:
                    raise PersistenceIntegrityError("record match predicate drift")
                value = claim.value
                if terms and isinstance(value, ParsedTermRefValue):
                    pairs.append((claim.subject_entity_id, value.term))
                elif not terms and isinstance(value, ParsedLiteralValue):
                    if isinstance(value.value, str):
                        pairs.append((claim.subject_entity_id, value.value))
                else:
                    raise PersistenceIntegrityError("record match value drift")
            return tuple(pairs)

        names = values(
            _word_candidates(conn, space, query.name_predicate, query.message), query.name_predicate
        )
        if not names:
            return VisibleRecordMatches(head, (), (), ())
        ids = frozenset(subject for subject, _ in names)
        selected = frozenset(detail_subjects(names))
        if not selected <= ids:
            raise PermissionError("details require an admitted match")
        terms = values(
            _direct(conn, space, ids, query.term_predicate, "term_ref"),
            query.term_predicate,
            terms=True,
        )
        details = (
            values(
                _direct(conn, space, selected, query.detail_predicate, "literal"),
                query.detail_predicate,
            )
            if selected
            else ()
        )
        return VisibleRecordMatches(head, names, terms, details)
