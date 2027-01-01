"""Verify stored, mixed, and fallback Graph reads using real versioned records."""

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import ExcludeByAssertionIdPolicy
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_display,
    record_display_backfill,
    record_neighborhood,
)
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_display import _reader
from tests.integration.test_postgres_record_link_undo import edge
from tests.integration.test_postgres_record_only_storage import _migrate
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "edge", "isolated"]
pytestmark = pytest.mark.integration


def test_backfill_preserves_display_and_checks_withdrawal(admitted, edge, monkeypatch):
    db, _, _ = admitted
    _, source, original, _ = edge
    revision = original().child_revision_id
    read = _reader(db, revision)
    before = read()
    assert before.names and before.relationships
    result = _migrate(db, "upgrade", "0057_record_display_projection")
    assert result.returncode == 0, result.stderr

    normal_execute = Connection.execute
    selected = []

    def observe(conn, query, params=None, **kwargs):
        if "LEFT JOIN dungeonmind.knowledge_assertion_display_versions" in str(query):
            selected.append(str(query))
        return normal_execute(conn, query, params, **kwargs)

    canonical_rows = []
    parse_canonical = record_neighborhood._parse_assertion_rows

    def observe_canonical(rows, *args, **kwargs):
        canonical_rows.append(len(rows))
        return parse_canonical(rows, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", observe)
    monkeypatch.setattr(record_neighborhood, "_parse_assertion_rows", observe_canonical)
    assert read() == before
    first = record_display_backfill.backfill_display_batch(db, space=SPACE, limit=1)
    assert first.inserted == 1 and first.last_selected is not None
    assert read() == before

    rest = record_display_backfill.backfill_display_batch(
        db,
        space=SPACE,
        limit=20,
        after=first.last_selected,
    )
    assert rest.inserted > 0
    empty = record_display_backfill.backfill_display_batch(db, space=SPACE, limit=20)
    assert empty == record_display_backfill.DisplayBackfillBatch(0, None)
    with db.transaction() as conn:
        counts = conn.execute(
            """SELECT count(*) AS rows,
                      count(DISTINCT projection->>'metadata') AS metadata_values
               FROM dungeonmind.knowledge_assertion_display_versions WHERE space_id=%s""",
            (SPACE,),
        ).fetchone()
    assert counts["rows"] > counts["metadata_values"]

    decoded = []
    original_loads = record_display.loads

    def observe_decode(text):
        decoded.append(text)
        return original_loads(text)

    monkeypatch.setattr(record_display, "loads", observe_decode)
    assert read() == before
    assert len(decoded) == counts["metadata_values"]
    assert canonical_rows == [counts["rows"], counts["rows"] - 1, 0]
    assert len(selected) == 3

    ordinary_policy = ExcludeByAssertionIdPolicy("lab.always", frozenset())
    assert read(domain_policy=ordinary_policy) == before
    assert canonical_rows[-1] == counts["rows"]
    assert len(selected) == 3

    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=source.source_artifact_id,
        source_revision_id=source.source_revision_id,
    )
    after = read()
    assert after == read(domain_policy=ordinary_policy)
    assert after.head.revision_id == before.head.revision_id
    assert after.provenance.fingerprint != before.provenance.fingerprint
    assert after.relationships == ()
    assert after.names == before.names
    result = _migrate(db, "downgrade", "0053_direct_record_retirement")
    assert result.returncode == 0, result.stderr


def test_malformed_compact_display_assertion_fails_closed(admitted, edge):
    db, _, _ = admitted
    _, _, original, _ = edge
    read = _reader(db, original().child_revision_id)
    before = read()
    result = _migrate(db, "upgrade", "0057_record_display_projection")
    assert result.returncode == 0, result.stderr

    try:
        batch = record_display_backfill.backfill_display_batch(db, space=SPACE, limit=20)
        assert batch.inserted > 0
        with db.transaction() as conn:
            updated = conn.execute(
                """UPDATE dungeonmind.knowledge_assertion_display_versions
                   SET projection = jsonb_set(
                       projection, '{predicate}', to_jsonb('malformed'::text)
                   )
                   WHERE space_id=%s""",
                (SPACE,),
            )
            assert updated.rowcount == batch.inserted
        with pytest.raises(
            PersistenceIntegrityError, match="malformed assertion display projection"
        ):
            read()
        assert read(domain_policy=ExcludeByAssertionIdPolicy("lab.always", frozenset())) == before
    finally:
        result = _migrate(db, "downgrade", "0053_direct_record_retirement")
        assert result.returncode == 0, result.stderr


def test_backfill_validation_failure_leaves_the_batch_empty(admitted, monkeypatch):
    db, _, _ = admitted
    result = _migrate(db, "upgrade", "0057_record_display_projection")
    assert result.returncode == 0, result.stderr

    def refuse(*_args):
        raise PersistenceIntegrityError("fixture assertion failed validation")

    monkeypatch.setattr(record_display_backfill, "_validate_assertion_row", refuse)
    with pytest.raises(PersistenceIntegrityError, match="failed validation"):
        record_display_backfill.backfill_display_batch(db, space=SPACE, limit=20)
    with db.transaction() as conn:
        remaining = conn.execute(
            "SELECT count(*) AS count FROM dungeonmind.knowledge_assertion_display_versions"
        ).fetchone()
        assert remaining["count"] == 0
