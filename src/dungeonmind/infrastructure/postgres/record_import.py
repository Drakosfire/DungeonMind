"""Convert one locked snapshot history on an isolated copy. Never serve staged rows."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from heapq import merge
from operator import itemgetter
from typing import Any, cast

from psycopg import Connection
from pydantic import BaseModel

from ...application.vnext.builder import DecodedKnowledgeContent
from ...application.vnext.materialization import (
    _decode_native_graph_rows,
    _NativeGraphRows,
    _normalize_graph_model,
    _RowModel,
    encode_native_graph_payload,
)
from ...application.vnext.publication import _verified_snapshot_command_digest
from ...application.vnext.record_revision import RecordRevision
from ...application.vnext.records import StoredKnowledgeRevision
from ...contracts.vnext.domain import Assertion, AssertionMetadata, AssertionMetadataV2, AssertionV2
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...contracts.vnext.publication import KnowledgePublicationReceipt
from ...domain.canonical import canonical_json, sha256_text
from ...domain.errors import PersistenceIntegrityError
from ._record_validation import _validate_assertion_row
from .database import PostgresDatabase
from .record_append import _publication_header
from .record_checkpoint import _checkpoint_candidate, _verify_checkpoint_decision
from .relational_history import _KEYS, HistoryRehearsal, _lineage, _rehearse
from .vnext_deletion import _load_graph
from .vnext_knowledge import (
    _read_head,
    _read_receipt,
    _read_revision,
    _read_revision_header,
    _reconstruct,
)


def _require_head(conn: Connection[Any], space_id: str, expected: str) -> None:
    head = _read_head(conn, space_id)
    if head is None or head.head_revision_id != expected:
        raise PersistenceIntegrityError("unexpected record import head")


def _check_intervals(conn: Connection[Any], space_id: str) -> None:
    # jsonb equality treats 1 and 1.0 as equal. Compare the textual representation
    # of both jsonb columns from this server, including closed historical versions.
    if conn.execute(
        """
        WITH imported AS (
            SELECT kind, record_id, start_at, end_at, position_override, body::text AS payload
            FROM dungeonmind.knowledge_record_versions WHERE space_id=%s
        ), staged AS (
            SELECT kind, record_id, start_at, end_at, position_override, body::text AS payload
            FROM pg_temp.dm_versions
        )
        SELECT 1 FROM staged s FULL JOIN imported i USING (kind, record_id, start_at)
        WHERE s.payload IS DISTINCT FROM i.payload OR s.end_at IS DISTINCT FROM i.end_at
           OR s.position_override IS DISTINCT FROM i.position_override
        LIMIT 1
        """,
        (space_id,),
    ).fetchone():
        raise PersistenceIntegrityError("stored record intervals differ from rehearsal")


def import_record_history(
    database: PostgresDatabase, *, space_id: str, expected_head_revision_id: str
) -> HistoryRehearsal:
    """Stage one verified history atomically. Repeating the same import checks it in place."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        # No implicit space creation. Deletion and publication take this lock
        # before changing any revisions. The importer never takes the source epoch.
        if not conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_spaces WHERE space_id=%s FOR UPDATE",
            (space_id,),
        ).fetchone():
            raise PersistenceIntegrityError("missing record import space")
        _require_head(conn, space_id, expected_head_revision_id)
        report = _rehearse(conn, space_id)
        if not conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_record_versions WHERE space_id=%s LIMIT 1",
            (space_id,),
        ).fetchone():
            conn.execute(
                """
                INSERT INTO dungeonmind.knowledge_record_versions
                    (space_id, space_key, kind, record_id, start_at, end_at,
                     position_override, body)
                SELECT %s, %s, kind, record_id, start_at, end_at, position_override, body
                FROM pg_temp.dm_versions
                """,
                (space_id, sha256_text(space_id)),
            )
        _check_intervals(conn, space_id)
        _require_head(conn, space_id, expected_head_revision_id)
        return report


_SnapshotModelKey = tuple[str, str, str, int]


def _interval_order(row: dict[str, Any]) -> tuple[str, bool, int, str]:
    position = row["position_override"]
    return row["kind"], position is None, position or 0, row["record_id"]


class _SnapshotGraphRows:
    """Reuse interval bodies, models and their normalized rows in a stable snapshot."""

    def __init__(
        self, conn: Connection[Any], space_id: str, *, target_step: int | None = None,
    ) -> None:
        self._conn = conn
        self._space_id = space_id
        self.target_step = target_step
        self._lineage: list[tuple[int, str]] | None = None
        self._receipts: tuple[int, dict[str, list[dict[str, Any]]]] | None = None
        self._step: int | None = None
        self._active_rows: list[dict[str, Any]] = []
        # PostgreSQL's C collation on kind and record_id sorts UTF-8 bytes,
        # which have the same order as their Python code points.
        self._merge_intervals = conn.info.parameter_status("server_encoding") == "UTF8"
        self._verified_openings: dict[tuple[str, str, int], Any] = {}
        self._verified_steps: set[int] = set()
        self._closing_anchor: int | None = None
        self._verified_closings: dict[tuple[str, str, int], Any] = {}
        self._verified_close_steps: set[int] = set()
        self._models: dict[_SnapshotModelKey, BaseModel] = {}
        self._normalized: dict[int, dict[str, Any]] = {}
        self._normalized_metadata: dict[int, dict[str, Any]] = {}

    def publication_lineage(self) -> list[tuple[int, str]]:
        """Reuse the checked event order across pins in this read snapshot."""
        if self._lineage is None:
            self._lineage = _lineage(self._conn, self._space_id)
        return self._lineage

    def publication_receipts(
        self, step: int, load: Callable[[], dict[str, list[dict[str, Any]]]],
    ) -> dict[str, list[dict[str, Any]]]:
        """Reuse receipt rows within the already loaded prefix of this snapshot."""
        loaded = self._receipts
        if loaded is not None and loaded[0] >= step:
            return loaded[1]
        receipts = load()
        self._receipts = step, receipts
        return receipts

    def remember_openings(
        self, step: int, endpoints: Iterable[dict[str, Any]],
    ) -> None:
        if self.target_step is None:
            return
        # Retain only verified openings still active at the selected pin.
        for row in endpoints:
            if row["opening"] and (row["end_at"] is None or row["end_at"] > self.target_step):
                self._verified_openings[row["kind"], row["record_id"], step] = row["body"]
                self._verified_steps.add(step)

    def remember_anchor_closings(self, anchor: int, endpoints: Iterable[dict[str, Any]]) -> None:
        # The final verified batch can supply old bodies needed by its imported parent.
        self._closing_anchor = anchor
        self._verified_closings.clear()
        self._verified_close_steps.clear()
        for row in endpoints:
            end = row["end_at"]
            if not row["opening"] and end is not None and row["start_at"] <= anchor < end:
                key = row["kind"], row["record_id"], row["start_at"]
                self._verified_closings[key] = row["body"]
                self._verified_close_steps.add(end)

    def rows(self, step: int) -> Iterator[dict[str, Any]]:
        previous = self._step
        if step == previous:
            return iter(self._active_rows)

        retained: Iterable[dict[str, Any]] = ()
        end_range = "(end_at IS NULL OR end_at > %(step)s)"
        opening_delta = ""
        if previous is not None and self._merge_intervals:
            retained = (
                row for row in self._active_rows
                if row["start_at"] <= step and (row["end_at"] is None or row["end_at"] > step)
            )
            # Bound entering rows by the existing opening or closing index.
            if step > previous:
                opening_delta = "AND start_at > %(previous)s"
            else:
                end_range = "end_at > %(step)s AND end_at <= %(previous)s"

        verified_steps = list(self._verified_steps) if step == self.target_step else []
        closing_steps = list(self._verified_close_steps) if step == self._closing_anchor else []
        entering = self._conn.execute(
            f"""
            SELECT kind, record_id, start_at, end_at, position_override,
                   CASE WHEN start_at = ANY(%(verified_steps)s::bigint[])
                              OR end_at = ANY(%(closing_steps)s::bigint[])
                        THEN NULL ELSE body END AS body
            FROM dungeonmind.knowledge_record_versions
            WHERE space_id=%(space)s AND start_at <= %(step)s
                AND {end_range} {opening_delta}
            ORDER BY kind, position_override, record_id
            """,
            {"space": self._space_id, "step": step, "previous": previous,
             "verified_steps": verified_steps, "closing_steps": closing_steps},
        )
        active = list(merge(retained, entering, key=_interval_order))
        for row in active:
            if row["body"] is None:
                key = row["kind"], row["record_id"], row["start_at"]
                try:
                    if step == self.target_step:
                        row["body"] = self._verified_openings[key]
                    else:
                        row["body"] = self._verified_closings[key]
                except KeyError as exc:
                    raise PersistenceIntegrityError("missing record interval body") from exc
        self._step = step
        self._active_rows = active
        if step == self.target_step:
            self._verified_openings.clear()
            self._verified_steps.clear()
        if step == self._closing_anchor:
            self._verified_closings.clear()
            self._verified_close_steps.clear()
            self._closing_anchor = None
        return iter(active)

    def decoded(self, step: int, graph_schema: str) -> _NativeGraphRows:
        payload: dict[str, list[tuple[_SnapshotModelKey, Any]]] = {kind: [] for kind in _KEYS}
        for row in _identity_checked_rows(self.rows(step)):
            kind = row["kind"]
            key = graph_schema, kind, row["record_id"], row["start_at"]
            payload[kind].append((key, row["body"]))

        # Keep the models from the last decoded pin. Reading a raw anchor in
        # between must not discard them. The schema and kind determine the
        # model type, and the interval key identifies the body in this snapshot.
        models: dict[_SnapshotModelKey, BaseModel] = {}
        normalized: dict[int, dict[str, Any]] = {}

        def validate(
            model: type[_RowModel], items: list[tuple[_SnapshotModelKey, Any]],
        ) -> list[_RowModel]:
            result: list[_RowModel] = []
            metadata: dict[str, AssertionMetadata | AssertionMetadataV2] = {}
            for key, body in items:
                previous = self._models.get(key)
                if previous is None:
                    if model is Assertion or model is AssertionV2:
                        value = cast(_RowModel, _validate_assertion_row(model, body, metadata))
                    else:
                        value = model.model_validate(body)
                else:
                    value = cast(_RowModel, previous)
                    model_id = id(value)
                    if model_id in self._normalized:
                        normalized[model_id] = self._normalized[model_id]
                models[key] = value
                result.append(value)
            return result

        result = _decode_native_graph_rows(payload, graph_schema, validate_rows=validate)
        self._models = models
        self._normalized = normalized
        self._normalized_metadata.clear()
        return result

    def normalize(self, model: BaseModel) -> dict[str, Any]:
        # The decoded pin keeps the model alive while its normalized row is
        # cached. Only models reused by exact interval retain their rows.
        model_id = id(model)
        row = self._normalized.get(model_id)
        if row is not None:
            return row
        if isinstance(model, (Assertion, AssertionV2)):
            # The decoded pin owns these shared, validated metadata models.
            # Reuse only their serialized values within this read.
            metadata_id = id(model.metadata)
            metadata = self._normalized_metadata.get(metadata_id)
            if metadata is None:
                row = _normalize_graph_model(model)
                self._normalized_metadata[metadata_id] = row["metadata"]
            else:
                row = model.model_dump(mode="json", exclude={"metadata"})
                row["metadata"] = metadata
        else:
            row = _normalize_graph_model(model)
        self._normalized[model_id] = row
        return row


def _identity_checked_rows(rows: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for row in rows:
        if row["body"][_KEYS[row["kind"]]] != row["record_id"]:
            raise PersistenceIntegrityError("stored record identity mismatch")
        yield row


def _export_import(
    conn: Connection[Any], space_id: str, step: int, *, rows: _SnapshotGraphRows | None = None,
) -> dict[str, list[Any]]:
    graph: dict[str, list[Any]] = {kind: [] for kind in _KEYS}
    active = rows.rows(step) if rows is not None else conn.execute(
        """
        SELECT kind, record_id, body FROM dungeonmind.knowledge_record_versions
        WHERE space_id=%s AND start_at <= %s AND (end_at IS NULL OR end_at > %s)
        ORDER BY kind, position_override, record_id
        """,
        (space_id, step, step),
    )
    for row in _identity_checked_rows(active):
        graph[row["kind"]].append(row["body"])
    return graph


def _record_graph(
    conn: Connection[Any], target: KnowledgeRevision | RecordRevision, step: int,
    *, keep_models: Callable[[DecodedKnowledgeContent], None] | None = None,
    rows: _SnapshotGraphRows | None = None,
) -> dict[str, Any]:
    """Use native order and defaults for a record append or its deletion checkpoint."""
    # An original snapshot may have order overrides or omitted model defaults.
    # Its child follows the same native encoder as a snapshot publication.
    if rows is not None:
        entities, assertions, aliases, evidence = rows.decoded(step, target.graph_schema)
    else:
        entities, assertions, aliases, evidence = _decode_native_graph_rows(
            _export_import(conn, target.space_id, step), target.graph_schema,
        )
    entity_rows = {row.entity_id: row for row in entities}
    assertion_rows = {row.assertion_id: row for row in assertions}
    alias_rows = {row.alias_id: row for row in aliases}
    evidence_rows = {row.evidence_ref_id: row for row in evidence}
    if keep_models is not None:
        keep_models(DecodedKnowledgeContent(
            entities=tuple(entity_rows.values()), assertions=tuple(assertion_rows.values()),
            aliases=tuple(alias_rows.values()), evidence=tuple(evidence_rows.values()),
        ))
    return encode_native_graph_payload(
        entities=entity_rows, assertions=assertion_rows,
        aliases=alias_rows, evidence=evidence_rows,
        _normalize=rows.normalize if rows is not None else _normalize_graph_model,
    )


def _profile_link(
    conn: Connection[Any],
    parent: KnowledgeRevision | RecordRevision,
    child: KnowledgeRevision,
    step: int,
) -> KnowledgePublicationReceipt:
    # A profile change cannot resurrect a retired parent, alter intervals, or
    # serve as a substitute for a deletion checkpoint.
    space = child.space_id
    if (
        child.parent_revision_id != parent.revision_id
        or child.graph_schema != parent.graph_schema
        or child.domain_contract_ref != parent.domain_contract_ref
        or child.migration_origin_ref != parent.migration_origin_ref
        or child.semantic_profile_ref.profile_id != parent.semantic_profile_ref.profile_id
        or child.semantic_profile_ref.profile_revision
        == parent.semantic_profile_ref.profile_revision
        or len(child.operation_ids) != 1
        or conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND (start_at=%s OR end_at=%s) LIMIT 1""",
            (space, step, step),
        ).fetchone()
    ):
        raise PersistenceIntegrityError("invalid record profile transition")
    receipt = _read_receipt(conn, space, child.operation_ids[0])
    if (
        receipt is None
        or receipt.expected_parent_revision_id != parent.revision_id
        or receipt.published_revision_id != child.revision_id
        or receipt.graph_payload_sha256 != child.graph_payload_sha256
    ):
        raise PersistenceIntegrityError("invalid record profile receipt")
    return receipt


@dataclass(frozen=True, slots=True)
class _V1Graph:
    payload: dict[str, Any]
    profile_receipt: KnowledgePublicationReceipt | None = None
    canonical_payload: str | None = None


def _v1_graph(
    conn: Connection[Any], space: str, rid: str, step: int, *, retired: bool, operations: object,
    rows: _SnapshotGraphRows | None = None,
) -> _V1Graph:
    # An imported graph keeps its exact array order even if a later record
    # exists. Later v1 headers require a verified deletion or profile change.
    # Neither an operation name nor a failed fingerprint selects the encoder.
    prior_append = conn.execute(
        """
        SELECT 1 FROM dungeonmind.knowledge_head_events e
        JOIN dungeonmind.knowledge_revisions r
          ON r.space_id=e.space_id AND r.revision_id=e.target_revision_id
        WHERE e.space_id=%s AND e.event_id<%s AND e.event_kind='publish'
          AND r.schema_version='dm_knowledge_revision_v2' LIMIT 1
        """,
        (space, step),
    ).fetchone()
    if prior_append is None and not _checkpoint_candidate(operations):
        return _V1Graph(_export_import(conn, space, step, rows=rows))
    child, actual = _publication_header(conn, space, rid, retired=retired)
    if not isinstance(child, KnowledgeRevision) or not child.parent_revision_id or step != actual:
        raise PersistenceIntegrityError("invalid checkpoint position")
    checkpoint = _checkpoint_candidate(operations)
    parent, previous = _publication_header(
        conn, space, child.parent_revision_id, retired=checkpoint or retired
    )
    if (
        previous >= step
        or conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_head_events
           WHERE space_id=%s AND event_id>%s AND event_id<%s LIMIT 1""",
            (space, previous, step),
        ).fetchone()
    ):
        raise PersistenceIntegrityError("invalid checkpoint parent position")
    if not checkpoint:
        receipt = _profile_link(conn, parent, child, step)
        graph: dict[str, Any] | None = None
        canonical_payload = None
        if rows is not None and not retired:
            # The profile's recorded digest can prove the exact native graph
            # bytes directly. Older interval bodies can still need defaults.
            candidate = _export_import(conn, space, step, rows=rows)
            for kind, records in candidate.items():
                records.sort(key=itemgetter(_KEYS[kind]))
            candidate_json = canonical_json(candidate)
            if sha256_text(candidate_json) == child.graph_payload_sha256:
                graph = candidate
                canonical_payload = candidate_json
        if graph is None:
            graph = _record_graph(conn, child, step, rows=rows)
        if not retired:
            from .record_export import _verify_suffix

            if isinstance(parent, RecordRevision):
                _verify_suffix(conn, space, parent, previous, rows=rows)
            elif (
                parent.graph_payload_sha256 != child.graph_payload_sha256
                or _read_imported_revision(conn, space, parent.revision_id, rows=rows) is None
            ):
                raise PersistenceIntegrityError("record profile parent drift")
            # The caller verifies the command against the reconstructed canonical bytes.
            return _V1Graph(graph, receipt, canonical_payload)
        return _V1Graph(graph)
    _verify_checkpoint_decision(conn, parent, child)
    if prior_append is not None:
        return _V1Graph(_record_graph(conn, child, step, rows=rows))
    return _V1Graph(_export_import(conn, space, step, rows=rows))


def _read_imported_revision(
    conn: Connection[Any], space_id: str, revision_id: str,
    *, keep_rows: Callable[[dict[str, Any]], None] | None = None,
    rows: _SnapshotGraphRows | None = None,
) -> tuple[StoredKnowledgeRevision, int] | None:
    # Resolve only the pinned publication. A missing event for a retained
    # header indicates damage, not an absent revision.
    row = conn.execute(
        """
        SELECT r.space_id, r.revision_id, r.parent_revision_id, r.created_at, r.graph_schema,
               r.graph_payload_sha256, r.schema_version, r.record_fingerprint, r.revision_payload,
               e.event_id, e.event_kind, e.previous_revision_id
        FROM dungeonmind.knowledge_revisions r
        LEFT JOIN dungeonmind.knowledge_head_events e
          ON e.space_id=r.space_id AND e.target_revision_id=r.revision_id
        WHERE r.space_id=%s AND r.revision_id=%s AND r.retired_payload_sha256 IS NULL
        """,
        (space_id, revision_id),
    ).fetchone()
    if row is None:
        return None
    if row["event_kind"] != "publish" or row["previous_revision_id"] != row["parent_revision_id"]:
        raise PersistenceIntegrityError("invalid imported revision event")
    payload = row["revision_payload"]
    selected = _v1_graph(
        conn,
        space_id,
        revision_id,
        row["event_id"],
        retired=False,
        operations=payload.get("operation_ids") if isinstance(payload, dict) else None,
        rows=rows,
    )
    # Preserve original v1 verification, including the full canonical digest
    # and the envelope fingerprint. This is deliberately a full export.
    graph = selected.payload
    stored = _reconstruct(
        {**row, "graph_payload": graph}, canonical_payload=selected.canonical_payload
    )
    profile_receipt = selected.profile_receipt
    if (
        profile_receipt is not None
        and profile_receipt.command_sha256 != _verified_snapshot_command_digest(stored)
    ):
        raise PersistenceIntegrityError("record profile command drift")
    if keep_rows is not None:
        keep_rows(graph)
    return stored, sum(map(len, graph.values()))


def read_imported_revision(
    database: PostgresDatabase, *, space_id: str, revision_id: str
) -> StoredKnowledgeRevision | None:
    """Offline compatibility check for one exact v1 revision without snapshot access."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = _read_imported_revision(conn, space_id, revision_id)
        return None if result is None else result[0]


def verify_record_import(
    database: PostgresDatabase, *, space_id: str, expected_head_revision_id: str
) -> HistoryRehearsal:
    """Reopen the persisted intervals and verify all exports against the pinned original."""
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        _require_head(conn, space_id, expected_head_revision_id)
        positions = _lineage(conn, space_id)
        total = retired = residual_records = 0
        for step, rid in positions:
            original = _read_revision(conn, space_id, rid)
            if original is None:
                if step == positions[-1][0] or not _read_revision_header(
                    conn, space_id, rid, retired_only=True
                ):
                    raise PersistenceIntegrityError("unavailable revision or retired head")
                original_residual = _load_graph(conn, space_id, rid)
                restored = _export_import(conn, space_id, step)
                if canonical_json(restored) != canonical_json(original_residual):
                    raise PersistenceIntegrityError("stored historical residual mismatch")
                residual_records += sum(map(len, restored.values()))
                retired += 1
            else:
                imported = _read_imported_revision(conn, space_id, rid)
                if imported is None or imported[0] != original:
                    raise PersistenceIntegrityError("stored historical canonical export mismatch")
                total += imported[1]
        count = conn.execute(
            "SELECT count(*) AS n FROM dungeonmind.knowledge_record_versions WHERE space_id=%s",
            (space_id,),
        ).fetchone()
        if count is None:
            raise PersistenceIntegrityError("missing stored record count")
        return HistoryRehearsal(
            len(positions) - retired, retired, total, count["n"], residual_records
        )
