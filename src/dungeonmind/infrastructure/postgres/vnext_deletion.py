"""Atomic, explicitly confirmed deletion in one owner-authorized native space."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg import Connection, sql

from dungeonmind.application.vnext.authority import commit_expected_parent, revision_from_command
from dungeonmind.application.vnext.builder import build_parsed_knowledge_revision
from dungeonmind.application.vnext.deletion import DeletionRefused, check_scope, survivors
from dungeonmind.application.vnext.errors import GovernedMaterializationIntegrityError
from dungeonmind.application.vnext.materialization import decode_native_graph_payload
from dungeonmind.application.vnext.records import StoredKnowledgeRevision
from dungeonmind.contracts.vnext.deletion import (
    DeletionAction,
    DeletionCounts,
    DeletionReceipt,
    DeletionRequest,
    DeletionScope,
)
from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
from dungeonmind.domain.canonical import canonical_sha256, sha256_text
from dungeonmind.domain.errors import PersistenceIntegrityError

from ._pdf_deletion import check_pdf, delete_pdf
from .database import SCHEMA, PostgresDatabase, jsonb
from .record_source_audit import audit_record_publication
from .vnext_knowledge import (
    _advance_head,
    _insert_revision,
    _read_head,
    _read_revision,
    _read_revision_header,
    _read_space_provisioning_receipt,
    _verify_publication_receipt_row,
)
from .vnext_sources import (
    _lock_native_epoch,
    _read_source_publication,
    _verified_native_metadata,
    _verify_extension_row,
)

if TYPE_CHECKING:
    from .record_retirement import RecordDeletionParent

Guard = Callable[[DeletionRequest, DeletionAction], AbstractContextManager[DeletionScope]]
Wire = dict[str, Any]
# Ordered child first. Never cascade or infer ownership from a name prefix.
_DERIVED = (
    "selective_read_records",
    "selective_read_buckets",
    "selective_read_proofs",
    "selective_read_activations",
    "knowledge_native_read_artifacts",
)
_SPACE = (
    *_DERIVED,
    "knowledge_native_span_terms",
    "knowledge_native_source_spans",
    "knowledge_native_source_withdrawals",
    "knowledge_native_source_publications",
    "knowledge_native_source_extensions",
    "knowledge_native_source_admissions",
    "knowledge_native_pdf_sources",
    "knowledge_prospective_publication_results",
    "knowledge_space_provisioning_receipts",
    "knowledge_publication_receipts",
    "knowledge_head_events",
    "knowledge_heads",
    "knowledge_revisions",
    "knowledge_spaces",
)
_RECORD_SPACE = (*_SPACE, "knowledge_record_versions", "knowledge_graph_storage")


@dataclass(frozen=True)
class _Plan:
    preview: Wire
    parent: StoredKnowledgeRevision | RecordDeletionParent
    affected: list[str]
    rows: dict[str, int]
    protected_digest: str
    allocation_key: str | None
    artifact_key: str | None


def _load_graph(conn: Connection[Any], space: str, rid: str) -> Wire:
    """Subsequent deletions must also excise records in previously retired history."""
    stored = _read_revision(conn, space, rid)
    if stored is not None:
        return stored.graph_payload
    row = conn.execute(
        """
        SELECT graph_payload, retired_payload_sha256 FROM dungeonmind.knowledge_revisions
        WHERE space_id=%s AND revision_id=%s
    """,
        (space, rid),
    ).fetchone()
    if row is None or canonical_sha256(row["graph_payload"]) != row["retired_payload_sha256"]:
        raise PersistenceIntegrityError("retired snapshot integrity failure")
    return row["graph_payload"]


def _history(conn: Connection[Any], request: DeletionRequest, *, lock: bool) -> list[str]:
    space = request.space_id
    rows = conn.execute(
        """
        SELECT revision_id FROM dungeonmind.knowledge_revisions
        WHERE space_id=%s ORDER BY revision_id
    """
        + (" FOR UPDATE" if lock else ""),
        (space,),
    ).fetchall()
    affected = []
    for row in rows:
        rid = row["revision_id"]
        revision = _read_revision_header(conn, space, rid)
        if revision is None or revision.migration_origin_ref is not None:
            raise DeletionRefused("external_authority")
        # A missing or opaque evidence identity cannot prove a PDF is
        # unreferenced. Authenticate and decode even retired residuals before
        # relying on the SQL counts, including rows without a publication.
        graph = _load_graph(conn, space, rid)
        if (
            not isinstance(graph, dict)
            or set(graph) != {"entities", "aliases", "evidence", "assertions"}
            or not all(isinstance(items, list) for items in graph.values())
        ):
            raise DeletionRefused("unsupported_dependency")
        try:
            decode_native_graph_payload(graph, graph_schema=revision.graph_schema)
        except GovernedMaterializationIntegrityError:
            raise DeletionRefused("unsupported_dependency") from None
        if request.target_kind in {"entity", "assertion"} and survivors(graph, request) == graph:
            continue
        affected.append(rid)
    return affected


def _source_proofs(
    conn: Connection[Any],
    space: str,
    *,
    lock: bool,
    audited_records: dict[str, bool] | None = None,
) -> set[str]:
    """Verify all scoped links before using any of them to rule out a dependency.

    Filtering by origin, publication or mode first would miss damaged rows.
    The epoch and space locks exclude new publications. Lock the existing
    admissions too, including against term writers outside publication.
    """
    suffix = " FOR UPDATE" if lock else ""
    publications = {}
    record_children = {}
    for row in conn.execute(
        """
        SELECT schema_version, space_id, publication_id, command_sha256,
               expected_parent_revision_id, published_revision_id,
               graph_payload_sha256, status, record_fingerprint
        FROM dungeonmind.knowledge_publication_receipts WHERE space_id=%s
        """
        + suffix,
        (space,),
    ).fetchall():
        key = row["publication_id"]
        if row["schema_version"] == "dm_knowledge_publication_receipt_v2":
            record_children[key] = row["published_revision_id"]
        else:
            publications[key] = _verify_publication_receipt_row(row)
    rows = conn.execute(
        """
        SELECT schema_version, space_id, admission_id, command_sha256, source_authority_epoch,
               source_artifact_id, source_revision_id, published_revision_id,
               source_artifact, source_revision, origin, span_proofs,
               receipt_payload, record_fingerprint
        FROM dungeonmind.knowledge_native_source_admissions WHERE space_id=%s
        """
        + suffix,
        (space,),
    ).fetchall()
    # Acquire the requested publication and admission locks before any
    # record source readback. Every evidence introduction needs a companion.
    if audited_records is not None:
        # One receipt per v2 header, including retired creations. Only the
        # record planner can attest to a complete, checkpoint-verified history.
        if sorted(record_children.values()) != sorted(audited_records):
            raise PersistenceIntegrityError("record publication coverage mismatch")
        record_children = {
            key: rid for key, rid in record_children.items() if not audited_records[rid]
        }
    extension_rows = conn.execute(
        "SELECT * FROM dungeonmind.knowledge_native_source_extensions WHERE space_id=%s" + suffix,
        (space,),
    ).fetchall()
    record_extensions = {}
    for row in extension_rows:
        payload = row["receipt_payload"]
        if not isinstance(payload, dict):
            raise PersistenceIntegrityError("invalid source extension payload")
        if payload.get("schema_version") == "dm_native_source_evidence_extension_receipt_v2":
            record_extensions[row["extension_id"]] = row
    record_sources = {
        key: rid
        for key, rid in record_children.items()
        if audit_record_publication(conn, space, key, rid, extension=record_extensions.get(key))
    }
    record_admissions = {
        row["admission_id"]: row["published_revision_id"]
        for row in rows
        if row["schema_version"] == "dm_native_source_admission_receipt_v2"
    }
    # No extension may stand in for an admission, hide a retired child or
    # claim a publication without an evidence introduction.
    if (
        not record_extensions.keys() <= record_sources.keys()
        or {k: rid for k, rid in record_sources.items() if k not in record_extensions}
        != record_admissions
    ):
        raise PersistenceIntegrityError("record source publication coverage mismatch")
    protected = set(record_sources.values())
    roots = {}
    legacy = [row for row in rows if row["admission_id"] not in record_admissions]
    for record in _verified_native_metadata(conn, space, legacy):
        root = record["receipt"]
        if publications.get(root.admission_id) != root.publication_receipt:
            raise PersistenceIntegrityError("native source publication drift")
        roots[root.admission_id] = root
        protected.add(root.published_revision_id)
    for row in extension_rows:
        if row["extension_id"] in record_extensions:
            continue
        extension = _verify_extension_row(
            conn,
            space,
            row,
            metadata_only=True,
            verified_root=roots.get(row["original_admission_id"]),
            verified_publications=publications,
        )
        protected.add(extension.publication_receipt.published_revision_id)
    for row in conn.execute(
        "SELECT publication_id FROM dungeonmind.knowledge_native_source_publications "
        "WHERE space_id=%s" + suffix,
        (space,),
    ).fetchall():
        receipt = _read_source_publication(conn, space, row["publication_id"])
        if receipt is None:
            raise PersistenceIntegrityError("missing source publication")
        origin = roots.get(receipt.original_admission_id)
        if (
            origin is None
            or canonical_sha256(origin.model_dump(mode="json")) != receipt.original_admission_sha256
        ):
            raise PersistenceIntegrityError("source publication lineage drift")
        if receipt.mode == "new_intervals":
            protected.add(receipt.publication_receipt.published_revision_id)
    return protected


def _check_ownership(conn: Connection[Any], space: str) -> None:
    if conn.execute(
        """
        SELECT 1 FROM dungeonmind.knowledge_operator_source_preparations WHERE space_id=%s
        UNION ALL SELECT 1 FROM dungeonmind.knowledge_operator_source_artifacts WHERE space_id=%s
        UNION ALL SELECT 1 FROM dungeonmind.worlds WHERE world_id=%s LIMIT 1
    """,
        (space, space, space),
    ).fetchone():
        raise DeletionRefused("external_authority")
    # A future cascading FK must never silently widen this operation's scope.
    if conn.execute(
        """
        SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid=c.confrelid
        WHERE t.relnamespace='dungeonmind'::regnamespace AND t.relname=ANY(%s)
        AND c.contype='f' AND c.confdeltype IN ('c','n','d') LIMIT 1
    """,
        (list(_RECORD_SPACE),),
    ).fetchone():
        raise DeletionRefused("unsupported_dependency")


_RECEIPTS = (
    "knowledge_publication_receipts",
    "knowledge_space_provisioning_receipts",
    "knowledge_native_source_extensions",
    "knowledge_native_source_publications",
    "knowledge_prospective_publication_results",
)
_PROTECTED = tuple(
    t
    for t in _SPACE
    if t not in (*_DERIVED, "knowledge_revisions", "knowledge_heads", "knowledge_head_events")
)


def _inventory(
    conn: Connection[Any],
    space: str,
    affected: list[str] | None,
    tables: tuple[str, ...] = _SPACE,
    *,
    exclude_pdf: str | None = None,
) -> tuple[dict[str, int], str, str]:
    # Pin MVCC versions without serializing source bodies or derived binaries.
    # Content identities are bound separately. This includes sources, PDFs,
    # withdrawals, and derived rows that may change without advancing the head.
    inventory = {}
    for table in tables:
        condition = sql.SQL("space_id=%s")
        params: tuple[Any, ...] = (space,)
        if exclude_pdf is not None and table == "knowledge_native_pdf_sources":
            condition += sql.SQL(" AND source_revision_id<>%s")
            params += (exclude_pdf,)
        if affected is not None and table in _DERIVED:
            condition += sql.SQL(" AND revision_id=ANY(%s)")
            params += (affected,)
        row = conn.execute(
            sql.SQL("""
            SELECT count(*) AS n, encode(sha256(convert_to(
                coalesce(string_agg(token, ',' ORDER BY token), ''), 'UTF8')), 'hex') AS digest
            FROM (
                SELECT t.xmin::text || ':' || t.ctid::text AS token
                FROM {}.{} t WHERE {}
            ) versions
        """).format(sql.Identifier(SCHEMA), sql.Identifier(table), condition),
            params,
        ).fetchone()
        if row is None:
            raise PersistenceIntegrityError("missing deletion inventory")
        inventory[table] = row
    protected = {k: v for k, v in inventory.items() if k in _PROTECTED}
    return (
        {k: v["n"] for k, v in inventory.items()},
        canonical_sha256(inventory),
        canonical_sha256(protected),
    )


@dataclass(frozen=True)
class _AbsentWorld:
    preview: Wire
    allocation_key: None = None
    artifact_key: None = None


def _check_retirement(conn: Connection[Any], space: str, *, committed: bool) -> None:
    # Require the 0028 storage boundary even before a first receipt. A bare
    # absence check cannot exclude a creator with a prior snapshot.
    row = conn.execute("""
        SELECT count(*) AS claims, count(*) FILTER (WHERE retired) AS retired,
               (SELECT count(*) FROM pg_trigger
                WHERE tgrelid IN ('dungeonmind.worlds'::regclass,
                                  'dungeonmind.knowledge_spaces'::regclass,
                                  'dungeonmind.knowledge_deletion_receipts'::regclass)
                  AND tgname='space_identity' AND tgenabled IN ('O','A')
                  AND tgfoid='dungeonmind.claim_space_identity()'::regprocedure) AS guards
        FROM dungeonmind.world_identity_claim WHERE space_key=%s
    """, (sha256_text(space),)).fetchone()
    if row is None or row["guards"] != 3:
        raise PersistenceIntegrityError("missing space retirement guard")
    if committed:
        if row["retired"] != 2:
            raise PersistenceIntegrityError("missing World retirement claim")
    elif row["claims"]:
        raise DeletionRefused("unavailable")


def _absent_world(conn: Connection[Any], request: DeletionRequest) -> _AbsentWorld:
    space = request.space_id
    _check_ownership(conn, space)
    _check_retirement(conn, space, committed=False)
    key = sha256_text(space)
    if conn.execute("""
        SELECT 1 FROM dungeonmind.knowledge_deletion_receipts
        WHERE space_key=%s OR receipt->>'space_key'=%s LIMIT 1
    """, (key, key)).fetchone():
        raise DeletionRefused("unavailable")
    rows, state, _ = _inventory(conn, space, None)
    if any(rows.values()):
        raise DeletionRefused("unavailable")
    empty = DeletionCounts.model_validate(dict.fromkeys(DeletionCounts.model_fields, 0))
    preview: Wire = {
        "schema_version": "dm_deletion_preview_v1",
        "request": request.wire(),
        "protected_shared": empty.model_dump(mode="json"),
        "counts": empty.model_dump(mode="json"),
        "state_sha256": state,
    }
    preview["preview_sha256"] = canonical_sha256(preview)
    return _AbsentWorld(preview)


def _plan(
    conn: Connection[Any], request: DeletionRequest, *, lock: bool, host_blockers: dict[str, int]
) -> _Plan | _AbsentWorld:
    if request.absent_provisioning_id is not None:
        return _absent_world(conn, request)
    if request.expected_revision_id is None:
        raise DeletionRefused("unavailable")
    space = request.space_id
    world = request.target_kind == "world"
    pdf = request.target_kind == "pdf_revision"
    # Same lock order as source publication. Never call _lock_space, which
    # can create an absent space. Artifact publishers lock their parent row.
    if lock:
        _lock_native_epoch(conn)
    if not conn.execute(
        """
        SELECT 1 FROM dungeonmind.knowledge_spaces WHERE space_id=%s
    """
        + (" FOR UPDATE" if lock else ""),
        (space,),
    ).fetchone():
        raise DeletionRefused("unavailable")
    head = _read_head(conn, space)
    if head is None or head.head_revision_id != request.expected_revision_id:
        raise DeletionRefused("stale_revision")
    _check_ownership(conn, space)
    record_mode = conn.execute(
        "SELECT 1 FROM dungeonmind.knowledge_revisions "
        "WHERE space_id=%s AND revision_id=%s AND graph_payload IS NULL",
        (space, request.expected_revision_id),
    ).fetchone()
    tables = _SPACE
    removed_versions = 0
    parent: StoredKnowledgeRevision | RecordDeletionParent
    if record_mode:
        from .record_retirement import record_deletion_parent

        parent = record_deletion_parent(conn, request, lock=lock)
        affected = (
            list(parent.impact.world_revisions)
            if world
            else [rid for rid, _ in parent.impact.residuals]
        )
        removed_versions = len(parent.impact.versions)
        tables = _RECORD_SPACE
    else:
        affected = _history(conn, request, lock=lock)
        protected_revisions = _source_proofs(conn, space, lock=lock)
        if not world and not pdf and protected_revisions.intersection(affected):
            raise DeletionRefused("shared_source_proof")
        stored = _read_revision(conn, space, request.expected_revision_id)
        if stored is None:
            raise PersistenceIntegrityError("missing current revision")
        parent = stored
    artifact_key = None
    pdf_size = 0
    if pdf:
        artifact, pdf_size = check_pdf(
            conn, request, lock=lock, host_blockers=host_blockers, record_backed=bool(record_mode)
        )
        artifact_key = sha256_text(artifact)
    graph = parent.graph_payload
    if set(graph) != {"entities", "aliases", "evidence", "assertions"}:
        raise DeletionRefused("unsupported_dependency")
    if isinstance(parent, StoredKnowledgeRevision):
        build_parsed_knowledge_revision(
            parent.revision,
            decoded_content=decode_native_graph_payload(
                graph, graph_schema=parent.revision.graph_schema
            ),
        )
    if not pdf and request.expected_revision_id not in affected:
        raise DeletionRefused("unavailable")
    allocation_key = None
    if world:
        allocations = conn.execute(
            "SELECT allocation_id FROM dungeonmind.knowledge_space_provisioning_receipts "
            "WHERE space_id=%s" + (" FOR UPDATE" if lock else ""),
            (space,),
        ).fetchall()
        if len(allocations) > 1:
            raise PersistenceIntegrityError("ambiguous space allocation")
        if allocations:
            allocation = _read_space_provisioning_receipt(conn, allocations[0]["allocation_id"])
            if allocation is None or allocation.space_id != space:
                raise PersistenceIntegrityError("world allocation identity drift")
            allocation_key = sha256_text(allocation.allocation_id)
    sizes = conn.execute(
        """
        SELECT coalesce(sum(octet_length(body_bytes)),0) AS n
        FROM dungeonmind.knowledge_native_pdf_sources WHERE space_id=%s
    """,
        (space,),
    ).fetchone()
    if sizes is None:
        raise PersistenceIntegrityError("missing PDF inventory")
    pdf_bytes = int(sizes["n"])
    rows, state, protected_digest = _inventory(
        conn, space, None if world or pdf else affected, tables
    )
    if pdf:
        _, protected_digest, _ = _inventory(
            conn, space, None, tables, exclude_pdf=request.target_id
        )
        affected = []
    kept = {} if world else graph if pdf else survivors(graph, request)
    delta = {key: len(graph[key]) - len(kept.get(key, [])) for key in graph}
    if (
        not (world or pdf)
        and delta["entities" if request.target_kind == "entity" else "assertions"] != 1
    ):
        raise DeletionRefused("unavailable")
    receipts = sum(rows[t] for t in _RECEIPTS)
    protected = DeletionCounts(
        **{k: len(kept.get(k, [])) for k in ("entities", "assertions", "aliases", "evidence")},
        revisions=0 if world else rows["knowledge_revisions"] - len(affected),
        native_sources=0 if world else rows["knowledge_native_source_admissions"],
        pdf_bytes=0 if world else pdf_bytes - pdf_size,
        pdf_sources=0 if world else rows["knowledge_native_pdf_sources"] - int(pdf),
        receipts=0 if world else receipts,
        publications=0 if world else rows["knowledge_publication_receipts"],
        affected_rows=0
        if world
        else sum(rows.values()) - 1
        if pdf
        else sum(rows[t] for t in _PROTECTED),
    )
    counts = DeletionCounts(
        receipts=receipts if world else 0,
        publications=rows["knowledge_publication_receipts"] if world else 0,
        **delta,
        revisions=len(affected),
        native_sources=rows["knowledge_native_source_admissions"] if world else 0,
        pdf_sources=rows["knowledge_native_pdf_sources"] if world else int(pdf),
        pdf_bytes=pdf_bytes if world else pdf_size,
        affected_rows=sum(rows.values())
        if world
        else 1
        if pdf
        else len(affected) + removed_versions + sum(rows[t] for t in _DERIVED) + 1,
    )
    preview = {
        "schema_version": "dm_deletion_preview_v1",
        "request": request.wire(),
        "protected_shared": protected.model_dump(mode="json"),
        "counts": counts.model_dump(mode="json"),
        "state_sha256": state,
    }
    preview["preview_sha256"] = canonical_sha256(preview)
    return _Plan(preview, parent, affected, rows, protected_digest, allocation_key, artifact_key)


def _purge(conn: Connection[Any], plan: _Plan, *, world: bool) -> None:
    space = plan.parent.revision.space_id
    record_world = world and not isinstance(plan.parent, StoredKnowledgeRevision)
    tables = _SPACE if world else _DERIVED
    if record_world:
        grant = conn.execute("""
            SELECT 1 FROM pg_proc p
            WHERE p.oid=to_regprocedure('dungeonmind.release_record_world(text)')
              AND p.prosecdef AND p.proowner='dungeonmind_deletion_guard'::regrole
              AND has_function_privilege(current_user,p.oid,'EXECUTE')
        """).fetchone()
        if not grant or plan.rows["knowledge_graph_storage"] != 1:
            raise PersistenceIntegrityError("World release unavailable")
        tables = ("knowledge_record_versions", *_SPACE)
    for table in tables:
        if record_world and table == "knowledge_spaces":
            # All content is gone. The existing space trigger consumes the
            # registration. The deferred trigger also requires the receipt.
            conn.execute("SELECT dungeonmind.release_record_world(%s)", (space,))
        statement = sql.SQL("DELETE FROM {}.{} WHERE space_id=%s").format(
            sql.Identifier(SCHEMA), sql.Identifier(table)
        )
        params: tuple[Any, ...] = (space,)
        if not world:
            statement += sql.SQL(" AND revision_id=ANY(%s)")
            params += (plan.affected,)
        if conn.execute(statement, params).rowcount != plan.rows[table]:
            raise PersistenceIntegrityError("deletion inventory changed during execution")
    if world:
        if any(_inventory(conn, space, None, tuple(plan.rows))[0].values()):
            raise PersistenceIntegrityError("space purge left durable rows")
        conn.execute("""
            UPDATE dungeonmind.knowledge_native_source_authority
            SET epoch=epoch+1 WHERE singleton_id=1
        """)


def _publish_survivors(conn: Connection[Any], request: DeletionRequest, plan: _Plan) -> str:
    if not isinstance(plan.parent, StoredKnowledgeRevision):
        raise PersistenceIntegrityError("snapshot deletion requires a snapshot parent")
    parent = plan.parent.revision
    space = request.space_id
    command = PublishKnowledgeRevisionCommand(
        space_id=space,
        parent_revision_id=parent.revision_id,
        expected_parent_revision_id=parent.revision_id,
        graph_schema=parent.graph_schema,
        graph_payload=survivors(plan.parent.graph_payload, request),
        domain_contract_ref=parent.domain_contract_ref,
        semantic_profile_ref=parent.semantic_profile_ref,
        operation_ids=[f"permanent-delete:{request.operation_id}"],
        created_at=datetime.now(UTC),
    )
    build_parsed_knowledge_revision(
        revision_from_command(command),
        decoded_content=decode_native_graph_payload(
            command.graph_payload, graph_schema=command.graph_schema
        ),
    )
    stored = commit_expected_parent(
        command,
        read_head=lambda: _read_head(conn, space),
        read_revision=lambda rid: _read_revision(conn, space, rid),
        insert_revision=lambda value: _insert_revision(conn, value),
        advance_head=lambda head, event: _advance_head(conn, head, event),
    )
    _purge(conn, plan, world=False)
    for rid in plan.affected:
        kept = survivors(_load_graph(conn, space, rid), request)
        # Headers remain immutable ancestry proofs. The residual data preserves
        # unrelated records but can never be served under the old content ID.
        changed = conn.execute(
            """
            UPDATE dungeonmind.knowledge_revisions
            SET graph_payload=%s, retired_payload_sha256=%s
            WHERE space_id=%s AND revision_id=%s
        """,
            (jsonb(kept), canonical_sha256(kept), space, rid),
        )
        if changed.rowcount != 1:
            raise PersistenceIntegrityError("historical payload retirement failed")
    head = _read_head(conn, space)
    if (
        head is None
        or head.head_revision_id != stored.revision.revision_id
        or _read_revision(conn, space, stored.revision.revision_id) != stored
        or _inventory(conn, space, None, _PROTECTED)[2] != plan.protected_digest
    ):
        raise PersistenceIntegrityError("deletion child verification failed")
    return stored.revision.revision_id


def _lock_operation(conn: Connection[Any], request: DeletionRequest) -> None:
    conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s), 26)", (request.operation_id,))


def _proof(request: DeletionRequest, purge_id: str, digest: str) -> Wire:
    return {
        "schema_version": "dm_deletion_cancellation_v1",
        "operation_id": request.operation_id,
        "purge_id": purge_id,
        "request_sha256": canonical_sha256(request.wire()),
        "preview_sha256": digest,
    }


def _read_receipt(
    conn: Connection[Any],
    request: DeletionRequest,
    preview_sha256: str | None,
    purge_id: str | None = None,
    *,
    expected_keys: tuple[str | None, str | None] | None = None,
) -> Wire | None:
    decision = _decision(conn, request, preview_sha256, purge_id, expected_keys)
    if decision is None:
        return None
    if decision["status"] == "cancelled":
        raise DeletionRefused("cancelled")
    return dict(decision["receipt"])


def _decision_row(conn: Connection[Any], operation_id: str, purge_id: str | None) -> Wire | None:
    # Match both ledgers in one snapshot, including a missing half of a commit.
    rows = conn.execute(
        """
        SELECT r.*, d.operation_id AS decision_id, d.purge_id AS decision_purge,
               d.committed, d.cancellation, d.fingerprint AS seal
        FROM (SELECT * FROM dungeonmind.knowledge_deletion_receipts
              WHERE operation_id=%s OR purge_id=%s) r
        FULL JOIN (SELECT * FROM dungeonmind.deletion_decision
                   WHERE operation_id=%s OR purge_id=%s) d
          ON r.operation_id=d.operation_id AND r.purge_id=d.purge_id
        """,
        (operation_id, purge_id) * 2,
    ).fetchall()
    guard = conn.execute("""
        SELECT count(*) AS enabled FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
        WHERE current_setting('session_replication_role') <> 'replica'
          AND t.tgenabled IN ('O','A') AND t.tgqual IS NULL AND (
            (t.tgrelid='dungeonmind.knowledge_deletion_receipts'::regclass
             AND t.tgname='protect_deletion_receipt' AND t.tgtype=27
             AND t.tgfoid='dungeonmind.protect_deletion_receipt()'::regprocedure)
            OR
            (t.tgrelid='dungeonmind.knowledge_deletion_receipts'::regclass
             AND t.tgname='commit_deletion_decision' AND t.tgtype=5
             AND t.tgfoid='dungeonmind.commit_deletion_decision()'::regprocedure
             AND p.prosecdef AND p.proowner='dungeonmind_deletion_guard'::regrole)
            OR (t.tgrelid='dungeonmind.deletion_decision'::regclass
             AND t.tgname='protect_deletion_decision' AND t.tgtype=27
             AND t.tgfoid='dungeonmind.protect_deletion_receipt()'::regprocedure))
    """).fetchone()
    if not guard or guard["enabled"] != 3:
        raise PersistenceIntegrityError("deletion decision guards unavailable")
    if not rows:
        return None
    if len(rows) != 1:
        raise DeletionRefused("operation_conflict")
    row = rows[0]
    if row["committed"] is None or row["committed"] != (row["operation_id"] is not None):
        raise PersistenceIntegrityError("deletion decision identity drift")
    return row


def _committed_receipt(row: Wire) -> DeletionReceipt:
    record = row["receipt"]
    if (
        not isinstance(record, dict)
        or set(record)
        != {"receipt", "space_key", "target_kind", "target_key", "allocation_key", "artifact_key"}
        or record["allocation_key"] != row["allocation_key"]
        or record["artifact_key"] != row["artifact_key"]
        or canonical_sha256(record) != row["fingerprint"]
    ):
        raise PersistenceIntegrityError("deletion receipt integrity failure")
    if any(record[key] != row[key] for key in ("space_key", "target_kind", "target_key")):
        raise PersistenceIntegrityError("deletion receipt identity drift")
    return DeletionReceipt.model_validate(record["receipt"])


def _decision(
    conn: Connection[Any],
    request: DeletionRequest,
    preview_sha256: str | None,
    purge_id: str | None,
    expected_keys: tuple[str | None, str | None] | None = None,
) -> Wire | None:
    row = _decision_row(conn, request.operation_id, purge_id)
    if row is None:
        return None
    if (
        str(row["decision_id"]) != request.operation_id
        or row["decision_purge"] != purge_id
        or purge_id is None
        or preview_sha256 is None
    ):
        raise DeletionRefused("operation_conflict")
    if not row["committed"]:
        proof = row["cancellation"]
        if not isinstance(proof, dict) or canonical_sha256(proof) != row["seal"]:
            raise PersistenceIntegrityError("cancellation integrity failure")
        if proof != _proof(request, purge_id, preview_sha256):
            raise DeletionRefused("operation_conflict")
        return {"status": "cancelled", "cancellation": proof}
    if expected_keys is not None and (row["allocation_key"], row["artifact_key"]) != expected_keys:
        raise PersistenceIntegrityError("deletion receipt fence drift")
    receipt = _committed_receipt(row)
    if (
        receipt.request_sha256 != canonical_sha256(request.wire())
        or receipt.preview_sha256 != preview_sha256
        or receipt.purge_id != purge_id
    ):
        raise DeletionRefused("operation_conflict")
    if (
        str(row["operation_id"]) != request.operation_id
        or row["purge_id"] != purge_id
        or row.get("checkpoint_parent_revision_id") not in (None, request.expected_revision_id)
        or (
            row.get("pdf_head_revision_id") is not None
            and (
                request.target_kind != "pdf_revision"
                or row["pdf_head_revision_id"] != request.expected_revision_id
                or receipt.result_revision_id != request.expected_revision_id
            )
        )
        or row["target_kind"] != request.target_kind
        or row["space_key"] != sha256_text(request.space_id)
        or row["target_key"] != sha256_text(request.target_id)
    ):
        raise PersistenceIntegrityError("deletion receipt identity drift")
    if request.absent_provisioning_id is not None:
        _check_retirement(conn, request.space_id, committed=True)
    return {"status": "committed", "receipt": receipt.model_dump(mode="json")}


class PostgresDeletionAuthority:
    """Only a trusted host can supply the locked scope and durable local fence."""

    def __init__(self, database: PostgresDatabase, *, guard: Guard) -> None:
        self._database = database
        self._guard = guard

    def preview(self, *, request: Wire) -> Wire:
        intent = DeletionRequest.model_validate(request)
        with self._guard(intent, "preview") as scope:
            blockers = check_scope(intent, DeletionScope.model_validate(scope), "preview", None)
            with self._database.transaction() as conn:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                _read_receipt(conn, intent, None)  # rejects already consumed operations
                return _plan(conn, intent, lock=False, host_blockers=blockers).preview

    def receipt(self, *, request: Wire, purge_id: str, preview_sha256: str) -> Wire | None:
        intent = DeletionRequest.model_validate(request)
        with self._guard(intent, "receipt") as scope:
            check_scope(
                intent, DeletionScope.model_validate(scope), "receipt", preview_sha256, purge_id
            )
            with self._database.transaction() as conn:
                return _read_receipt(conn, intent, preview_sha256, purge_id)

    def decision(self, *, request: Wire, purge_id: str, preview_sha256: str) -> Wire | None:
        intent = DeletionRequest.model_validate(request)
        with self._guard(intent, "decision") as scope:
            check_scope(
                intent, DeletionScope.model_validate(scope), "decision", preview_sha256, purge_id
            )
            with self._database.transaction() as conn:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                return _decision(conn, intent, preview_sha256, purge_id)

    def cancel(self, *, request: Wire, purge_id: str, preview_sha256: str) -> Wire:
        intent = DeletionRequest.model_validate(request)
        with self._guard(intent, "cancel") as scope:
            check_scope(
                intent, DeletionScope.model_validate(scope), "cancel", preview_sha256, purge_id
            )
            with self._database.transaction() as conn:
                _lock_operation(conn, intent)
                existing = _decision(conn, intent, preview_sha256, purge_id)
                if existing is not None:
                    return existing
                proof = _proof(intent, purge_id, preview_sha256)
                conn.execute(
                    """
                    INSERT INTO dungeonmind.deletion_decision
                        (operation_id,purge_id,cancellation,fingerprint)
                    VALUES (%s,%s,%s,%s)
                    """,
                    (intent.operation_id, purge_id, jsonb(proof), canonical_sha256(proof)),
                )
                stored = _decision(conn, intent, preview_sha256, purge_id)
                if stored != {"status": "cancelled", "cancellation": proof}:
                    raise PersistenceIntegrityError("cancellation failed verification")
                return stored

    def confirm(
        self, *, request: Wire, purge_id: str, preview_sha256: str, confirmed: bool
    ) -> Wire:
        if confirmed is not True:
            raise DeletionRefused("confirmation_required")
        intent = DeletionRequest.model_validate(request)
        with self._guard(intent, "confirm") as evidence:
            scope = DeletionScope.model_validate(evidence)
            check_scope(intent, scope, "confirm", preview_sha256, purge_id)
            with self._database.transaction() as conn:
                _lock_operation(conn, intent)
                existing = _read_receipt(conn, intent, preview_sha256, purge_id)
                if existing is not None:
                    return existing
                if scope.mode != "active":
                    raise DeletionRefused("recovery_only")
                plan = _plan(conn, intent, lock=True, host_blockers={})
                if plan.preview["preview_sha256"] != preview_sha256:
                    raise DeletionRefused("stale_preview")
                pending = DeletionReceipt(
                    request_sha256=canonical_sha256(intent.wire()),
                    preview_sha256=preview_sha256,
                    protected_shared=plan.preview["protected_shared"],
                    purge_id=purge_id,
                    counts=plan.preview["counts"],
                    result_revision_id=None,
                )
                record_pdf = False
                checkpoint = None
                result = None
                # For an absent reservation the receipt INSERT alone acquires
                # the permanent claim. Never initialize a space or delete content.
                if isinstance(plan, _Plan):
                    if intent.target_kind == "world":
                        _purge(conn, plan, world=True)
                    elif intent.target_kind == "pdf_revision":
                        record_pdf = not isinstance(plan.parent, StoredKnowledgeRevision)
                        if record_pdf:
                            from .record_purge import require_receipt_guards

                            require_receipt_guards(conn, pdf=True)
                        delete_pdf(conn, intent)
                        result = intent.expected_revision_id
                    elif isinstance(plan.parent, StoredKnowledgeRevision):
                        result = _publish_survivors(conn, intent, plan)
                    else:
                        from .record_purge import publish_checkpoint

                        checkpoint = publish_checkpoint(conn, intent, plan.parent, pending)
                        _purge(conn, plan, world=False)
                        result = checkpoint.revision.revision_id
                receipt = pending.model_copy(update={"result_revision_id": result}).model_dump(
                    mode="json"
                )
                # Bind all delayed-write fences independently of the lookup columns.
                record = {
                    "receipt": receipt,
                    "space_key": sha256_text(intent.space_id),
                    "target_kind": intent.target_kind,
                    "target_key": sha256_text(intent.target_id),
                    "allocation_key": plan.allocation_key,
                    "artifact_key": plan.artifact_key,
                }
                # Older snapshot databases have neither record marker.
                values: Wire = {
                    **record,
                    "operation_id": intent.operation_id,
                    "purge_id": purge_id,
                    "receipt": jsonb(record),
                    "fingerprint": canonical_sha256(record),
                }
                if checkpoint is not None:
                    values["checkpoint_parent_revision_id"] = intent.expected_revision_id
                elif record_pdf:
                    values["pdf_head_revision_id"] = intent.expected_revision_id
                conn.execute(
                    sql.SQL(
                        "INSERT INTO dungeonmind.knowledge_deletion_receipts ({}) VALUES ({})"
                    ).format(
                        sql.SQL(",").join(map(sql.Identifier, values)),
                        sql.SQL(",").join(sql.Placeholder() for _ in values),
                    ),
                    tuple(values.values()),
                )
                stored = _read_receipt(
                    conn,
                    intent,
                    preview_sha256,
                    purge_id,
                    expected_keys=(plan.allocation_key, plan.artifact_key),
                )
                if stored != receipt:
                    raise PersistenceIntegrityError("deletion receipt failed verification")
                if (
                    isinstance(plan, _Plan)
                    and intent.target_kind == "world"
                    and not isinstance(plan.parent, StoredKnowledgeRevision)
                ):
                    _check_retirement(conn, intent.space_id, committed=True)
                    if any(_inventory(conn, intent.space_id, None, _RECORD_SPACE)[0].values()):
                        raise PersistenceIntegrityError("World receipt left durable rows")
                if isinstance(plan, _Plan) and intent.target_kind == "pdf_revision":
                    # Include any effects of the receipt triggers. Use precisely the
                    # same tables as the fenced preview, including record history.
                    remaining = _inventory(conn, intent.space_id, None, tuple(plan.rows))
                    if remaining[1] != plan.protected_digest:
                        raise PersistenceIntegrityError("PDF protected inventory changed")
                if checkpoint is not None and isinstance(plan, _Plan):
                    from .record_purge import verify_purge

                    verify_purge(conn, intent, checkpoint)
                    protected = _inventory(conn, intent.space_id, None, _PROTECTED)[2]
                    if protected != plan.protected_digest:
                        raise PersistenceIntegrityError("record purge protected inventory drift")
                return receipt
