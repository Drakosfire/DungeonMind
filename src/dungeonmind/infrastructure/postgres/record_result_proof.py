"""Bind a legacy command and its durable allocations while the full graph is available."""

from collections.abc import Mapping
from typing import Any, Literal

from psycopg import Connection

from ...application.vnext.prospective import allocate_prospective_result_id
from ...application.vnext.publication import _command_from_stored
from ...application.vnext.records import StoredKnowledgeRevision
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...contracts.vnext.prospective import KnowledgeProspectivePublicationResult
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .vnext_knowledge import _read_receipt, _read_result_row

_Mode = Literal["convert", "restore", "records", "snapshots"]


def _bound_result(
    conn: Connection[Any], space: str, publication: str
) -> KnowledgeProspectivePublicationResult:
    row = _read_result_row(conn, space, publication)
    if row is None:
        raise PersistenceIntegrityError("missing publication result")
    fingerprint = row.pop("record_fingerprint")
    row["results"] = row.pop("result_bindings")
    try:
        result = KnowledgeProspectivePublicationResult.model_validate(row)
    except ValueError as exc:
        raise PersistenceIntegrityError("invalid publication result") from exc
    if (
        canonical_sha256(row) != fingerprint
        or canonical_sha256(result.model_dump(mode="json")) != fingerprint
    ):
        raise PersistenceIntegrityError("publication result fingerprint drift")
    for binding in result.results:
        if binding.durable_id != allocate_prospective_result_id(
            space_id=space,
            publication_id=publication,
            client_op_id=binding.client_op_id,
            result_kind=binding.result_kind,
        ):
            raise PersistenceIntegrityError("publication result allocation drift")
    return result


def _legacy_proof(
    conn: Connection[Any],
    header: KnowledgeRevision,
    result: KnowledgeProspectivePublicationResult,
    bodies: Mapping[tuple[str, str], Any],
    *,
    command: str | None = None,
) -> str:
    receipt = _read_receipt(conn, header.space_id, result.publication_id)
    if (
        receipt is None
        or receipt.expected_parent_revision_id != header.parent_revision_id
        or receipt.graph_payload_sha256 != header.graph_payload_sha256
        or receipt.published_revision_id != header.revision_id
        or result.published_revision_id != header.revision_id
        or result.space_id != header.space_id
        or (command is not None and receipt.command_sha256 != command)
    ):
        raise PersistenceIntegrityError("converted publication receipt drift")
    selected = []
    for binding in result.results:
        key = (binding.result_kind, binding.durable_id)
        body = bodies.get(key)
        if body is None or body.get(binding.result_kind + "_id") != binding.durable_id:
            raise PersistenceIntegrityError("missing converted result binding")
        selected.append(body)
    return canonical_sha256(
        [
            "converted-result-v1",
            header.model_dump(mode="json"),
            receipt.model_dump(mode="json"),
            result.model_dump(mode="json"),
            selected,
        ]
    )


def _result_index(
    conn: Connection[Any], space: str, retired: dict[str, str], mode: _Mode
) -> dict[str, dict[str, str | None]]:
    # Read once for the World. The caller already holds the conversion lock.
    # Read-only audits instead share one repeatable snapshot.
    sql = """SELECT r.publication_id,r.published_revision_id,r.conversion_sha256,
                    p.published_revision_id AS child
             FROM dungeonmind.knowledge_prospective_publication_results r
             JOIN dungeonmind.knowledge_publication_receipts p USING (space_id,publication_id)
             WHERE r.space_id=%s"""
    if mode in ("convert", "restore"):
        sql += " FOR UPDATE OF r,p"
    index: dict[str, dict[str, str | None]] = {}
    for row in conn.execute(sql, (space,)):
        rid = row["published_revision_id"]
        if row["child"] != rid:
            raise PersistenceIntegrityError("prospective result child mismatch")
        if rid not in retired:
            index.setdefault(rid, {})[row["publication_id"]] = row["conversion_sha256"]
    return index


def _check_results(
    conn: Connection[Any],
    stored: StoredKnowledgeRevision,
    graph: dict[str, Any],
    publications: dict[str, str | None],
    mode: _Mode,
) -> None:
    if not publications:
        return
    header = stored.revision
    command = canonical_sha256(_command_from_stored(stored).model_dump(mode="json"))
    bodies = {
        (kind, item[kind + "_id"]): item
        for kind in ("entity", "assertion")
        for item in graph["entities" if kind == "entity" else "assertions"]
    }
    for publication, saved in publications.items():
        result = _bound_result(conn, header.space_id, publication)
        proof = _legacy_proof(conn, header, result, bodies, command=command)
        if saved != (proof if mode in ("records", "restore") else None):
            raise PersistenceIntegrityError("unexpected conversion result proof")
        if mode in ("convert", "restore"):
            changed = conn.execute(
                """UPDATE dungeonmind.knowledge_prospective_publication_results
                   SET conversion_sha256=%s WHERE space_id=%s AND publication_id=%s""",
                (proof if mode == "convert" else None, header.space_id, publication),
            )
            if changed.rowcount != 1:
                raise PersistenceIntegrityError("conversion result lost")
