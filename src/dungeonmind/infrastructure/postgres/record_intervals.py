"""Find selected passages of one saved document without enumerating World evidence."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.native_source_access import open_admitted_native_text_batch
from ...contracts.vnext.native_source import MAX_NATIVE_TEXT_SPANS
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase, jsonb
from .record_admission import RecordAdmissionSelection, _verify_selection
from .record_assertion import RecordAssertionProjection
from .record_converted_passage import _verified_passage
from .record_head import RecordHead
from .record_neighborhood import _read_snapshot
from .record_passage import _selected_passage
from .vnext_knowledge import _read_head
from .vnext_sources import NativeSourceReadProjection


@dataclass(frozen=True, slots=True)
class RecordInterval:
    start_byte: int
    end_byte: int
    slice_sha256: str
    evidence_ref_id: str
    evidence_role: str


def _matches(
    conn: Connection[Any],
    pin: RecordAdmissionSelection,
    intervals: tuple[tuple[int, int], ...] | None,
) -> dict[str, tuple[int, int]]:
    # Restrict each receipt lookup to this admission and its requested byte pairs.
    # Governed existing-support receipts reuse a proof and create no interval.
    # Only the separately authorized document reader supplies None. One
    # empty JSON object matches every proof in that admission exactly once.
    wanted = jsonb(
        [{}] if intervals is None else [
            {"start_byte": start, "end_byte": end} for start, end in intervals
        ]
    )
    scope = (pin.space_id, pin.admission_id, pin.source_revision_id)
    rows = conn.execute(
        """WITH wanted AS (SELECT value AS pair FROM jsonb_array_elements(%s::jsonb)),
           matches AS (
             SELECT s.proof FROM dungeonmind.knowledge_native_source_spans s
             JOIN wanted ON s.proof @> pair WHERE s.space_id=%s AND s.admission_id=%s
             UNION ALL
             SELECT proof FROM dungeonmind.knowledge_native_source_extensions e
             JOIN wanted ON e.receipt_payload->'proofs' @> jsonb_build_array(pair)
             CROSS JOIN LATERAL jsonb_array_elements(e.receipt_payload->'proofs') p(proof)
             WHERE e.space_id=%s AND e.original_admission_id=%s AND e.source_revision_id=%s
               AND proof @> pair
             UNION ALL
             SELECT proof FROM dungeonmind.knowledge_native_source_publications g
             JOIN wanted ON g.receipt_payload->'proofs' @> jsonb_build_array(pair)
             CROSS JOIN LATERAL jsonb_array_elements(g.receipt_payload->'proofs') p(proof)
             WHERE g.space_id=%s AND g.original_admission_id=%s AND g.source_revision_id=%s
               AND g.mode='new_intervals' AND proof @> pair
           ) SELECT proof FROM matches""",
        (wanted, *scope[:2], *scope, *scope),
    )
    matches = {}
    seen = set()
    for row in rows:
        proof = row["proof"]
        key = proof["evidence_ref_id"]
        pair = proof["start_byte"], proof["end_byte"]
        if key in matches or pair in seen:
            raise PersistenceIntegrityError("ambiguous source interval")
        seen.add(pair)
        matches[key] = pair
    return matches


def read_record_intervals_if_active(
    database: PostgresDatabase,
    *,
    selection: RecordAdmissionSelection,
    intervals: tuple[tuple[int, int], ...],
    authorize: Callable[
        [Connection[Any], RecordAdmissionSelection, tuple[tuple[int, int], ...]], bool
    ],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> tuple[RecordInterval, ...] | None:
    """Return verified existing intervals in request order. Only snapshots delegate.

    The host must authorize this source independently. An absent interval is
    not permission to register one. The writer repeats its own conflict checks.
    """
    if (
        not 0 < len(intervals) <= MAX_NATIVE_TEXT_SPANS
        or any(
            type(start) is not int or type(end) is not int or not 0 <= start < end
            for start, end in intervals
        )
        or len(set(intervals)) != len(intervals)
    ):
        raise ValueError("invalid source intervals")
    pin = selection
    with _read_snapshot(database) as conn:
        if authorize(conn, pin, intervals) is not True:
            raise PermissionError("record interval access denied")
        verified = _verified(conn, pin, intervals, project, source_projection)
        if verified is None:
            return None
        return tuple(verified[pair] for pair in intervals if pair in verified)


def read_record_document_intervals_if_active(
    database: PostgresDatabase,
    *,
    selection: RecordAdmissionSelection,
    authorize: Callable[[Connection[Any], RecordAdmissionSelection], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> tuple[RecordInterval, ...] | None:
    """List the verified passages of one authorized document in byte order.

    A single excerpt grant is insufficient. This read does not register evidence
    or authorize publication. Snapshot storage delegates to the original reader.
    """
    with _read_snapshot(database) as conn:
        if authorize(conn, selection) is not True:
            raise PermissionError("document interval access denied")
        verified = _verified(conn, selection, None, project, source_projection)
        if verified is None:
            return None
        if not any(item.evidence_ref_id == selection.evidence_ref_id for item in verified.values()):
            raise PersistenceIntegrityError("missing selected document evidence")
        return tuple(verified[pair] for pair in sorted(verified))


def _verified(
    conn: Connection[Any],
    pin: RecordAdmissionSelection,
    intervals: tuple[tuple[int, int], ...] | None,
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> dict[tuple[int, int], RecordInterval] | None:
    head = _read_head(conn, pin.space_id)
    if head is None or head.head_revision_id != pin.revision_id:
        raise PermissionError("source selection is no longer current")
    matches = _matches(conn, pin, intervals)
    seed = pin.evidence_ref_id
    result = _selected_passage(
        conn,
        pin.space_id,
        pin.revision_id,
        seed,
        project,
        source_projection,
        related=frozenset(matches),
    )
    if result is None:
        return None
    if _verify_selection(conn, pin) is None:
        _verified_passage(conn, pin)
    access = result[0].access
    keys = tuple(dict.fromkeys((seed, *matches)))
    verified = {}
    for key, item in zip(keys, open_admitted_native_text_batch(access, keys), strict=True):
        if item.status != "available" or (
            item.source_artifact_id,
            item.source_revision_id,
            item.body_sha256,
        ) != (pin.source_artifact_id, pin.source_revision_id, pin.body_sha256):
            raise PermissionError("source interval unavailable")
        if key not in matches:
            continue
        start, end = matches[key]
        if (item.span_start_byte, item.span_end_byte) != (start, end) or not item.span_sha256:
            raise PersistenceIntegrityError("interval differs from verified passage")
        verified[start, end] = RecordInterval(
            start, end, item.span_sha256, key, access.parsed.evidence_by_id[key].evidence_role
        )
    return verified
