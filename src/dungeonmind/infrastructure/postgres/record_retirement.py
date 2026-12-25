"""Read-only graph closure for permanent entity and assertion deletion."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.deletion import DeletionRefused, survivors
from ...application.vnext.materialization import decode_native_graph_payload
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.deletion import DeletionRequest
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .record_append import _header, _publication_header
from .record_export import _record_graph, _verify_suffix
from .record_import import _export_import, _read_imported_revision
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
            graph = _export_import(conn, space, step)
        if canonical_sha256(graph) != retired[rid]:
            raise PersistenceIntegrityError("retired record residual drift")
    else:
        header, actual = _header(conn, space, rid)
        if actual != step:
            raise PersistenceIntegrityError("retirement event drift")
        if isinstance(header, RecordRevision):
            if header.migration_origin_ref is not None:
                raise DeletionRefused("external_authority")
            if header.closed:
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
    space = request.space_id
    positions = _lineage(conn, space)
    head_id = positions[-1][1]
    if head_id != request.expected_revision_id:
        raise DeletionRefused("stale_revision")
    protected_revisions = frozenset(_source_proofs(conn, space, lock=lock_sources))
    _check_protected(conn, space, protected_revisions)
    head, _ = _header(conn, space, head_id)
    if isinstance(head, RecordRevision):
        # Verify the entire suffix once. Repeating it per export would be quadratic.
        _verify_suffix(conn, space, head)
    retired = {
        row["revision_id"]: row["retired_payload_sha256"]
        for row in conn.execute(
            """SELECT revision_id, retired_payload_sha256 FROM dungeonmind.knowledge_revisions
               WHERE space_id=%s AND retired_payload_sha256 IS NOT NULL""",
            (space,),
        )
    }
    selected = _matching_versions(conn, request)
    residuals: list[tuple[str, str]] = []
    in_suffix = False
    seen: set[tuple[str, str, int]] = set()
    for step, rid in positions:
        graph, record = _graph_at(conn, space, step, rid, retired)
        if in_suffix and not record:
            raise PersistenceIntegrityError("snapshot after record append")
        in_suffix = record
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
            if rid in protected_revisions:
                raise DeletionRefused("shared_source_proof")
            residuals.append((rid, canonical_sha256(kept)))
    if len(seen) != len(selected):
        raise PersistenceIntegrityError("unaccounted retirement interval")
    return RetirementPlan(
        space, canonical_sha256(request.wire()), tuple(sorted(seen)), tuple(residuals)
    )
