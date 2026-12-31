"""Read-only graph and source audit for permanent deletion."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.builder import validate_record_graph
from ...application.vnext.deletion import DeletionRefused, survivors
from ...application.vnext.materialization import decode_native_graph_payload
from ...application.vnext.record_checkpoint import verify_latest_residuals
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.deletion import DeletionRequest
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .record_append import _header, _publication_header
from .record_checkpoint import _checkpoint_candidate, _verify_checkpoint_decision
from .record_import import _read_imported_revision, _record_graph, _v1_graph
from .record_retired_add import _audit_retired_add
from .relational_history import _KEYS, _lineage
from .vnext_deletion import _source_proofs


@dataclass(frozen=True)
class RetirementPlan:
    """Internal impact only. Never grants authority or serves a historical payload."""

    space_id: str
    request_sha256: str
    # One physical row can contribute to many revisions.
    versions: tuple[tuple[str, str, int], ...]
    # A surviving payload is never readable under the retired ID.
    residuals: tuple[tuple[str, str], ...]
    # A World purge removes headers outright, leaving no residual graphs.
    world_revisions: tuple[str, ...] = ()


def _matching_versions(
    conn: Connection[Any], request: DeletionRequest
) -> list[tuple[str, str, int, int | None]]:
    rows = conn.execute(
        """
        SELECT kind, record_id, start_at, end_at
        FROM dungeonmind.knowledge_record_versions
        WHERE space_id=%(space)s AND (
            (%(kind)s='assertion' AND kind='assertions' AND record_id=%(target)s)
            OR (%(kind)s='entity' AND (
                (kind='entities' AND record_id=%(target)s)
                OR (kind='aliases' AND body->>'entity_id'=%(target)s)
                OR (kind='assertions' AND (
                    body->>'subject_entity_id'=%(target)s
                    OR (body#>>'{value,kind}'='entity_ref'
                        AND body#>>'{value,entity_id}'=%(target)s)
                ))
            ))
        ) ORDER BY kind, record_id, start_at
        """,
        {"space": request.space_id, "kind": request.target_kind, "target": request.target_id},
    )
    return [(r["kind"], r["record_id"], r["start_at"], r["end_at"]) for r in rows]


def _graph_at(
    conn: Connection[Any], space: str, step: int, rid: str, retired: dict[str, str]
) -> tuple[dict[str, Any], bool]:
    if rid in retired:
        header, actual = _publication_header(conn, space, rid, retired=True)
        if actual != step:
            raise PersistenceIntegrityError("retired event drift")
        if isinstance(header, RecordRevision):
            _audit_retired_add(conn, header, step)
            graph = _record_graph(conn, header, step)
        else:
            graph = _v1_graph(
                conn, space, rid, step, retired=True, operations=header.operation_ids
            ).payload
        if canonical_sha256(graph) != retired[rid]:
            raise PersistenceIntegrityError("retired record residual drift")
    else:
        header, actual = _header(conn, space, rid)
        if actual != step:
            raise PersistenceIntegrityError("retirement event drift")
        if isinstance(header, RecordRevision):
            if header.migration_origin_ref is not None:
                raise DeletionRefused("external_authority")
            # _check_links and _source_proofs authenticate every intact
            # record change (including both sides of any vocabulary edit).
            if header.closed and header.operation_ids not in (
                ("vocabulary:v1:" + header.command_sha256,),
                ("lifecycle:v1:" + header.command_sha256,),
            ):
                raise DeletionRefused("unsupported_dependency")
            return _record_graph(conn, header, step), True
        stored = _read_imported_revision(conn, space, rid)
        if stored is None:
            raise PersistenceIntegrityError("missing imported retirement parent")
        graph = stored[0].graph_payload
    if header.migration_origin_ref is not None:
        raise DeletionRefused("external_authority")
    decode_native_graph_payload(graph, graph_schema=header.graph_schema)
    return graph, isinstance(header, RecordRevision)


def _check_protected(
    conn: Connection[Any], space: str, protected_revisions: frozenset[str]
) -> None:
    # Independently check the authenticated source inventory for complete
    # coverage so that forgetting one source family cannot permit retirement.
    rows = conn.execute(
        """
        SELECT published_revision_id FROM dungeonmind.knowledge_native_source_admissions
        WHERE space_id=%(space)s
        UNION
        SELECT p.published_revision_id FROM dungeonmind.knowledge_publication_receipts p
        JOIN dungeonmind.knowledge_native_source_extensions e
          ON e.space_id=p.space_id AND e.extension_id=p.publication_id
        WHERE p.space_id=%(space)s
        UNION
        SELECT p.published_revision_id FROM dungeonmind.knowledge_publication_receipts p
        JOIN dungeonmind.knowledge_native_source_publications s USING(space_id, publication_id)
        WHERE p.space_id=%(space)s AND s.mode='new_intervals'
        """,
        {"space": space},
    )
    if {row["published_revision_id"] for row in rows} != protected_revisions:
        raise PersistenceIntegrityError("incomplete retirement source proof inventory")


def _check_links(
    conn: Connection[Any], space: str, positions: list[tuple[int, str]], retired: dict[str, str]
) -> dict[str, bool]:
    """Bind every record block to its predecessor and every checkpoint to a decision.

    The caller verifies the graphs and retired creations first. Source audit
    verifies all retained transitions once, without rewalking each prefix.
    """
    records: dict[str, bool] = {}
    previous: KnowledgeRevision | RecordRevision | None = None
    latest: KnowledgeRevision | None = None
    for step, rid in positions:
        child, actual = _publication_header(conn, space, rid, retired=rid in retired)
        if step != actual:
            raise PersistenceIntegrityError("record history position drift")
        if isinstance(child, RecordRevision):
            if (
                previous is None
                or child.parent_revision_id != previous.revision_id
                or child.graph_schema != previous.graph_schema
                or child.domain_contract_ref != previous.domain_contract_ref
                or child.semantic_profile_ref != previous.semantic_profile_ref
                or child.migration_origin_ref != previous.migration_origin_ref
                or (previous.revision_id in retired and rid not in retired)
            ):
                raise PersistenceIntegrityError("invalid record history link")
            records[rid] = rid in retired
        elif (records or latest is not None) and not _checkpoint_candidate(child.operation_ids):
            # _graph_at already checked the profile receipt and zero interval changes
            # for v1 links after record appends. Also check after a v1-only purge.
            from .record_import import _profile_link

            if previous is None or (previous.revision_id in retired) != (rid in retired):
                raise PersistenceIntegrityError("profile retirement mismatch")
            if not records:
                _profile_link(conn, previous, child, step)
        elif _checkpoint_candidate(child.operation_ids):
            if previous is None or previous.revision_id not in retired:
                raise PersistenceIntegrityError("checkpoint requires a retired parent")
            _verify_checkpoint_decision(conn, previous, child)
            latest = child
        previous = child
    if positions[-1][1] in retired:
        raise PersistenceIntegrityError("retired record history head")
    if latest is not None:
        verify_latest_residuals(latest, retired)
    elif any(records.values()):
        raise PersistenceIntegrityError("missing deletion checkpoint")
    return records


def plan_record_retirement(
    conn: Connection[Any],
    request: DeletionRequest,
    *,
    lock_sources: bool,
) -> RetirementPlan:
    """Compare interval selection with typed closure in one consistent read.

    The caller owns scope, epoch and space locks, and the remaining inventory.
    This computes only the graph portion. Never use a plan as confirmation.
    """
    if request.target_kind not in ("entity", "assertion"):
        raise DeletionRefused("unsupported_target")
    return _audit_impact(conn, request, lock_sources=lock_sources)


def _audit_impact(
    conn: Connection[Any], request: DeletionRequest, *, lock_sources: bool
) -> RetirementPlan:
    # PDF and World removal require the same history audit, but neither
    # rewrites the graph to leave a residual at an affected revision.
    partial = request.target_kind in ("entity", "assertion")
    space = request.space_id
    positions = _lineage(conn, space)
    head_id = positions[-1][1]
    if head_id != request.expected_revision_id:
        raise DeletionRefused("stale_revision")
    retired = {
        row["revision_id"]: row["retired_payload_sha256"]
        for row in conn.execute(
            """SELECT revision_id, retired_payload_sha256 FROM dungeonmind.knowledge_revisions
               WHERE space_id=%s AND retired_payload_sha256 IS NOT NULL""",
            (space,),
        )
    }
    selected = _matching_versions(conn, request) if partial else []
    residuals: list[tuple[str, str]] = []
    seen: set[tuple[str, str, int]] = set()
    for step, rid in positions:
        graph, _ = _graph_at(conn, space, step, rid, retired)
        if not partial:
            continue
        kept = survivors(graph, request)
        expected = {(kind, item[key]) for kind, key in _KEYS.items() for item in graph[kind]} - {
            (kind, item[key]) for kind, key in _KEYS.items() for item in kept[kind]
        }
        active = {
            (kind, key, start)
            for kind, key, start, end in selected
            if start <= step and (end is None or step < end)
        }
        if {(kind, key) for kind, key, _ in active} != expected:
            raise PersistenceIntegrityError("record retirement closure mismatch")
        seen.update(active)
        if rid == head_id:
            kind = "entities" if request.target_kind == "entity" else "assertions"
            if (kind, request.target_id) not in expected:
                raise DeletionRefused("unavailable")
        if active:
            residuals.append((rid, canonical_sha256(kept)))
    records = _check_links(conn, space, positions, retired)
    protected_revisions = frozenset(
        _source_proofs(conn, space, lock=lock_sources, audited_records=records)
    )
    _check_protected(conn, space, protected_revisions)
    if any(rid in protected_revisions for rid, _ in residuals):
        raise DeletionRefused("shared_source_proof")
    if len(seen) != len(selected):
        raise PersistenceIntegrityError("unaccounted retirement interval")
    return RetirementPlan(
        space,
        canonical_sha256(request.wire()),
        tuple(sorted(seen)),
        tuple(residuals),
        tuple(rid for _, rid in positions) if request.target_kind == "world" else (),
    )


@dataclass(frozen=True)
class RecordDeletionParent:
    revision: KnowledgeRevision | RecordRevision
    graph_payload: dict[str, Any]
    impact: RetirementPlan


def record_deletion_parent(
    conn: Connection[Any], request: DeletionRequest, *, lock: bool
) -> RecordDeletionParent:
    """Use after scope, ownership and expected head checks under the normal deletion locks."""
    if (
        request.target_kind not in ("entity", "assertion", "pdf_revision", "world")
        or not request.expected_revision_id
    ):
        raise DeletionRefused("unsupported_target")
    space = request.space_id
    if not conn.execute(
        "SELECT 1 FROM dungeonmind.knowledge_graph_storage WHERE space_id=%s AND record_backed",
        (space,),
    ).fetchone():
        raise PersistenceIntegrityError("missing record storage registration")
    if lock:
        # The space lock excludes new publications and intervals. Hold the
        # existing versions and artifact parents through confirmation too.
        conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_revisions "
            "WHERE space_id=%s ORDER BY revision_id FOR UPDATE",
            (space,),
        )
        conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_record_versions "
            "WHERE space_id=%s ORDER BY kind, record_id, start_at FOR UPDATE",
            (space,),
        )
    impact = _audit_impact(conn, request, lock_sources=lock)
    header, step = _header(conn, space, request.expected_revision_id)
    graph, _ = _graph_at(conn, space, step, header.revision_id, {})
    validate_record_graph(
        header.graph_schema, decode_native_graph_payload(graph, graph_schema=header.graph_schema)
    )
    return RecordDeletionParent(header, graph, impact)
