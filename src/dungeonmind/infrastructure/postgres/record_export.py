"""Offline canonical graph export from a pinned snapshot or record revision."""

from __future__ import annotations

from typing import Any

from psycopg import Connection

from ...application.vnext.materialization import (
    decode_native_graph_payload,
    encode_native_graph_payload,
)
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...domain.canonical import canonical_json
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import _header, _verify_transition
from .record_import import _export_import, _read_imported_revision
from .relational_history import _lineage


def _verify_suffix(conn: Connection[Any], space: str, target: RecordRevision) -> None:
    # A consistent but unrelated event inserted between two pinned parents would
    # change range membership. Check that the event order is the actual chain.
    _lineage(conn, space)
    publications: dict[str, list[str]] = {}
    for row in conn.execute(
        """
        SELECT publication_id,published_revision_id FROM dungeonmind.knowledge_publication_receipts
        WHERE space_id=%s AND schema_version='dm_knowledge_publication_receipt_v2'
        """,
        (space,),
    ):
        publications.setdefault(row["published_revision_id"], []).append(row["publication_id"])

    child = target
    while True:
        keys = publications.get(child.revision_id, [])
        if len(keys) != 1:
            raise PersistenceIntegrityError("expected one publication for record revision")
        intent = RecordPublicationIntent.from_plan(keys[0], child)
        transition = _verify_transition(conn, intent)
        if transition is None or transition.revision != child:
            raise PersistenceIntegrityError("missing or inconsistent record transition")
        parent, _ = _header(conn, space, child.parent_revision_id)
        if (
            child.graph_schema != parent.graph_schema
            or child.domain_contract_ref != parent.domain_contract_ref
            or child.semantic_profile_ref != parent.semantic_profile_ref
            or child.migration_origin_ref != parent.migration_origin_ref
        ):
            raise PersistenceIntegrityError("record append changed parent descriptors")
        if not isinstance(parent, RecordRevision):
            # Authenticate all inherited rows together once, using original v1 order.
            if _read_imported_revision(conn, space, parent.revision_id) is None:
                raise PersistenceIntegrityError("missing imported record ancestor")
            return
        child = parent


def export_record_graph(
    database: PostgresDatabase, *, space_id: str, revision_id: str
) -> bytes | None:
    """Audit one graph on an isolated copy. Never use for access or commit verification."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if not conn.execute(
            """
            SELECT 1 FROM dungeonmind.knowledge_revisions
            WHERE space_id=%s AND revision_id=%s AND retired_payload_sha256 IS NULL
            """,
            (space_id, revision_id),
        ).fetchone():
            return None
        target, step = _header(conn, space_id, revision_id)
        if not isinstance(target, RecordRevision):
            original = _read_imported_revision(conn, space_id, revision_id)
            if original is None:
                raise PersistenceIntegrityError("missing pinned imported revision")
            return canonical_json(original[0].graph_payload).encode("utf-8")
        _verify_suffix(conn, space_id, target)
        return canonical_json(_record_graph(conn, target, step)).encode("utf-8")


def _record_graph(
    conn: Connection[Any], target: RecordRevision, step: int
) -> dict[str, Any]:
    """Project a position in an already verified record suffix."""
    # An original snapshot may have order overrides or omitted model defaults.
    # Its child follows the same native encoder as a snapshot publication.
    content = decode_native_graph_payload(
        _export_import(conn, target.space_id, step), graph_schema=target.graph_schema
    )
    return encode_native_graph_payload(
        entities={e.entity_id: e for e in content.entities},
        assertions={a.assertion_id: a for a in content.assertions},
        aliases={a.alias_id: a for a in content.aliases},
        evidence={e.evidence_ref_id: e for e in content.evidence},
    )
