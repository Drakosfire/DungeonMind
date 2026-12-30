"""PostgreSQL native vNext revision and head authority."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from threading import Lock
from typing import Any, Literal

from psycopg import Connection, sql

from ...application.vnext.authority import (
    commit_expected_parent,
    revision_from_command,
)
from ...application.vnext.builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from ...application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from ...application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from ...application.vnext.model import ParsedKnowledgeRevision
from ...application.vnext.prospective import (
    validate_prospective_result_absent_from_parent,
    validate_prospective_result_bindings,
)
from ...application.vnext.record_revision import RecordGraphRead, RecordGraphRequired
from ...application.vnext.records import KnowledgeHeadEvent, StoredKnowledgeRevision
from ...application.vnext.revision_ids import compute_knowledge_revision_id
from ...application.vnext.space_provisioning import (
    KnowledgeSpaceProvisioningConflictError,
    _KnowledgeSpaceIdCollisionError,
    _provisioning_request_sha256,
)
from ...contracts.vnext.knowledge import (
    KnowledgeHead,
    KnowledgeRevision,
    PublishKnowledgeRevisionCommand,
)
from ...contracts.vnext.prospective import (
    KnowledgeProspectivePublication,
    KnowledgeProspectivePublicationResult,
    ProspectiveResultBinding,
)
from ...contracts.vnext.publication import KnowledgePublicationReceipt
from ...contracts.vnext.space_provisioning import KnowledgeSpaceProvisioningReceipt
from ...domain.canonical import canonical_json, canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from ._revision_verification_cache import VerifiedKnowledgeRevisionCache, _SourceKey
from .database import SCHEMA, PostgresDatabase, authority_read_transaction, jsonb
from .serialization import _normalize
from .vnext_read_artifacts import _insert_artifact, _read_artifact

_PUBLISHED_PARSE_MAX_PAYLOAD_BYTES = 8_000_000

_REVISION_SELECT = """
    space_id,
    revision_id,
    parent_revision_id,
    created_at,
    graph_schema,
    graph_payload_sha256,
    schema_version,
    record_fingerprint,
    revision_payload,
    graph_payload
"""


class PostgresKnowledgeRevisionRepository:
    """Durable expected-parent CAS. One transaction owns revision, head, and event."""

    def __init__(
        self,
        database: PostgresDatabase,
        *,
        verification_cache: VerifiedKnowledgeRevisionCache | None = None,
        after_revision_insert: Callable[[], None] | None = None,
        after_receipt_insert: Callable[[], None] | None = None,
        after_prospective_result_insert: Callable[[], None] | None = None,
        after_space_provisioning_commit: Callable[[], None] | None = None,
    ) -> None:
        self._database = database
        self._verification_cache = verification_cache
        self._published_parse_lock = Lock()
        self._published_parse: tuple[str, str, ParsedKnowledgeRevision] | None = None
        self._after_revision_insert = after_revision_insert
        self._after_receipt_insert = after_receipt_insert
        self._after_prospective_result_insert = after_prospective_result_insert
        self._after_space_provisioning_commit = after_space_provisioning_commit

    def get_head(self, space_id: str) -> KnowledgeHead | None:
        with authority_read_transaction(self._database) as conn:
            return _read_head(conn, space_id)

    def _revision_read(self) -> AbstractContextManager[Connection[Any]]:
        # Borrowed transaction providers retain their own isolation and role.
        # Multi-statement record reads separately require a stable snapshot.
        snapshot = getattr(self._database, "_revision_snapshot", self._database.transaction)
        return snapshot()

    def get_revision(self, space_id: str, revision_id: str) -> StoredKnowledgeRevision | None:
        with self._revision_read() as conn:
            if self._verification_cache is not None:
                result = _read_verified_revision(
                    conn, space_id, revision_id, self._verification_cache
                )
                if result is not False:
                    return result
            return _read_revision(conn, space_id, revision_id, materialize_import=True)

    def get_retired_ancestor_header(
        self, space_id: str, revision_id: str,
    ) -> KnowledgeRevision | None:
        """Follow only a verified ancestry link across a permanently retired snapshot."""
        with self._database.transaction() as conn:
            return _read_revision_header(conn, space_id, revision_id, retired_only=True)

    def get_revision_for_native_read(
        self, space_id: str, revision_id: str,
    ) -> tuple[StoredKnowledgeRevision | None, Callable[[], dict[str, Any]] | None]:
        """Expose verified decoded rows to one read without adding them to the proof cache."""
        with self._revision_read() as conn:
            return self._read_revision_for_native_read(conn, space_id, revision_id)

    def get_head_revision_for_native_read(
        self, space_id: str,
    ) -> tuple[StoredKnowledgeRevision | None, Callable[[], dict[str, Any]] | None]:
        """Pin the head and verify its exact revision on one owned connection."""
        with self._revision_read() as conn:
            head = _read_head(conn, space_id)
            if head is None:
                return None, None
            return self._read_revision_for_native_read(conn, space_id, head.head_revision_id)

    def _read_revision_for_native_read(
        self, conn: Connection[Any], space_id: str, revision_id: str,
    ) -> tuple[StoredKnowledgeRevision | None, Callable[[], dict[str, Any]] | None]:
        payload: dict[str, Any] | None = None

        def keep_rows(rows: dict[str, Any]) -> None:
            nonlocal payload
            payload = rows

        if self._verification_cache is not None:
            result = _read_verified_revision(
                conn, space_id, revision_id, self._verification_cache,
                keep_rows=keep_rows,
            )
            if result is None:
                return None, None
            if result is not False:
                if payload is None:
                    # A proof hit matched the complete current primary row.
                    # Decode its sealed bytes only when the parsed cache misses.
                    verified_json = result._payload_json
                    return result, lambda: json.loads(verified_json)
                verified_rows = payload
                return result, lambda: verified_rows
        stored = _read_revision(
            conn, space_id, revision_id, materialize_import=True, keep_imported_rows=keep_rows,
        )
        verified_rows = payload
        return stored, None if verified_rows is None else lambda: verified_rows

    def _read_record_graph(self, space_id: str, revision_id: str) -> RecordGraphRead:
        from .record_export import _full_record_read

        with self._revision_read() as conn:
            return _full_record_read(conn, space_id, revision_id)

    def get_native_read_artifact(self, stored: StoredKnowledgeRevision) -> bytes | None:
        """Return only current-version bound rows after full source verification.

        Absent/unsupported stored versions return None. A returned body must
        decode as the current format; the consumer rejects manifest mismatch.
        """
        with self._database.transaction() as conn:
            return _read_artifact(conn, stored)

    def backfill_native_read_artifact(self, space_id: str, revision_id: str) -> bool:
        """Explicitly regenerate derived data from the exact locked verified source."""
        with self._database.transaction() as conn:
            stored = _read_revision(conn, space_id, revision_id, lock=True)
            if stored is None:
                raise PersistenceIntegrityError("artifact backfill source revision missing")
            return _insert_artifact(conn, stored, replace=True)

    def head_events(self, space_id: str) -> tuple[KnowledgeHeadEvent, ...]:
        with self._database.transaction() as conn:
            rows = conn.execute(
                sql.SQL(
                    """
                    SELECT event_kind, previous_revision_id, target_revision_id, occurred_at
                    FROM {}.knowledge_head_events
                    WHERE space_id = %s
                    ORDER BY event_id
                    """
                ).format(sql.Identifier(SCHEMA)),
                (space_id,),
            ).fetchall()
        return tuple(
            KnowledgeHeadEvent(
                space_id=space_id,
                event_kind=row["event_kind"],
                previous_revision_id=row["previous_revision_id"],
                target_revision_id=row["target_revision_id"],
                occurred_at=row["occurred_at"],
            )
            for row in rows
        )

    def publish_revision(self, command: PublishKnowledgeRevisionCommand) -> StoredKnowledgeRevision:
        with self._database.transaction() as conn:
            _lock_space(conn, command.space_id, created_at=command.created_at)

            def insert_revision(stored: StoredKnowledgeRevision) -> None:
                _insert_revision(conn, stored)
                if self._after_revision_insert is not None:
                    self._after_revision_insert()

            def advance_head(head: KnowledgeHead, event: KnowledgeHeadEvent) -> None:
                _advance_head(conn, head, event)

            return commit_expected_parent(
                command,
                read_head=lambda: _read_head(conn, command.space_id),
                read_parent_schema=lambda revision_id: _read_parent_graph_schema(
                    conn, command.space_id, revision_id,
                ),
                read_revision=lambda revision_id: _read_revision(
                    conn, command.space_id, revision_id
                ),
                insert_revision=insert_revision,
                advance_head=advance_head,
            )

    def get_publication_receipt(
        self, space_id: str, publication_id: str
    ) -> KnowledgePublicationReceipt | None:
        with self._database.transaction() as conn:
            return _read_receipt(conn, space_id, publication_id)

    def _stage_parent(
        self, conn: Connection[Any], space: str, revision: str
    ) -> StoredKnowledgeRevision | None:
        return _read_revision(conn, space, revision)

    def _commit_stage(
        self,
        conn: Connection[Any],
        command: PublishKnowledgeRevisionCommand,
        insert: Callable[[StoredKnowledgeRevision], None],
        *,
        stage: str,
        publication_id: str,
    ) -> StoredKnowledgeRevision:
        return commit_expected_parent(
            command,
            read_head=lambda: _read_head(conn, command.space_id),
            read_parent_schema=lambda rid: _read_parent_graph_schema(conn, command.space_id, rid),
            read_revision=lambda rid: _read_revision(conn, command.space_id, rid),
            insert_revision=insert,
            advance_head=lambda head, event: _advance_head(conn, head, event),
        )

    def _store_result(
        self, conn: Connection[Any], stored: StoredKnowledgeRevision,
        result: KnowledgeProspectivePublicationResult,
    ) -> None:
        _insert_prospective_result(conn, result)

    def publish_publication(
        self, command: PublishKnowledgeRevisionCommand, publication_id: str
    ) -> KnowledgePublicationReceipt:
        with self._database.transaction() as conn:
            _lock_space(conn, command.space_id, created_at=command.created_at)
            existing = _read_receipt(conn, command.space_id, publication_id)
            command_sha = canonical_sha256(command.model_dump(mode="json"))
            if existing is not None:
                if existing.command_sha256 != command_sha:
                    raise KnowledgePublicationIdempotencyConflictError(
                        space_id=command.space_id, publication_id=publication_id
                    )
                return existing
            stored = self._commit_stage(
                conn, command, lambda value: _insert_revision(conn, value),
                stage="profile", publication_id=publication_id,
            )
            receipt = KnowledgePublicationReceipt(
                space_id=command.space_id,
                publication_id=publication_id,
                command_sha256=command_sha,
                expected_parent_revision_id=command.expected_parent_revision_id,
                published_revision_id=stored.revision.revision_id,
                graph_payload_sha256=stored.graph_payload_sha256,
            )
            _insert_receipt(conn, receipt)
            if self._after_receipt_insert is not None:
                self._after_receipt_insert()
            return receipt

    def provision_empty_space(
        self,
        command: PublishKnowledgeRevisionCommand,
        *,
        allocation_id: str,
        request_sha256: str,
        publication_id: str,
    ) -> KnowledgeSpaceProvisioningReceipt:
        """Atomically persist the idempotency mapping and empty genesis."""
        space_id = command.space_id
        if (
            command.parent_revision_id is not None
            or command.expected_parent_revision_id is not None
            or command.graph_schema not in (NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA)
            or command.graph_payload
            != {"entities": [], "assertions": [], "aliases": [], "evidence": []}
        ):
            raise PersistenceIntegrityError(
                "space provisioning command is not empty genesis"
            )
        if _provisioning_request_sha256(command) != request_sha256:
            raise PersistenceIntegrityError("space provisioning request digest mismatch")
        with self._database.transaction() as conn:
            # A transaction-scoped key lock serializes retries; hash collisions
            # only add harmless serialization because the table key is authoritative.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))", (allocation_id,)
            )
            existing = _read_space_provisioning_receipt(conn, allocation_id)
            if existing is not None:
                if existing.request_sha256 != request_sha256:
                    raise KnowledgeSpaceProvisioningConflictError(
                        allocation_id=allocation_id
                    )
                self._validate_provisioning_replay(conn, existing.space_id)
                return existing

            self._insert_allocated_space(conn, command)

            def insert_revision(value: StoredKnowledgeRevision) -> None:
                self._insert_provisioning_revision(conn, value)
                if self._after_revision_insert is not None:
                    self._after_revision_insert()

            stored = commit_expected_parent(
                command,
                read_head=lambda: _read_head(conn, space_id),
                read_parent_schema=lambda revision_id: _read_parent_graph_schema(
                    conn, space_id, revision_id,
                ),
                read_revision=lambda revision_id: _read_revision(
                    conn, space_id, revision_id
                ),
                insert_revision=insert_revision,
                advance_head=lambda head, event: _advance_head(conn, head, event),
            )
            publication = KnowledgePublicationReceipt(
                space_id=space_id,
                publication_id=publication_id,
                command_sha256=canonical_sha256(command.model_dump(mode="json")),
                expected_parent_revision_id=None,
                published_revision_id=stored.revision.revision_id,
                graph_payload_sha256=stored.graph_payload_sha256,
            )
            provisioning = KnowledgeSpaceProvisioningReceipt(
                allocation_id=allocation_id,
                request_sha256=request_sha256,
                space_id=space_id,
                publication_receipt=publication,
            )
            _insert_receipt(conn, publication)
            if self._after_receipt_insert is not None:
                self._after_receipt_insert()
            _insert_space_provisioning_receipt(conn, provisioning)

        if self._after_space_provisioning_commit is not None:
            self._after_space_provisioning_commit()
        return provisioning

    def _validate_provisioning_replay(self, conn: Connection[Any], space_id: str) -> None:
        """Allow replay of any stored allocation receipt by default."""

    def _insert_allocated_space(
        self, conn: Connection[Any], command: PublishKnowledgeRevisionCommand
    ) -> None:
        inserted_space = conn.execute(
            sql.SQL(
                """
                INSERT INTO {}.knowledge_spaces (space_id, created_at)
                VALUES (%s, %s)
                ON CONFLICT (space_id) DO NOTHING
                RETURNING space_id
                """
            ).format(sql.Identifier(SCHEMA)),
            (command.space_id, command.created_at),
        ).fetchone()
        if inserted_space is None:
            raise _KnowledgeSpaceIdCollisionError

    def _insert_provisioning_revision(
        self, conn: Connection[Any], stored: StoredKnowledgeRevision
    ) -> None:
        _insert_revision(conn, stored)

    def get_space_provisioning_receipt(
        self, allocation_id: str
    ) -> KnowledgeSpaceProvisioningReceipt | None:
        with self._database.transaction() as conn:
            return _read_space_provisioning_receipt(conn, allocation_id)

    def get_prospective_publication(
        self, space_id: str, publication_id: str
    ) -> KnowledgeProspectivePublication | None:
        with self._revision_read() as conn:
            receipt = _read_receipt(conn, space_id, publication_id)
            result = _converted_result(conn, receipt)
            if result is None:
                result = _read_prospective_result(conn, space_id, publication_id)
            if result is not None and receipt is None:
                raise PersistenceIntegrityError("prospective result exists without receipt")
            if receipt is not None and result is None:
                raise KnowledgePublicationIdempotencyConflictError(
                    space_id=space_id, publication_id=publication_id
                )
            if result is None:
                return None
            return KnowledgeProspectivePublication(
                publication_receipt=receipt,
                prospective_result=result,
            )

    def publish_prospective_publication(
        self,
        command: PublishKnowledgeRevisionCommand,
        publication_id: str,
        prospective_request_sha256: str,
        result_bindings: Sequence[ProspectiveResultBinding],
    ) -> KnowledgeProspectivePublication:
        validate_prospective_result_bindings(
            command_graph_payload=command.graph_payload,
            space_id=command.space_id,
            publication_id=publication_id,
            result_bindings=result_bindings,
        )
        candidate_result = KnowledgeProspectivePublicationResult(
            space_id=command.space_id,
            publication_id=publication_id,
            prospective_request_sha256=prospective_request_sha256,
            published_revision_id=revision_from_command(command).revision_id,
            results=list(result_bindings),
        )
        captured: tuple[str, str, ParsedKnowledgeRevision] | None = None

        def insert(value: StoredKnowledgeRevision) -> None:
            def capture(parsed: ParsedKnowledgeRevision) -> None:
                nonlocal captured
                captured = (
                    canonical_json(value.revision.model_dump(mode="json")),
                    value._payload_json,
                    parsed,
                )

            capture_parsed = (
                capture
                if self._verification_cache is not None
                and len(value._payload_json.encode("utf-8")) <= _PUBLISHED_PARSE_MAX_PAYLOAD_BYTES
                else None
            )
            _insert_revision(conn, value, capture_parsed=capture_parsed)

        with self._database.transaction() as conn:
            _lock_space(conn, command.space_id, created_at=command.created_at)
            # Conversion and record appends take this same space lock. A saved
            # v1 command may replay, but must never synthesize a writable parent.
            receipt = _read_receipt(conn, command.space_id, publication_id)
            command_sha = canonical_sha256(command.model_dump(mode="json"))
            result = _converted_result(conn, receipt)
            if result is None:
                parent_id = command.expected_parent_revision_id
                parent = None
                if parent_id is not None:
                    verified = (
                        _read_verified_revision(
                            conn, command.space_id, parent_id, self._verification_cache
                        )
                        if self._verification_cache is not None
                        else False
                    )
                    parent = (
                        self._stage_parent(conn, command.space_id, parent_id)
                        if verified is False
                        else verified
                    )
                if parent is not None:
                    validate_prospective_result_absent_from_parent(
                        parent_graph_payload=parent.graph_payload,
                        result_bindings=result_bindings,
                    )
                result = _read_prospective_result(conn, command.space_id, publication_id)
            if result is not None and receipt is None:
                raise PersistenceIntegrityError("prospective result exists without receipt")
            if receipt is not None:
                if (
                    result is None
                    or receipt.command_sha256 != command_sha
                    or result.prospective_request_sha256 != prospective_request_sha256
                    or result != candidate_result
                ):
                    raise KnowledgePublicationIdempotencyConflictError(
                        space_id=command.space_id, publication_id=publication_id
                    )
                return KnowledgeProspectivePublication(
                    publication_receipt=receipt,
                    prospective_result=result,
                )
            stored = self._commit_stage(
                conn, command, insert,
                stage="objects", publication_id=publication_id,
            )
            receipt = KnowledgePublicationReceipt(
                space_id=command.space_id,
                publication_id=publication_id,
                command_sha256=command_sha,
                expected_parent_revision_id=command.expected_parent_revision_id,
                published_revision_id=stored.revision.revision_id,
                graph_payload_sha256=stored.graph_payload_sha256,
            )
            result = candidate_result
            _insert_receipt(conn, receipt)
            self._store_result(conn, stored, result)
            if self._after_prospective_result_insert is not None:
                self._after_prospective_result_insert()
        with self._published_parse_lock:
            self._published_parse = captured
        return KnowledgeProspectivePublication(
            publication_receipt=receipt,
            prospective_result=result,
        )

    def _take_published_parse(
        self, verified: StoredKnowledgeRevision,
    ) -> ParsedKnowledgeRevision | None:
        with self._published_parse_lock:
            candidate = self._published_parse
            if candidate is None:
                return None
            envelope, payload, parsed = candidate
            if parsed.revision_id != verified.revision.revision_id:
                return None
            self._published_parse = None
            if payload != verified._payload_json or envelope != canonical_json(
                verified.revision.model_dump(mode="json")
            ):
                return None
            return parsed


def _lock_space(conn: Connection[Any], space_id: str, *, created_at: Any) -> None:
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.knowledge_spaces (space_id, created_at)
            VALUES (%s, %s)
            ON CONFLICT (space_id) DO NOTHING
            """
        ).format(sql.Identifier(SCHEMA)),
        (space_id, created_at),
    )
    row = conn.execute(
        sql.SQL(
            """
            SELECT space_id
            FROM {}.knowledge_spaces
            WHERE space_id = %s
            FOR UPDATE
            """
        ).format(sql.Identifier(SCHEMA)),
        (space_id,),
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError(f"knowledge space {space_id!r} missing after lock")


def _read_head(conn: Connection[Any], space_id: str) -> KnowledgeHead | None:
    row = conn.execute(
        sql.SQL(
            """
            SELECT space_id, head_revision_id, updated_at, schema_version
            FROM {}.knowledge_heads
            WHERE space_id = %s
            """
        ).format(sql.Identifier(SCHEMA)),
        (space_id,),
    ).fetchone()
    if row is None:
        return None
    head = KnowledgeHead(
        space_id=row["space_id"],
        head_revision_id=row["head_revision_id"],
        updated_at=row["updated_at"],
    )
    if row["schema_version"] != head.schema_version:
        raise PersistenceIntegrityError("knowledge head schema_version drift")
    return head


def _read_revision(
    conn: Connection[Any],
    space_id: str,
    revision_id: str,
    *,
    lock: bool = False,
    materialize_import: bool = False,
    keep_imported_rows: Callable[[dict[str, Any]], None] | None = None,
) -> StoredKnowledgeRevision | None:
    row = conn.execute(
        sql.SQL(
            f"""
            SELECT {_REVISION_SELECT}
            FROM {{}}.knowledge_revisions
            WHERE space_id = %s AND revision_id = %s AND retired_payload_sha256 IS NULL
            """
            + (" FOR SHARE" if lock else "")
        ).format(sql.Identifier(SCHEMA)),
        (space_id, revision_id),
    ).fetchone()
    if row is None:
        return None
    if materialize_import and row["graph_payload"] is None:
        # Only explicit full reads may reconstruct a converted v1 pin. Never
        # grant snapshot writers a synthesized parent or trust a pre-conversion
        # cache entry in place of the current historical intervals.
        from .record_import import _read_imported_revision

        if row["schema_version"] == "dm_knowledge_revision_v2":
            raise RecordGraphRequired(space_id, revision_id)
        if not conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_graph_storage g
               JOIN dungeonmind.knowledge_revisions r USING (space_id,record_backed)
               WHERE g.space_id=%s AND g.record_backed AND r.revision_id=%s
                 AND current_setting('transaction_isolation') IN ('repeatable read','serializable')
            """,
            (space_id, revision_id),
        ).fetchone():
            raise PersistenceIntegrityError("record storage and stable snapshot required")
        imported = _read_imported_revision(
            conn, space_id, revision_id, keep_rows=keep_imported_rows,
        )
        if imported is None:
            raise PersistenceIntegrityError("missing imported revision")
        return imported[0]
    return _reconstruct(row)



_VERIFIER_VERSION = "knowledge-revision/python-canonical/1"
_RAW_REVISION_SELECT = _REVISION_SELECT.replace(
    "revision_payload,", "revision_payload::text AS revision_payload,"
).replace("    graph_payload\n", "    graph_payload::text AS graph_payload\n")
_KEY_FIELDS = (
    "space_id", "revision_id", "parent_revision_id", "created_at", "graph_schema",
    "graph_payload_sha256", "schema_version", "record_fingerprint",
    "revision_payload", "graph_payload",
)


def _source_key(row: dict[str, Any], space_id: str, revision_id: str) -> _SourceKey | None:
    if any(type(value) is not str for value in (_VERIFIER_VERSION, space_id, revision_id)):
        return None
    values: list[str | None] = [_VERIFIER_VERSION, space_id, revision_id]
    for name in _KEY_FIELDS:
        value = row[name]
        if name == "created_at" and type(value) is datetime:
            value = value.isoformat()
        if type(value) is not str and not (name == "parent_revision_id" and value is None):
            return None
        values.append(value)
    return tuple(values)


def _bounded_depth(value: Any) -> bool:
    kind = type(value)
    if kind is not dict and kind is not list:
        return True

    # Keep one iterator per ancestor so wide payloads do not grow the stack.
    ancestors = [iter(value.values() if kind is dict else value)]
    while ancestors:
        for child in ancestors[-1]:
            kind = type(child)
            if kind is not dict and kind is not list:
                continue
            if len(ancestors) >= 64:
                return False
            ancestors.append(iter(child.values() if kind is dict else child))
            break
        else:
            ancestors.pop()
    return True


def _read_verified_revision(
    conn: Connection[Any], space_id: str, revision_id: str, cache: VerifiedKnowledgeRevisionCache,
    *, keep_rows: Callable[[dict[str, Any]], None] | None = None,
) -> StoredKnowledgeRevision | Literal[False] | None:
    row = conn.execute(
        sql.SQL(
            f"SELECT {_RAW_REVISION_SELECT} FROM {{}}.knowledge_revisions "
            "WHERE space_id = %s AND revision_id = %s AND retired_payload_sha256 IS NULL"
        ).format(sql.Identifier(SCHEMA)), (space_id, revision_id),
    ).fetchone()
    if row is None:
        return None
    key = _source_key(row, space_id, revision_id)
    if key is None:
        return False
    proof, generation = cache._lookup(key)
    if proof is not None:
        return proof.restore()
    decoded = dict(row)
    try:
        decoded["graph_payload"] = json.loads(row["graph_payload"])
        decoded["revision_payload"] = json.loads(row["revision_payload"])
        if not _bounded_depth(decoded["graph_payload"]) or not _bounded_depth(
            decoded["revision_payload"]
        ):
            return False
    except RecursionError:
        return False
    # Same active serialization depth as _read_revision -> _reconstruct. For
    # deep/nonstandard rows return first, then use the ORIGINAL read path.
    stored = _reconstruct(decoded)
    cache._store(key, stored, generation)
    if keep_rows is not None:
        keep_rows(decoded["graph_payload"])
    return stored

def _insert_revision(
    conn: Connection[Any],
    stored: StoredKnowledgeRevision,
    *,
    capture_parsed: Callable[[ParsedKnowledgeRevision], None] | None = None,
) -> None:
    revision = stored.revision
    payload = stored.graph_payload
    envelope = revision.model_dump(mode="json")
    fingerprint = canonical_sha256({"graph_payload": payload, "revision": envelope})
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.knowledge_revisions (
                space_id,
                revision_id,
                parent_revision_id,
                created_at,
                graph_schema,
                graph_payload_sha256,
                schema_version,
                record_fingerprint,
                revision_payload,
                graph_payload
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
        ).format(sql.Identifier(SCHEMA)),
        (
            revision.space_id,
            revision.revision_id,
            revision.parent_revision_id,
            revision.created_at,
            revision.graph_schema,
            revision.graph_payload_sha256,
            revision.schema_version,
            fingerprint,
            jsonb(envelope),
            jsonb(payload),
        ),
    )

    _insert_artifact(conn, stored, capture_parsed=capture_parsed)


def _advance_head(conn: Connection[Any], head: KnowledgeHead, event: KnowledgeHeadEvent) -> None:
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.knowledge_heads (
                space_id, head_revision_id, updated_at, schema_version
            ) VALUES (%s, %s, %s, %s)
            ON CONFLICT (space_id) DO UPDATE SET
                head_revision_id = EXCLUDED.head_revision_id,
                updated_at = EXCLUDED.updated_at,
                schema_version = EXCLUDED.schema_version
            """
        ).format(sql.Identifier(SCHEMA)),
        (head.space_id, head.head_revision_id, head.updated_at, head.schema_version),
    )
    if event.event_kind != "publish":
        raise PersistenceIntegrityError("V5.2 head events are publish only")
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.knowledge_head_events (
                space_id, event_kind, previous_revision_id,
                target_revision_id, occurred_at
            ) VALUES (%s, %s, %s, %s, %s)
            """
        ).format(sql.Identifier(SCHEMA)),
        (
            event.space_id, event.event_kind, event.previous_revision_id,
            event.target_revision_id, event.occurred_at,
        ),
    )


def _read_receipt(
    conn: Connection[Any], space_id: str, publication_id: str
) -> KnowledgePublicationReceipt | None:
    row = conn.execute(
        sql.SQL(
            """
            SELECT schema_version, space_id, publication_id, command_sha256,
                   expected_parent_revision_id, published_revision_id,
                   graph_payload_sha256, status, record_fingerprint
            FROM {}.knowledge_publication_receipts
            WHERE space_id = %s AND publication_id = %s
            """
        ).format(sql.Identifier(SCHEMA)),
        (space_id, publication_id),
    ).fetchone()
    return None if row is None else _verify_publication_receipt_row(row)


def _read_publication_receipts(
    conn: Connection[Any], space_id: str, publication_ids: Sequence[str]
) -> dict[str, KnowledgePublicationReceipt]:
    if not publication_ids:
        return {}
    rows = conn.execute(
        sql.SQL(
            """
            SELECT schema_version, space_id, publication_id, command_sha256,
                   expected_parent_revision_id, published_revision_id,
                   graph_payload_sha256, status, record_fingerprint
            FROM {}.knowledge_publication_receipts
            WHERE space_id = %s AND publication_id = ANY(%s)
            """
        ).format(sql.Identifier(SCHEMA)),
        (space_id, list(publication_ids)),
    ).fetchall()
    return {row["publication_id"]: _verify_publication_receipt_row(row) for row in rows}


def _verify_publication_receipt_row(row: dict[str, Any]) -> KnowledgePublicationReceipt:
    fingerprint = row["record_fingerprint"]
    receipt_data = dict(row)
    receipt_data.pop("record_fingerprint", None)
    try:
        receipt = KnowledgePublicationReceipt.model_validate(receipt_data)
    except Exception as exc:
        raise PersistenceIntegrityError(
            f"failed to reconstruct publication receipt: {exc}"
        ) from exc
    expected_fingerprint = canonical_sha256(receipt.model_dump(mode="json"))
    if expected_fingerprint != fingerprint:
        raise PersistenceIntegrityError("publication receipt fingerprint drift")
    return receipt


def _insert_receipt(conn: Connection[Any], receipt: KnowledgePublicationReceipt) -> None:
    payload = receipt.model_dump(mode="json")
    fingerprint = canonical_sha256(payload)
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.knowledge_publication_receipts (
                schema_version, space_id, publication_id, command_sha256,
                expected_parent_revision_id, published_revision_id,
                graph_payload_sha256, status, record_fingerprint
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
        ).format(sql.Identifier(SCHEMA)),
        (
            receipt.schema_version, receipt.space_id, receipt.publication_id,
            receipt.command_sha256, receipt.expected_parent_revision_id,
            receipt.published_revision_id, receipt.graph_payload_sha256,
            receipt.status, fingerprint,
        ),
    )


def _read_space_provisioning_receipt(
    conn: Connection[Any], allocation_id: str
) -> KnowledgeSpaceProvisioningReceipt | None:
    row = conn.execute(
        sql.SQL(
            """
            SELECT schema_version, allocation_id, request_sha256, space_id,
                   publication_id, receipt_payload, record_fingerprint
            FROM {}.knowledge_space_provisioning_receipts
            WHERE allocation_id = %s
            """
        ).format(sql.Identifier(SCHEMA)),
        (allocation_id,),
    ).fetchone()
    if row is None:
        return None
    payload = _normalize(row["receipt_payload"])
    if canonical_sha256(payload) != row["record_fingerprint"]:
        raise PersistenceIntegrityError("space provisioning receipt fingerprint drift")
    try:
        receipt = KnowledgeSpaceProvisioningReceipt.model_validate(payload)
    except Exception as exc:
        raise PersistenceIntegrityError(
            f"failed to reconstruct space provisioning receipt: {exc}"
        ) from exc
    if (
        row["schema_version"] != receipt.schema_version
        or row["allocation_id"] != receipt.allocation_id
        or row["request_sha256"] != receipt.request_sha256
        or row["space_id"] != receipt.space_id
        or row["publication_id"] != receipt.publication_receipt.publication_id
    ):
        raise PersistenceIntegrityError("space provisioning receipt column drift")
    stored_publication = _read_receipt(
        conn, receipt.space_id, receipt.publication_receipt.publication_id
    )
    if stored_publication != receipt.publication_receipt:
        raise PersistenceIntegrityError("space provisioning publication receipt drift")
    return receipt


def _insert_space_provisioning_receipt(
    conn: Connection[Any], receipt: KnowledgeSpaceProvisioningReceipt
) -> None:
    payload = receipt.model_dump(mode="json")
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.knowledge_space_provisioning_receipts (
                schema_version, allocation_id, request_sha256, space_id,
                publication_id, receipt_payload, record_fingerprint
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """
        ).format(sql.Identifier(SCHEMA)),
        (
            receipt.schema_version,
            receipt.allocation_id,
            receipt.request_sha256,
            receipt.space_id,
            receipt.publication_receipt.publication_id,
            jsonb(payload),
            canonical_sha256(payload),
        ),
    )


def _read_result_row(
    conn: Connection[Any], space_id: str, publication_id: str
) -> dict[str, Any] | None:
    return conn.execute(
        sql.SQL(
            """
            SELECT schema_version, space_id, publication_id,
                   prospective_request_sha256, published_revision_id,
                   result_bindings, status, record_fingerprint
            FROM {}.knowledge_prospective_publication_results
            WHERE space_id = %s AND publication_id = %s
            """
        ).format(sql.Identifier(SCHEMA)),
        (space_id, publication_id),
    ).fetchone()


def _converted_result(
    conn: Connection[Any], receipt: KnowledgePublicationReceipt | None
) -> KnowledgeProspectivePublicationResult | None:
    """Read only the sealed v1 allocation under a stable snapshot or space lock."""
    if receipt is None:
        return None
    from ...application.vnext.errors import KnowledgeReadContextIntegrityError
    from .record_head import _retained_metadata
    from .record_search_publication import _publication

    try:
        selected = _retained_metadata(conn, receipt.space_id, receipt.published_revision_id)
    except KnowledgeReadContextIntegrityError as exc:
        raise PersistenceIntegrityError("prospective result references missing revision") from exc
    if selected is None:
        return None
    child, event, _ = selected
    if not isinstance(child, KnowledgeRevision):
        raise PersistenceIntegrityError("record publication requires record verification")
    verified = _publication(conn, receipt.space_id, event, receipt.publication_id)
    if verified is None:
        raise PersistenceIntegrityError("missing converted publication")
    return verified


def _read_prospective_result(
    conn: Connection[Any], space_id: str, publication_id: str
) -> KnowledgeProspectivePublicationResult | None:
    row = _read_result_row(conn, space_id, publication_id)
    if row is None:
        return None
    fingerprint = row["record_fingerprint"]
    result_data = dict(row)
    result_data["results"] = result_data.pop("result_bindings")
    result_data.pop("record_fingerprint", None)
    try:
        result = KnowledgeProspectivePublicationResult.model_validate(result_data)
    except Exception as exc:
        raise PersistenceIntegrityError(
            f"failed to reconstruct prospective publication result: {exc}"
        ) from exc
    if canonical_sha256(result.model_dump(mode="json")) != fingerprint:
        raise PersistenceIntegrityError("prospective result fingerprint drift")
    revision = _read_revision(conn, space_id, result.published_revision_id)
    if revision is None:
        raise PersistenceIntegrityError("prospective result references missing revision")
    return result


def _insert_prospective_result(
    conn: Connection[Any], result: KnowledgeProspectivePublicationResult
) -> None:
    payload = result.model_dump(mode="json")
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.knowledge_prospective_publication_results (
                schema_version, space_id, publication_id,
                prospective_request_sha256, published_revision_id,
                result_bindings, status, record_fingerprint
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """
        ).format(sql.Identifier(SCHEMA)),
        (
            result.schema_version,
            result.space_id,
            result.publication_id,
            result.prospective_request_sha256,
            result.published_revision_id,
            jsonb([item.model_dump(mode="json") for item in result.results]),
            result.status,
            canonical_sha256(payload),
        ),
    )


def _read_parent_graph_schema(
    conn: Connection[Any], space_id: str, revision_id: str
) -> str | None:
    revision = _read_revision_header(conn, space_id, revision_id)
    return revision.graph_schema if revision is not None else None


def _read_revision_header(
    conn: Connection[Any], space_id: str, revision_id: str, *, retired_only: bool = False,
) -> KnowledgeRevision | None:
    """Authenticate the immutable revision link without loading its Graph payload."""
    row = conn.execute(
        f"""SELECT parent_revision_id, created_at, graph_schema, graph_payload_sha256,
                   schema_version, revision_payload
            FROM {SCHEMA}.knowledge_revisions
            WHERE space_id = %s AND revision_id = %s"""
        + (" AND retired_payload_sha256 IS NOT NULL" if retired_only else ""),
        (space_id, revision_id),
    ).fetchone()
    if row is None:
        return None
    return _verify_revision_header(row, space_id, revision_id)


def _verify_revision_header(
    row: dict[str, Any], space_id: str, revision_id: str,
) -> KnowledgeRevision:
    try:
        revision = KnowledgeRevision.model_validate(row["revision_payload"])
    except Exception as exc:
        raise PersistenceIntegrityError(f"failed to reconstruct KnowledgeRevision: {exc}") from exc
    expected = compute_knowledge_revision_id(
        space_id=revision.space_id,
        parent_revision_id=revision.parent_revision_id,
        operation_ids=revision.operation_ids,
        graph_schema=revision.graph_schema,
        graph_payload_sha256=revision.graph_payload_sha256,
        domain_contract_ref=revision.domain_contract_ref,
        semantic_profile_ref=revision.semantic_profile_ref,
        migration_origin_ref=revision.migration_origin_ref,
    )
    if (
        revision.space_id != space_id
        or revision.revision_id != revision_id
        or expected != revision_id
        or revision.parent_revision_id != row["parent_revision_id"]
        or revision.graph_schema != row["graph_schema"]
        or revision.graph_payload_sha256 != row["graph_payload_sha256"]
        or revision.schema_version != row["schema_version"]
        or _normalize(revision.created_at) != _normalize(row["created_at"])
    ):
        raise PersistenceIntegrityError("publication parent Graph header drift")
    return revision


def _reconstruct(
    row: dict[str, Any], *, canonical_payload: str | None = None
) -> StoredKnowledgeRevision:
    try:
        revision = KnowledgeRevision.model_validate(row["revision_payload"])
    except Exception as exc:
        raise PersistenceIntegrityError(f"failed to reconstruct KnowledgeRevision: {exc}") from exc
    payload = row["graph_payload"]
    if not isinstance(payload, dict):
        raise PersistenceIntegrityError("knowledge revision graph_payload is not an object")
    # The imported-profile reader can supply the canonical encoding of these same rows.
    payload_json = canonical_json(payload) if canonical_payload is None else canonical_payload
    payload_bytes = payload_json.encode("utf-8")
    # These are the two sorted keys of the existing canonical fingerprint
    # object. Stream their canonical values without serializing the graph twice.
    fingerprint = hashlib.sha256(b'{"graph_payload":')
    fingerprint.update(payload_bytes)
    fingerprint.update(b',"revision":')
    fingerprint.update(canonical_json(revision.model_dump(mode="json")).encode("utf-8"))
    fingerprint.update(b"}")
    if fingerprint.hexdigest() != row["record_fingerprint"]:
        raise PersistenceIntegrityError("knowledge revision record_fingerprint drift")
    if revision.space_id != row["space_id"] or revision.revision_id != row["revision_id"]:
        raise PersistenceIntegrityError("knowledge revision identity column drift")
    if revision.parent_revision_id != row["parent_revision_id"]:
        raise PersistenceIntegrityError("knowledge revision parent column drift")
    if revision.graph_schema != row["graph_schema"]:
        raise PersistenceIntegrityError("knowledge revision graph_schema column drift")
    if revision.graph_payload_sha256 != row["graph_payload_sha256"]:
        raise PersistenceIntegrityError("knowledge revision payload hash column drift")
    if revision.schema_version != row["schema_version"]:
        raise PersistenceIntegrityError("knowledge revision schema_version column drift")
    if _normalize(revision.created_at) != _normalize(row["created_at"]):
        raise PersistenceIntegrityError("knowledge revision created_at column drift")
    # Validate the stored envelope directly. Rebuilding a publication command
    # recursively revalidates the entire graph even though this is a read.
    payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    if payload_sha256 != revision.graph_payload_sha256:
        raise PersistenceIntegrityError("stored graph payload hash mismatch")
    expected_revision_id = compute_knowledge_revision_id(
        space_id=revision.space_id,
        parent_revision_id=revision.parent_revision_id,
        operation_ids=revision.operation_ids,
        graph_schema=revision.graph_schema,
        graph_payload_sha256=payload_sha256,
        domain_contract_ref=revision.domain_contract_ref,
        semantic_profile_ref=revision.semantic_profile_ref,
        migration_origin_ref=revision.migration_origin_ref,
    )
    if expected_revision_id != revision.revision_id:
        raise PersistenceIntegrityError("recomputed native revision id disagrees with stored id")
    return StoredKnowledgeRevision(
        revision=revision,
        graph_payload_sha256=revision.graph_payload_sha256,
        _payload_json=payload_json,
    )
