"""Legacy command verification belongs to conversion, before serving scoped reads."""

import pytest

from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_conversion as transition
from dungeonmind.infrastructure.postgres.record_conversion_audit import audit_record_conversion
from dungeonmind.infrastructure.postgres.record_import import import_record_history
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_import import _pin
from tests.integration.test_postgres_vnext_prospective_publication import _publish
from tests.unit.test_vnext_cas_publication import SPACE, _parsed_parent, genesis_command
from tests.unit.test_vnext_prospective_publication import _assertion, _contribution, _entity

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def staged(copy_db):
    db = copy_db
    repo = PostgresKnowledgeRevisionRepository(db)
    repo.publish_revision(genesis_command())
    saved = _publish(
        repo, _parsed_parent(repo), _contribution([_entity(), _assertion()]), "pub:test"
    )
    pin = _pin(repo)
    import_record_history(db, **pin)
    return db, pin, saved


def _result(db):
    with db.transaction() as conn:
        return conn.execute(
            """SELECT * FROM dungeonmind.knowledge_prospective_publication_results
            WHERE space_id=%s AND publication_id='pub:test'""",
            (SPACE,),
        ).fetchone()


def test_proof_lifetime_and_ddl_reversal(staged, monkeypatch):
    db, pin, saved = staged
    before = _result(db)
    assert before["conversion_sha256"] is None
    baseline = audit_record_conversion(db, **pin)
    transition.convert_record_history(db, **pin)
    proof = _result(db)["conversion_sha256"]
    assert len(proof) == 64 and _result(db) == dict(before, conversion_sha256=proof)
    assert audit_record_conversion(db, **pin).history_sha256 == baseline.history_sha256
    with (
        pytest.raises(PersistenceIntegrityError, match="reverse record conversion"),
        db.transaction() as conn,
    ):
        _migration(conn, monkeypatch, "0049_result_proof")["downgrade"]()
    transition.restore_snapshot_history(db, **pin)
    assert _result(db) == before
    with db.transaction() as conn:
        migration = _migration(conn, monkeypatch, "0049_result_proof")
        migration["downgrade"]()
        migration["upgrade"]()
    assert _result(db) == before
    assert (
        PostgresKnowledgeRevisionRepository(db).get_prospective_publication(SPACE, "pub:test")
        == saved
    )
    transition.convert_record_history(db, **pin)
    assert _result(db)["conversion_sha256"] == proof


def test_wrong_command_even_with_updated_fingerprint(staged):
    db, pin, saved = staged
    receipt = saved.publication_receipt.model_copy(update={"command_sha256": "0" * 64})
    with db.transaction() as conn:
        conn.execute(
            """UPDATE dungeonmind.knowledge_publication_receipts
            SET command_sha256=%s,record_fingerprint=%s
            WHERE space_id=%s AND publication_id='pub:test'""",
            (receipt.command_sha256, canonical_sha256(receipt.model_dump(mode="json")), SPACE),
        )
    with pytest.raises(PersistenceIntegrityError, match="converted publication receipt drift"):
        transition.convert_record_history(db, **pin)
    assert transition.history_storage(db, **pin) == "snapshots"
    assert _result(db)["conversion_sha256"] is None


def test_proof_drift_blocks_audit_and_rollback(staged):
    db, pin, _ = staged
    transition.convert_record_history(db, **pin)
    with db.transaction() as conn:
        conn.execute(
            """UPDATE dungeonmind.knowledge_prospective_publication_results
            SET conversion_sha256=%s WHERE space_id=%s""",
            ("0" * 64, SPACE),
        )
    for action in (audit_record_conversion, transition.restore_snapshot_history):
        with pytest.raises(PersistenceIntegrityError, match="unexpected conversion result proof"):
            action(db, **pin)
    assert transition.history_storage(db, **pin) == "records"


def test_missing_result_changes_history_even_with_original_receipt(staged):
    db, pin, _ = staged
    original = audit_record_conversion(db, **pin)
    transition.convert_record_history(db, **pin)
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM dungeonmind.knowledge_prospective_publication_results WHERE space_id=%s",
            (SPACE,),
        )
    assert audit_record_conversion(db, **pin).history_sha256 != original.history_sha256
