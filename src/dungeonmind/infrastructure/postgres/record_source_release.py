"""Conservative attribution of native-source epoch changes at record release."""

from typing import Any

from psycopg import Connection

from .database import PostgresDatabase
from .record_neighborhood import _read_snapshot

_MAX_RELEASE_EPOCHS = 32
_MAX_BIGINT = (1 << 63) - 1

# Each supported writer advances the singleton and records one receipt in the
# same transaction. Unknown operations and purged receipts leave a gap. Reading
# the counter and receipt rows together keeps the proof on one database snapshot.
_RELEASE_EPOCHS_SQL = """
    WITH bounds AS (
        SELECT %s::bigint AS acquired_epoch, epoch AS current_epoch
        FROM dungeonmind.knowledge_native_source_authority WHERE singleton_id=1
    ),
    bounded AS (
        SELECT acquired_epoch, current_epoch FROM bounds
        WHERE current_epoch > acquired_epoch AND current_epoch - acquired_epoch <= %s
    ),
    changes AS (
        SELECT a.source_authority_epoch AS epoch, a.space_id
        FROM bounded AS b
        JOIN dungeonmind.knowledge_native_source_admissions AS a
          ON a.source_authority_epoch > b.acquired_epoch
         AND a.source_authority_epoch <= b.current_epoch
        WHERE a.schema_version IN ('dm_native_source_admission_receipt_v1',
                                   'dm_native_source_admission_receipt_v2')
          AND a.receipt_payload->>'schema_version' = a.schema_version
          AND a.receipt_payload#>>'{publication_receipt,space_id}' = a.space_id
          AND a.receipt_payload#>>'{publication_receipt,publication_id}' = a.admission_id
          AND a.receipt_payload#>>'{publication_receipt,published_revision_id}'
              = a.published_revision_id
          AND a.receipt_payload->>'source_authority_epoch' = a.source_authority_epoch::text
        UNION ALL
        SELECT e.source_authority_epoch, e.space_id
        FROM bounded AS b
        JOIN dungeonmind.knowledge_native_source_extensions AS e
          ON e.source_authority_epoch > b.acquired_epoch
         AND e.source_authority_epoch <= b.current_epoch
        WHERE e.receipt_payload->>'schema_version'
              = 'dm_native_source_evidence_extension_receipt_v2'
          AND e.receipt_payload->>'space_id' = e.space_id
          AND e.receipt_payload#>>'{publication_receipt,space_id}' = e.space_id
          AND e.receipt_payload#>>'{publication_receipt,publication_id}' = e.extension_id
          AND e.receipt_payload->>'source_revision_id' = e.source_revision_id
          AND e.receipt_payload->>'source_authority_epoch' = e.source_authority_epoch::text
        UNION ALL
        SELECT w.source_authority_epoch, w.space_id
        FROM bounded AS b
        JOIN dungeonmind.knowledge_native_source_withdrawals AS w
          ON w.source_authority_epoch > b.acquired_epoch
         AND w.source_authority_epoch <= b.current_epoch
    )
    SELECT current_epoch = acquired_epoch OR COALESCE(
        (SELECT count(*) = current_epoch - acquired_epoch
                AND count(DISTINCT epoch) = current_epoch - acquired_epoch
                AND bool_and(space_id <> %s)
         FROM changes), false
    ) AS current
    FROM bounds
"""


def record_source_release_is_current(
    database: PostgresDatabase, *, space_id: str, acquired_epoch: int
) -> bool:
    """Prove that the source epoch stayed unchanged for this World.

    Use this at an authorized release boundary after reading from the pinned
    source view. Current host authorization and source proofs still apply.
    Every advanced epoch must have exactly one attributable receipt from
    another World. A missing or conflicting receipt denies the proof.
    """
    if not space_id.strip() or not 0 <= acquired_epoch <= _MAX_BIGINT:
        return False
    with _read_snapshot(database) as conn:
        return _source_epoch_current_on_snapshot(
            conn, space_id=space_id, acquired_epoch=acquired_epoch,
        )


def _source_epoch_current_on_snapshot(
    conn: Connection[Any], *, space_id: str, acquired_epoch: int,
) -> bool:
    """Evaluate the proof for a validated pin on the caller's read snapshot."""
    row = conn.execute(
        _RELEASE_EPOCHS_SQL, (acquired_epoch, _MAX_RELEASE_EPOCHS, space_id),
    ).fetchone()
    return row is not None and row["current"] is True
