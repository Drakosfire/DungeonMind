"""Bounded maintenance for assertion display projections from existing records."""

import argparse
import os
from collections.abc import Sequence
from dataclasses import dataclass

from dungeonmind.contracts.vnext.domain import Assertion, AssertionV2
from dungeonmind.domain.errors import PersistenceIntegrityError

from ._record_validation import _validate_assertion_row
from .database import PostgresDatabase


@dataclass(frozen=True, slots=True)
class DisplayBackfillBatch:
    inserted: int
    last_selected: str | None


def backfill_display_batch(
    database: PostgresDatabase, *, space: str, limit: int, after: str = ""
) -> DisplayBackfillBatch:
    """Validate and project up to one batch of current assertions in one transaction."""
    if type(space) is not str or not space or space.strip() != space:
        raise ValueError("expected a space ID")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("expected a batch size from 1 to 1000")

    if type(after) is not str:
        raise ValueError("expected an assertion cursor")

    with database.transaction() as conn:
        conn.execute("SET LOCAL lock_timeout='5s'")
        # Lock these immutable intervals against deletion. A concurrent close
        # may still proceed, leaving a valid projection on the historical row.
        rows = conn.execute(
            """
            SELECT record.record_id, record.start_at, record.body
              FROM dungeonmind.knowledge_record_versions AS record
             WHERE record.space_id=%s AND record.kind='assertions' AND record.end_at IS NULL
               AND record.record_id>%s
               AND NOT EXISTS (
                   SELECT FROM dungeonmind.knowledge_assertion_display_versions AS display
                    WHERE display.space_id=record.space_id AND display.record_id=record.record_id
                      AND display.start_at=record.start_at
               )
             ORDER BY record.record_id
             LIMIT %s
             FOR KEY SHARE OF record
            """,
            (space, after, limit),
        ).fetchall()
        if not rows:
            return DisplayBackfillBatch(0, None)

        metadata_v1 = {}
        metadata_v2 = {}
        for row in rows:
            body = row["body"]
            schema = body.get("schema_version") if type(body) is dict else None
            if schema == "dm_assertion_v1":
                assertion = _validate_assertion_row(Assertion, body, metadata_v1)
            elif schema == "dm_assertion_v2":
                assertion = _validate_assertion_row(AssertionV2, body, metadata_v2)
            else:
                raise PersistenceIntegrityError("unsupported assertion display projection source")
            if assertion.assertion_id != row["record_id"]:
                raise PersistenceIntegrityError("assertion display backfill identity drift")

        # Derive from the exact locked source row with the publication's SQL.
        # The unique interval key makes concurrent attempts idempotent.
        inserted = conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_assertion_display_versions
                (space_id, record_id, start_at, projection, literal_text)
            SELECT record.space_id, record.record_id, record.start_at,
                   dungeonmind.build_assertion_display_projection_v1(record.body),
                   CASE WHEN record.body#>>'{value,kind}'='literal'
                         AND jsonb_typeof(record.body#>'{value,value}')='string'
                        THEN record.body#>>'{value,value}' END
              FROM dungeonmind.knowledge_record_versions AS record
              JOIN unnest(%s::text[], %s::bigint[]) AS selected(record_id, start_at)
                USING (record_id, start_at)
             WHERE record.space_id=%s AND record.kind='assertions'
             ORDER BY record.record_id
            ON CONFLICT (space_id, record_id, start_at) DO NOTHING
            """,
            ([row["record_id"] for row in rows], [row["start_at"] for row in rows], space),
        ).rowcount
        return DisplayBackfillBatch(inserted, rows[-1]["record_id"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--space", required=True, help="Core space ID")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--max-batches", type=int, default=1)
    args = parser.parse_args(argv)
    if not 1 <= args.batch_size <= 1000:
        parser.error("--batch-size must be between 1 and 1000")
    if args.max_batches < 1:
        parser.error("--max-batches must be positive")
    database_url = os.environ.get("DUNGEONMIND_DATABASE_URL")
    if not database_url:
        parser.error("DUNGEONMIND_DATABASE_URL is required")
    database = PostgresDatabase(database_url)
    inserted = 0
    cursor = ""
    for _ in range(args.max_batches):
        batch = backfill_display_batch(
            database, space=args.space, limit=args.batch_size, after=cursor,
        )
        inserted += batch.inserted
        if batch.last_selected is None:
            break
        cursor = batch.last_selected
    print(f"Inserted {inserted} assertion display projections")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
