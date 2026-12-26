"""Check proposed names and selected endpoints without enumerating a World."""

from collections.abc import Callable
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.entity_reads import CompleteEntityLookupResult, EntityReadService
from dungeonmind.application.vnext.records import ParsedLiteralValue
from dungeonmind.contracts.vnext.projection import ProjectionRequestV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_assertion import RecordAssertionProjection, _retained_selection
from .record_entity import _context, _entity_facts
from .record_head import RecordHead, _registered_header
from .record_literal import _POLICY, _key, _literal_candidates
from .record_neighborhood import _read_snapshot
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView


def _owners(conn: Connection[Any], space: str, predicate: str, labels: set[str]) -> set[str]:
    if not labels:
        return set()
    candidates = {
        row["body"]["subject_entity_id"]
        for label in labels
        for row in _literal_candidates(conn, space, predicate, label)
    }
    # An admitted endpoint with no visible name displays its durable ID.
    spelling = "CASE WHEN kind='entities' THEN record_id ELSE body->>'alias_text' END"
    query = f"""SELECT body->>'entity_id' AS owner, {spelling} AS label
               FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind IN ('aliases','entities') AND end_at IS NULL"""
    params: tuple[Any, ...] = (space,)
    policy = conn.execute("SELECT dungeonmind.record_literal_policy() AS policy").fetchone()
    if policy["policy"] == _POLICY:
        query += f" AND dungeonmind.record_literal_key('identity',{spelling})=ANY(%s::bytea[])"
        params += ([_key("identity", label) for label in labels],)
    for row in conn.execute(query, params):
        if row["label"].strip().casefold() in labels:
            candidates.add(row["owner"])
    return candidates


def read_record_identities(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    name_predicate: str,
    entity_ids: frozenset[str],
    labels: frozenset[str],
    authorize: Callable[[Connection[Any], str, str, str, frozenset[str], frozenset[str]], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> tuple[CompleteEntityLookupResult, ...]:
    """Only explicit endpoints or an admitted name or alias can return an identity."""
    folded = {label.strip().casefold() for label in labels}
    if not name_predicate.strip() or "" in folded or not revision_id:
        raise ValueError("pinned identity selection required")
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, name_predicate, entity_ids, labels) is not True:
            raise PermissionError("identity selection denied")
        selection = _retained_selection(conn, space_id, revision_id, project, source_projection)
        if selection is None:
            raise PersistenceIntegrityError("identity selection requires record storage")
        _registered_header(conn, space_id, revision_id)
        _, event, pin, projection = selection
        view = _PostgresNativeTextSourceView(
            _ScopedReadTransactions(conn), space_id, pin.source_epoch, source_projection
        )
        reader = EntityReadService()
        results = []
        for key in sorted(entity_ids | _owners(conn, space_id, name_predicate, folded)):
            facts = _entity_facts(
                conn,
                pin,
                event,
                key,
                complete=True,
                audience=isinstance(projection.request, ProjectionRequestV2),
            )
            item = reader.get_complete_entity(_context(facts, projection, view), key)
            if item.completeness.status != "complete":
                raise PersistenceIntegrityError("incomplete identity selection")
            # Match list_entities: bare IDs and aliases do not admit a subject.
            if not item.found or not item.assertions:
                continue
            names = {
                a.value.value.strip().casefold()
                for a in item.assertions
                if a.subject_entity_id == key
                and a.predicate == name_predicate
                and isinstance(a.value, ParsedLiteralValue)
                and isinstance(a.value.value, str)
            }
            if not names:
                names.add(key.strip().casefold())
            names.update(a.alias_text.strip().casefold() for a in item.aliases)
            if key in entity_ids or not names.isdisjoint(folded):
                results.append(item)
        return tuple(results)
