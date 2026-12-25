"""Conversion parity across a pinned snapshot, a record copy and a reversal."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from dungeonmind.application.vnext.publication import publish_governed_materialization
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_conversion as transition
from dungeonmind.infrastructure.postgres.record_conversion_audit import audit_record_conversion
from dungeonmind.infrastructure.postgres.record_import import import_record_history
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import _saved, copy_db
from tests.integration.test_postgres_record_import import _pin, _retired_history
from tests.integration.test_postgres_relational_history import _publish
from tests.unit.test_vnext_cas_publication import SPACE, _materialize_bob, genesis_command

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


def test_residual_history_matches_before_and_after_conversion_and_rollback(copy_db):
    repo, first, second = _retired_history(SimpleNamespace(database=copy_db))
    pin = _pin(repo)
    report = import_record_history(copy_db, **pin)
    original = _saved(copy_db)
    before = audit_record_conversion(copy_db, **pin)
    assert _saved(copy_db) == original
    assert before.storage == "snapshots" and before.history == report
    assert report.retired_revisions == 2
    assert all(value not in repr(before) for value in (SPACE, first, second, "ent:historical"))
    assert transition.convert_record_history(copy_db, **pin) == report
    assert audit_record_conversion(copy_db, **pin) == replace(before, storage="records")
    assert repo.get_revision(SPACE, first) is repo.get_revision(SPACE, second) is None
    assert transition.restore_snapshot_history(copy_db, **pin) == report
    assert audit_record_conversion(copy_db, **pin) == before
    assert _saved(copy_db) == original


def test_history_is_scoped_and_receipt_loss_changes_evidence(pg):
    db = pg.database
    repo = PostgresKnowledgeRevisionRepository(db)
    repo.publish_revision(genesis_command())
    _, _, materialization = _materialize_bob(repo)
    publish_governed_materialization(
        materialization, publication_id="publication:a", repository=repo
    )
    pin = _pin(repo)
    import_record_history(db, **pin)
    before = audit_record_conversion(db, **pin)
    repo.publish_revision(genesis_command().model_copy(update={"space_id": "other"}))
    assert audit_record_conversion(db, **pin) == before
    with pytest.raises(PersistenceIntegrityError, match="unexpected record import head"):
        audit_record_conversion(db, space_id=SPACE, expected_head_revision_id="old")
    with db.transaction() as conn:
        conn.execute(
            """UPDATE dungeonmind.knowledge_publication_receipts
               SET record_fingerprint='bad' WHERE space_id=%s""",
            (SPACE,),
        )
    with pytest.raises(PersistenceIntegrityError, match="receipt fingerprint"):
        audit_record_conversion(db, **pin)
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM dungeonmind.knowledge_publication_receipts WHERE space_id=%s", (SPACE,)
        )
    missing = audit_record_conversion(db, **pin)
    assert missing.history == before.history
    assert missing.history_sha256 != before.history_sha256


def test_old_interval_damage_rejected_even_if_head_is_intact(copy_db):
    repo, _, _ = _retired_history(SimpleNamespace(database=copy_db))
    pin = _pin(repo)
    import_record_history(copy_db, **pin)
    transition.convert_record_history(copy_db, **pin)
    head = repo.get_revision(SPACE, pin["expected_head_revision_id"])
    with copy_db.transaction() as conn:
        assert (
            conn.execute(
                """DELETE FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND record_id='ent:historical' AND end_at IS NOT NULL""",
                (SPACE,),
            ).rowcount
            == 1
        )
    assert repo.get_revision(SPACE, pin["expected_head_revision_id"]) == head
    with pytest.raises(PersistenceIntegrityError, match="residual drift"):
        audit_record_conversion(copy_db, **pin)


def test_same_exports_with_different_interval_layout_change_evidence(pg):
    db = pg.database
    repo = PostgresKnowledgeRevisionRepository(db)
    graph = genesis_command().graph_payload
    _publish(repo, graph)
    _publish(repo, graph)
    pin = _pin(repo)
    import_record_history(db, **pin)
    before = audit_record_conversion(db, **pin)
    with db.transaction() as conn:
        # Moving the only entity from an implicit to an explicit first
        # position leaves the canonical bytes and all counts unchanged.
        assert (
            conn.execute(
                """WITH removed AS (
                    DELETE FROM dungeonmind.knowledge_record_versions
                    WHERE space_id=%s AND kind='entities' RETURNING *
                )
                INSERT INTO dungeonmind.knowledge_record_versions
                    (space_id,space_key,kind,record_id,start_at,end_at,position_override,body)
                SELECT space_id,space_key,kind,record_id,start_at,end_at,0,body FROM removed""",
                (SPACE,),
            ).rowcount
            == 1
        )
    changed = audit_record_conversion(db, **pin)
    assert changed.history == before.history
    assert changed.history_sha256 != before.history_sha256
