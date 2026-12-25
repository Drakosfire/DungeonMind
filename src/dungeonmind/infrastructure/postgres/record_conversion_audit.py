"""Offline parity check for one staged v1 history, before the first record edit."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal

from psycopg import Connection

from ...domain.canonical import canonical_json, canonical_sha256, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_conversion import _verified_graph
from .record_import import _require_head
from .record_result_proof import _Mode, _result_index
from .relational_history import HistoryRehearsal, _lineage
from .vnext_deletion import _committed_receipt, _load_graph
from .vnext_knowledge import _read_publication_receipts


@dataclass(frozen=True, slots=True)
class ConversionAudit:
    storage: Literal["snapshots", "records"]
    history: HistoryRehearsal
    history_sha256: str


def _receipts(conn: Connection[Any], space: str) -> tuple[list[str], list[str]]:
    publications = conn.execute(
        """SELECT p.publication_id, p.record_fingerprint, r.parent_revision_id,
                  r.graph_payload_sha256, r.revision_id, b.record_fingerprint AS result_digest
           FROM dungeonmind.knowledge_publication_receipts p
           LEFT JOIN dungeonmind.knowledge_revisions r
             ON p.space_id=r.space_id AND p.published_revision_id=r.revision_id
           LEFT JOIN dungeonmind.knowledge_prospective_publication_results b
             ON p.space_id=b.space_id AND p.publication_id=b.publication_id
           WHERE p.space_id=%s ORDER BY p.publication_id COLLATE "C" """,
        (space,),
    ).fetchall()
    checked = _read_publication_receipts(conn, space, [p["publication_id"] for p in publications])
    published = []
    for row in publications:
        receipt = checked.get(row["publication_id"])
        if (
            receipt is None
            or receipt.published_revision_id != row["revision_id"]
            or receipt.graph_payload_sha256 != row["graph_payload_sha256"]
            or receipt.expected_parent_revision_id != row["parent_revision_id"]
        ):
            raise PersistenceIntegrityError("conversion publication receipt drift")
        fingerprint = row["record_fingerprint"]
        if row["result_digest"] is not None:
            fingerprint = canonical_sha256(["prospective", fingerprint, row["result_digest"]])
        published.append(fingerprint)

    deleted = []
    key = sha256_text(space)
    for row in conn.execute(
        """SELECT * FROM dungeonmind.knowledge_deletion_receipts
           WHERE space_key=%s OR receipt->>'space_key'=%s ORDER BY operation_id""",
        (key, key),
    ):
        if (
            row["checkpoint_parent_revision_id"] is not None
            or row["pdf_head_revision_id"] is not None
        ):
            raise PersistenceIntegrityError("conversion audit after record deletion")
        if _committed_receipt(row).purge_id != row["purge_id"]:
            raise PersistenceIntegrityError("conversion deletion receipt drift")
        deleted.append(canonical_sha256([str(row["operation_id"]), row["fingerprint"]]))
    return published, deleted


def _intervals(conn: Connection[Any], space: str) -> tuple[int, str]:
    # Include closed versions and exact boundaries, even when two different
    # interval layouts produce identical exports at every publication.
    digest = sha256()
    count = 0
    with conn.cursor(name="dm_conversion_versions") as cursor:
        cursor.execute(
            """SELECT kind, record_id, start_at, end_at, position_override, body::text
               FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s ORDER BY kind, record_id, start_at""",
            (space,),
        )
        for row in cursor:
            digest.update(canonical_json(row).encode("utf-8") + b"\n")
            count += 1
    return count, digest.hexdigest()


def _audit(conn: Connection[Any], space: str, expected: str) -> ConversionAudit:
    conn.execute("SET LOCAL row_security = off")
    _require_head(conn, space, expected)
    registration = conn.execute(
        "SELECT record_backed FROM dungeonmind.knowledge_graph_storage WHERE space_id=%s",
        (space,),
    ).fetchone()
    if registration is None:
        raise PersistenceIntegrityError("missing conversion registration")
    records = registration["record_backed"]
    positions = _lineage(conn, space)
    headers = conn.execute(
        """SELECT revision_id, schema_version, graph_payload IS NULL AS missing,
                  record_backed, record_fingerprint, retired_payload_sha256 AS residual
           FROM dungeonmind.knowledge_revisions WHERE space_id=%s""",
        (space,),
    ).fetchall()
    if any(
        h["schema_version"] != "dm_knowledge_revision_v1"
        or h["missing"] != records
        or h["record_backed"] != records
        for h in headers
    ):
        raise PersistenceIntegrityError("expected uniform v1 conversion history")
    receipts = _receipts(conn, space)
    retired = {h["revision_id"]: h["residual"] for h in headers if h["residual"] is not None}
    if expected in retired:
        raise PersistenceIntegrityError("retired conversion head")
    fingerprints = {h["revision_id"]: h["record_fingerprint"] for h in headers}
    exports = []
    retained_rows = residual_rows = 0
    mode: _Mode = "records" if records else "snapshots"
    index = _result_index(conn, space, retired, mode)
    for step, rid in positions:
        graph = _verified_graph(conn, space, step, rid, retired, index.get(rid, {}), mode)
        payload = canonical_json(graph)
        if not records and payload != canonical_json(_load_graph(conn, space, rid)):
            raise PersistenceIntegrityError("conversion snapshot mismatch")
        # Bind the retirement marker separately. Never offer a residual as
        # a readable original, even if its bytes happen to be identical.
        exports.append((step, rid, fingerprints[rid], rid in retired, sha256_text(payload)))
        if rid in retired:
            residual_rows += sum(map(len, graph.values()))
        else:
            retained_rows += sum(map(len, graph.values()))
    versions, intervals = _intervals(conn, space)
    history = HistoryRehearsal(
        len(positions) - len(retired), len(retired), retained_rows, versions, residual_rows
    )
    return ConversionAudit(
        "records" if records else "snapshots",
        history,
        canonical_sha256(["conversion-v1", space, expected, exports, intervals, receipts]),
    )


def audit_record_conversion(
    database: PostgresDatabase, *, space_id: str, expected_head_revision_id: str
) -> ConversionAudit:
    """Compare history_sha256 across conversion and restore. Never grants read authority."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return _audit(conn, space_id, expected_head_revision_id)
