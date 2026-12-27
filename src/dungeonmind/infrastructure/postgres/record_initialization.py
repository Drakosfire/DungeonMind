"""Create the canonical empty native revision in a new record-backed space."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from psycopg import Connection

from ...application.vnext.authority import commit_expected_parent
from ...application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from ...application.vnext.materialization import encode_native_graph_payload
from ...application.vnext.records import StoredKnowledgeRevision
from ...contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
from ...contracts.vnext.publication import KnowledgePublicationReceipt
from ...domain.canonical import canonical_sha256, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import jsonb
from .vnext_knowledge import (
    PostgresKnowledgeRevisionRepository,
    _advance_head,
    _insert_receipt,
    _lock_space,
    _read_head,
    _read_receipt,
    _read_revision,
)


@contextmanager
def _record_genesis_registration(conn: Connection[Any], space_id: str) -> Iterator[None]:
    key = "dungeonmind.record_genesis_key"
    previous = conn.execute("SELECT current_setting(%s, true) AS value", (key,)).fetchone()
    conn.execute("SELECT set_config(%s, %s, true)", (key, sha256_text(space_id)))
    # Failure exits the enclosing transaction, which restores the local setting.
    yield
    conn.execute("SELECT set_config(%s, %s, true)", (key, previous["value"] or ""))


def _require_record_storage(conn: Connection[Any], space_id: str) -> None:
    if not conn.execute(
        """SELECT 1 FROM dungeonmind.knowledge_graph_storage
           WHERE space_id=%s AND record_backed""",
        (space_id,),
    ).fetchone():
        raise PersistenceIntegrityError("record initialization requires new record storage")


def _register(conn: Connection[Any], command: PublishKnowledgeRevisionCommand) -> None:
    with _record_genesis_registration(conn, command.space_id):
        _lock_space(conn, command.space_id, created_at=command.created_at)
    _require_record_storage(conn, command.space_id)


def _insert_initial_header(conn: Connection[Any], stored: StoredKnowledgeRevision) -> None:
    revision = stored.revision
    envelope = revision.model_dump(mode="json")
    # A v1 identity and fingerprint preserve byte-exact export and receipt
    # compatibility. Graph contents are represented only by record intervals.
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_revisions
           (space_id,revision_id,parent_revision_id,created_at,graph_schema,
            graph_payload_sha256,schema_version,record_fingerprint,revision_payload,graph_payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL)""",
        (
            revision.space_id,
            revision.revision_id,
            revision.parent_revision_id,
            revision.created_at,
            revision.graph_schema,
            revision.graph_payload_sha256,
            revision.schema_version,
            canonical_sha256({"graph_payload": stored.graph_payload, "revision": envelope}),
            jsonb(envelope),
        ),
    )


class PostgresRecordGenesisRepository(PostgresKnowledgeRevisionRepository):
    """Initialize empty record storage by reservation or idempotent allocation."""

    def _validate_provisioning_replay(self, conn: Connection[Any], space_id: str) -> None:
        _require_record_storage(conn, space_id)

    def _insert_allocated_space(
        self, conn: Connection[Any], command: PublishKnowledgeRevisionCommand
    ) -> None:
        with _record_genesis_registration(conn, command.space_id):
            super()._insert_allocated_space(conn, command)
        _require_record_storage(conn, command.space_id)

    def _insert_provisioning_revision(
        self, conn: Connection[Any], stored: StoredKnowledgeRevision
    ) -> None:
        _insert_initial_header(conn, stored)

    def publish_publication(
        self, command: PublishKnowledgeRevisionCommand, publication_id: str
    ) -> KnowledgePublicationReceipt:
        if (
            command.expected_parent_revision_id is not None
            or command.parent_revision_id is not None
            or command.migration_origin_ref is not None
            or command.operation_ids != [publication_id]
            or command.graph_payload
            != encode_native_graph_payload(entities={}, assertions={}, aliases={}, evidence={})
        ):
            raise PersistenceIntegrityError("expected an empty initialization command")
        space = command.space_id
        digest = canonical_sha256(command.model_dump(mode="json"))
        with self._database.transaction() as conn:
            _register(conn, command)
            existing = _read_receipt(conn, space, publication_id)
            if existing is not None:
                if existing.command_sha256 != digest:
                    raise KnowledgePublicationIdempotencyConflictError(
                        space_id=space, publication_id=publication_id
                    )
                return existing
            stored = commit_expected_parent(
                command,
                read_head=lambda: _read_head(conn, space),
                read_revision=lambda rid: _read_revision(conn, space, rid),
                insert_revision=lambda value: _insert_initial_header(conn, value),
                advance_head=lambda head, event: _advance_head(conn, head, event),
            )
            receipt = KnowledgePublicationReceipt(
                space_id=space,
                publication_id=publication_id,
                command_sha256=digest,
                expected_parent_revision_id=None,
                published_revision_id=stored.revision.revision_id,
                graph_payload_sha256=stored.graph_payload_sha256,
            )
            _insert_receipt(conn, receipt)
            if self._after_receipt_insert is not None:
                self._after_receipt_insert()
            return receipt
