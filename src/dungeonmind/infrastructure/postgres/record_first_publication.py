"""Append the signed stages of one initial native publication to a record World."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.authority import commit_expected_parent
from ...application.vnext.records import StoredKnowledgeRevision
from ...contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
from ...contracts.vnext.prospective import KnowledgeProspectivePublicationResult
from ...contracts.vnext.publication import KnowledgePublicationReceipt
from ...domain.canonical import canonical_sha256, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase, jsonb
from .record_genesis import GenesisSelection, _verify_initialization
from .record_head import _registered_header
from .record_import import _read_imported_revision
from .record_initialization import PostgresRecordGenesisRepository, _insert_initial_header
from .record_neighborhood import _read_snapshot
from .record_result_proof import _legacy_proof
from .relational_history import _KEYS
from .vnext_knowledge import (
    _advance_head,
    _read_head,
    _read_parent_graph_schema,
    _read_revision,
)
from .vnext_sources import PostgresNativeSourceEvidenceRepository


@dataclass(frozen=True, slots=True)
class InitialPublication:
    space_id: str
    initialization_id: str
    admission: str
    extension: str | None = None
    profile: str | None = None
    objects: str | None = None


def _initial_history(conn: Connection[Any], space: str) -> bool:
    return (
        conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_revisions
           WHERE space_id=%s AND (schema_version<>'dm_knowledge_revision_v1'
               OR retired_payload_sha256 IS NOT NULL)
           UNION ALL SELECT 1 FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND (kind<>'evidence' OR end_at IS NOT NULL
               OR position_override IS NOT NULL) LIMIT 1""",
            (space, space),
        ).fetchone()
        is None
    )


class PostgresFirstPublicationRepository(PostgresNativeSourceEvidenceRepository):
    """For an authorized initial import only. Preserve the signed v1 stage commands.

    The caller verifies the signed plan and access before each write. The
    locked database checks the reservation and accepts only additions to a
    source-only history. Subsequent edits use ordinary record commands.
    """

    def __init__(self, database: PostgresDatabase, selection: InitialPublication) -> None:
        super().__init__(database)
        self._selection = selection

    def accepts_source(self, expected_parent_revision_id: str) -> bool:
        """Choose a writer before admission. The commit repeats the check under lock."""
        with _read_snapshot(self._database) as conn:
            space = self._selection.space_id
            _registered_header(conn, space, expected_parent_revision_id)
            return _initial_history(conn, space)

    def publish_publication(
        self, command: PublishKnowledgeRevisionCommand, publication_id: str
    ) -> KnowledgePublicationReceipt:
        if command.parent_revision_id is None:
            pin = self._selection
            if command.space_id != pin.space_id or publication_id != pin.initialization_id:
                raise PersistenceIntegrityError("wrong initial World")
            return PostgresRecordGenesisRepository(self._database).publish_publication(
                command, publication_id
            )
        return super().publish_publication(command, publication_id)

    def _stage_parent(
        self, conn: Connection[Any], space: str, revision: str
    ) -> StoredKnowledgeRevision | None:
        # The caller holds the same space lock as conversion and publication.
        if space != self._selection.space_id:
            raise PersistenceIntegrityError("wrong initial World")
        if conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind<>'evidence' LIMIT 1""",
            (space,),
        ).fetchone():
            raise PersistenceIntegrityError("initial publication requires source-only history")
        value = _read_imported_revision(conn, space, revision)
        return value[0] if value else None

    def _commit_stage(
        self,
        conn: Connection[Any],
        command: PublishKnowledgeRevisionCommand,
        insert: Callable[[StoredKnowledgeRevision], None],
        *,
        stage: str,
        publication_id: str,
    ) -> StoredKnowledgeRevision:
        pin = self._selection
        space = command.space_id
        if (
            space != pin.space_id
            or stage not in {"admission", "extension", "profile", "objects"}
            or publication_id != getattr(pin, stage)
            or command.operation_ids != [publication_id]
            or command.parent_revision_id is None
            or command.migration_origin_ref is not None
        ):
            raise PersistenceIntegrityError("unexpected initial publication stage")
        parent, _ = _registered_header(conn, space, command.parent_revision_id)
        _verify_initialization(
            conn, GenesisSelection(space, pin.initialization_id, command.parent_revision_id)
        )
        if (
            command.graph_schema != parent.graph_schema
            or command.domain_contract_ref != parent.domain_contract_ref
            or (stage != "profile" and command.semantic_profile_ref != parent.semantic_profile_ref)
            or not _initial_history(conn, space)
        ):
            raise PersistenceIntegrityError("initial publication requires source-only history")
        additions = _additions(conn, command, stage)
        stored = commit_expected_parent(
            command,
            read_head=lambda: _read_head(conn, space),
            read_parent_schema=lambda rid: _read_parent_graph_schema(conn, space, rid),
            read_revision=lambda rid: _read_revision(conn, space, rid),
            insert_revision=lambda value: _insert_initial_header(conn, value),
            advance_head=lambda head, event: _advance_head(conn, head, event),
        )
        step = conn.execute(
            """SELECT event_id FROM dungeonmind.knowledge_head_events
               WHERE space_id=%s AND target_revision_id=%s""",
            (space, stored.revision.revision_id),
        ).fetchone()["event_id"]
        if additions:
            with conn.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO dungeonmind.knowledge_record_versions
                       (space_id,space_key,kind,record_id,start_at,body)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    [
                        (space, sha256_text(space), kind, key, step, jsonb(body))
                        for kind, key, body in additions
                    ],
                )
        return stored

    def _store_result(
        self,
        conn: Connection[Any],
        stored: StoredKnowledgeRevision,
        result: KnowledgeProspectivePublicationResult,
    ) -> None:
        payload = result.model_dump(mode="json")
        graph = stored.graph_payload
        bodies = {
            (kind, item[kind + "_id"]): item
            for kind in ("entity", "assertion")
            for item in graph["entities" if kind == "entity" else "assertions"]
        }
        proof = _legacy_proof(conn, stored.revision, result, bodies)
        conn.execute(
            """INSERT INTO dungeonmind.knowledge_prospective_publication_results
               (schema_version,space_id,publication_id,prospective_request_sha256,
                published_revision_id,result_bindings,status,record_fingerprint,conversion_sha256)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                result.schema_version,
                result.space_id,
                result.publication_id,
                result.prospective_request_sha256,
                result.published_revision_id,
                jsonb(payload["results"]),
                result.status,
                canonical_sha256(payload),
                proof,
            ),
        )


def _additions(
    conn: Connection[Any], command: PublishKnowledgeRevisionCommand, stage: str
) -> list[tuple[str, str, dict[str, Any]]]:
    """Check canonical order and immutable evidence. Only insert new records."""
    graph = command.graph_payload
    if graph.keys() != _KEYS.keys() or any(not isinstance(rows, list) for rows in graph.values()):
        raise PersistenceIntegrityError("invalid initial graph")
    existing = {
        row["record_id"]: row["body"]
        for row in conn.execute(
            """SELECT record_id,body FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind='evidence' AND end_at IS NULL""",
            (command.space_id,),
        )
    }
    additions = []
    for kind, field in _KEYS.items():
        previous = ""
        for item in graph[kind]:
            key = item[field]
            if not key or key <= previous:
                raise PersistenceIntegrityError("noncanonical initial record order")
            previous = key
            if kind == "evidence" and key in existing:
                if canonical_sha256(item) != canonical_sha256(existing.pop(key)):
                    raise PersistenceIntegrityError("initial evidence changed")
                continue
            if (kind == "evidence" and stage not in {"admission", "extension"}) or (
                kind != "evidence" and stage != "objects"
            ):
                raise PersistenceIntegrityError("wrong record kind for initial stage")
            additions.append((kind, key, item))
    if existing:
        raise PersistenceIntegrityError("initial evidence missing")
    return additions
