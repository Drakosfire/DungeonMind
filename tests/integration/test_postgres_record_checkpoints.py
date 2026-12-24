"""Only disposable rollback transactions can exercise future header storage."""

import runpy
from pathlib import Path

import pytest
from psycopg import errors

from dungeonmind.infrastructure.postgres.record_import import (
    _read_imported_revision,
    import_record_history,
)
from tests.integration.test_postgres_record_proofs import _header, _plan

pytestmark = pytest.mark.integration


def test_full_digest_header_retains_identity_and_cannot_bypass_fence(pg, monkeypatch):
    repo, _, _, child = _plan(pg)
    db = pg.database
    space = child.space_id
    rid = child.parent_revision_id
    original = repo.get_revision(space, rid)
    import_record_history(db, space_id=space, expected_head_revision_id=rid)
    with db.connect() as conn, conn.transaction(force_rollback=True):
        strip = "UPDATE dungeonmind.knowledge_revisions SET graph_payload=NULL WHERE space_id=%s"
        with pytest.raises(errors.CheckViolation) as blocked, conn.transaction():
            conn.execute(strip, (space,))
        assert blocked.value.diag.constraint_name == "native_record_activation_pending"
        conn.execute(
            "ALTER TABLE dungeonmind.knowledge_revisions "
            "DROP CONSTRAINT native_record_activation_pending"
        )
        assert conn.execute(strip, (space,)).rowcount == 1
        assert _read_imported_revision(conn, space, rid)[0] == original
        for assignment in (
            "graph_payload_sha256=NULL",
            "graph_payload_sha256=repeat('0',64)",
            "revision_payload=revision_payload-'revision_id'",
            "revision_payload=revision_payload-'parent_revision_id'",
            "record_fingerprint='invalid'",
        ):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute("UPDATE dungeonmind.knowledge_revisions SET " + assignment)
        path = Path(__file__).parents[2] / "migrations" / "versions" / "0034_record_checkpoints.py"
        migration = runpy.run_path(str(path))
        monkeypatch.setattr(migration["op"], "execute", conn.execute)
        with (
            pytest.raises(errors.RaiseException, match="record-backed history"),
            conn.transaction(),
        ):
            migration["downgrade"]()
    assert repo.get_revision(space, rid) == original


def test_retired_append_keeps_original_proof_and_refuses_graph_body(pg):
    _, _, _, child = _plan(pg)
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute(
            "ALTER TABLE dungeonmind.knowledge_revisions "
            "DROP CONSTRAINT native_record_activation_pending"
        )
        _header(conn, child)
        row = conn.execute(
            """UPDATE dungeonmind.knowledge_revisions
               SET retired_payload_sha256=repeat('a',64) WHERE revision_id=%s
               RETURNING revision_payload,graph_payload,graph_payload_sha256""",
            (child.revision_id,),
        ).fetchone()
        assert row == dict(
            revision_payload=child.model_dump(mode="json"),
            graph_payload=None,
            graph_payload_sha256=None,
        )
        for assignment in (
            "retired_payload_sha256='bad'",
            "graph_payload='{}'",
            "graph_payload_sha256=repeat('0',64)",
            "revision_payload=revision_payload-'change_sha256'",
        ):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute(
                    "UPDATE dungeonmind.knowledge_revisions SET "
                    + assignment
                    + " WHERE revision_id=%s",
                    (child.revision_id,),
                )
