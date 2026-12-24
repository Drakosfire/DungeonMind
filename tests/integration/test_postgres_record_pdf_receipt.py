"""Database routing for deletion of PDF bytes without a graph mutation."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg import errors, sql
from psycopg.types.json import Jsonb

from dungeonmind.domain.canonical import canonical_sha256, sha256_text
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import _saved, copy_db
from tests.integration.test_postgres_record_deletion_role import _service
from tests.integration.test_postgres_record_pdf_inventory import _convert_head
from tests.integration.test_postgres_vnext_pdf_deletion import _child, _pdf
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def candidate(copy_db):
    repo, _, _, _, revision = _pdf(SimpleNamespace(database=copy_db))
    command = _child(repo, [])
    command.graph_payload["entities"] = [{"entity_id": "entity:survivor"}]
    head = repo.publish_revision(command).revision.revision_id
    _convert_head(copy_db, repo)
    return copy_db, head, revision


def _insert(conn, head, revision, *, marked=True, result=None, changes=None):
    purge = "purge:" + "a" * 64
    record = dict(
        space_key=sha256_text(SPACE),
        target_kind="pdf_revision",
        target_key=sha256_text(revision.source_revision_id),
        artifact_key=sha256_text(revision.source_artifact_id),
        allocation_key=None,
        receipt=dict(purge_id=purge, result_revision_id=result or head),
    )
    record.update(changes or {})
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_deletion_receipts
            (operation_id,purge_id,space_key,target_kind,target_key,artifact_key,receipt,
             fingerprint,pdf_head_revision_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            uuid4(),
            purge,
            record["space_key"],
            record["target_kind"],
            record["target_key"],
            record["artifact_key"],
            Jsonb(record),
            canonical_sha256(record),
            head if marked else None,
        ),
    )


def test_pdf_receipt_needs_an_exact_head_and_both_target_identities_absent(candidate):
    db, head, revision = candidate
    before = _saved(db)
    with db.transaction() as conn:
        for change in ({"target_key": "a" * 64}, {"artifact_key": "b" * 64}):
            with pytest.raises(errors.RaiseException, match="still present"), conn.transaction():
                _insert(conn, head, revision, changes=change)
        with pytest.raises(errors.RaiseException, match="legacy receipt"), conn.transaction():
            _insert(conn, head, revision, marked=False)
        with pytest.raises(errors.RaiseException, match="receipt head"), conn.transaction():
            _insert(conn, head, revision, changes={"space_key": sha256_text("wrong")})
        with pytest.raises(errors.RaiseException, match="receipt head"), conn.transaction():
            _insert(conn, "rev:" + "0" * 32, revision)
        for change in (
            {"target_kind": "world"},
            {"artifact_key": None},
        ):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                _insert(conn, head, revision, changes=change)
        with pytest.raises(errors.CheckViolation), conn.transaction():
            _insert(conn, head, revision, result="rev:" + "0" * 32)
        assert not conn.execute("SELECT FROM dungeonmind.deletion_decision").fetchall()
    assert _saved(db) == before


def test_pdf_receipt_needs_both_grants_and_prevents_loss_on_downgrade(candidate, monkeypatch):
    db, head, revision = candidate
    before = _saved(db)
    with _service(db) as (_, role), db.transaction() as conn:
        conn.execute("DELETE FROM dungeonmind.knowledge_native_pdf_sources")
        for grant in (
            "EXECUTE ON FUNCTION dungeonmind.check_record_pdf_receipt()",
            "DELETE ON dungeonmind.knowledge_native_pdf_sources",
        ):
            conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
            with (
                pytest.raises(errors.InsufficientPrivilege, match="PDF receipt"),
                conn.transaction(),
            ):
                _insert(conn, head, revision)
            conn.execute("RESET ROLE")
            conn.execute(sql.SQL("GRANT {} TO {}").format(sql.SQL(grant), role))
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
        _insert(conn, head, revision)
        conn.execute("RESET ROLE")
        conn.execute(
            sql.SQL(
                "REVOKE EXECUTE ON FUNCTION dungeonmind.check_record_pdf_receipt() FROM {}"
            ).format(role)
        )
        assert conn.execute("SELECT committed FROM dungeonmind.deletion_decision").fetchall() == [
            {"committed": True}
        ]
    with db.connect() as conn, pytest.raises(errors.RaiseException, match="PDF receipt history"):
        _migration(conn, monkeypatch, "0040_record_pdf_receipt")["downgrade"]()
    after = _saved(db)
    assert len(after[5]) == 1
    assert after[:5] + after[6:] == before[:5] + before[6:]
    assert after[-1]


@pytest.mark.parametrize("guard", ["discard_record_import", "check_checkpoint_receipt"])
def test_reinstall_rejects_disabled_receipt_routes(candidate, monkeypatch, guard):
    db, _, _ = candidate
    with db.connect() as conn, conn.transaction(force_rollback=True):
        migration = _migration(conn, monkeypatch, "0040_record_pdf_receipt")
        migration["downgrade"]()
        conn.execute(
            sql.SQL(
                "ALTER TABLE dungeonmind.knowledge_deletion_receipts DISABLE TRIGGER {}"
            ).format(sql.Identifier(guard))
        )
        with pytest.raises(errors.RaiseException, match="unsafe"), conn.transaction():
            migration["upgrade"]()
