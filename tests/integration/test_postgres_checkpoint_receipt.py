"""Only a separately granted writer can bind a receipt to the current checkpoint."""

from uuid import uuid4

import pytest
from psycopg import errors, sql

from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import (
    _args,
    _fixture_checkpoint,
    _person,
)
from tests.integration.test_postgres_record_conversion import _saved
from tests.integration.test_postgres_record_decision import _insert
from tests.integration.test_postgres_record_export import _export

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def pending(admitted):
    db, _, _ = admitted
    _, person, ids = _person(admitted)
    return db, _args(db, person, "assertion", ids["Scout"])


def _probe_writer(conn, proof, damage, *, checkpoint):
    with conn.transaction(force_rollback=True):
        role = sql.Identifier("deletion_" + uuid4().hex)
        conn.execute(
            sql.SQL("""
                CREATE ROLE {role} NOLOGIN;
                GRANT USAGE ON SCHEMA dungeonmind TO {role};
                GRANT INSERT ON dungeonmind.knowledge_deletion_receipts TO {role};
                GRANT SELECT ON dungeonmind.knowledge_heads,
                    dungeonmind.knowledge_head_events, dungeonmind.knowledge_revisions,
                    dungeonmind.knowledge_graph_storage TO {role};
                GRANT UPDATE(updated_at) ON dungeonmind.knowledge_heads TO {role};
                GRANT UPDATE(retired_payload_sha256) ON dungeonmind.knowledge_revisions TO {role};
                SET LOCAL ROLE {role}
            """).format(role=role)
        )
        with (
            pytest.raises(errors.InsufficientPrivilege, match="checkpoint receipt"),
            conn.transaction(),
        ):
            _insert(conn, proof, damage, checkpoint=checkpoint)
        conn.execute("RESET ROLE")
        conn.execute(
            sql.SQL("""
                GRANT EXECUTE ON FUNCTION dungeonmind.check_checkpoint_receipt() TO {role};
                SET LOCAL ROLE {role}
            """).format(role=role)
        )
        with pytest.raises(errors.RaiseException, match="legacy receipt"), conn.transaction():
            _insert(conn, proof)
        _insert(conn, proof, damage, checkpoint=checkpoint)
        conn.execute("RESET ROLE")
        assert conn.execute(
            "SELECT checkpoint_parent_revision_id AS parent "
            "FROM dungeonmind.knowledge_deletion_receipts WHERE operation_id=%s",
            (proof["operation_id"],),
        ).fetchone() == {"parent": proof["parent"].revision_id}
    _insert(conn, proof, damage, checkpoint=checkpoint)


def test_only_granted_checkpoint_writer_can_save_and_downgrade_refuses_loss(pending, monkeypatch):
    db, args = pending
    stored = _fixture_checkpoint(db, args, write=_probe_writer)
    assert _export(db, stored.revision.revision_id) == stored._payload_json.encode()
    before = _saved(db)
    with db.connect() as conn, pytest.raises(errors.RaiseException, match="checkpoint receipt"):
        _migration(conn, monkeypatch, "0040_record_pdf_receipt")["downgrade"]()
        _migration(conn, monkeypatch, "0039_checkpoint_receipt")["downgrade"]()
    assert _saved(db) == before


@pytest.mark.parametrize("damage", ["child", "parent", "operation", "scope", "event", "residual"])
def test_mismatch_rolls_back_graph_head_and_decision(pending, damage):
    db, args = pending
    before = _saved(db)

    def mismatch(conn, proof, _, *, checkpoint):
        if damage == "parent":
            proof["parent"] = proof["child"]
        if damage == "operation":
            proof["operation_id"] = str(uuid4())
        if damage == "event":
            conn.execute(
                "UPDATE dungeonmind.knowledge_head_events SET occurred_at=now() "
                "WHERE target_revision_id=%s",
                (proof["child"].revision_id,),
            )
        if damage == "residual":
            conn.execute(
                "UPDATE dungeonmind.knowledge_revisions SET retired_payload_sha256=repeat('a',64) "
                "WHERE revision_id=%s",
                (proof["parent"].revision_id,),
            )
        _insert(conn, proof, damage, checkpoint=checkpoint)

    with pytest.raises(PersistenceIntegrityError, match="inconsistent deletion checkpoint"):
        _fixture_checkpoint(db, args, write=mismatch)
    assert _saved(db) == before
    with db.transaction() as conn:
        assert not conn.execute("SELECT FROM dungeonmind.deletion_decision").fetchall()
