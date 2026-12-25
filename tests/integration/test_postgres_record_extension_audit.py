"""Protect record extensions and original source revisions through withdrawal."""

from uuid import uuid4

import pytest

from dungeonmind.contracts.vnext.deletion import DeletionRequest
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_retirement import record_deletion_parent
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension_view import extended
from tests.integration.test_postgres_record_source_audit import _audit

__all__ = ["extended", "isolated"]
pytestmark = pytest.mark.integration


def _plan(db, space, head):
    request = DeletionRequest(
        operation_id=str(uuid4()),
        owner_subject="owner",
        managed_world_id="test",
        space_id=space,
        catalog_revision=1,
        binding_version=1,
        inventory_sha256="f" * 64,
        expected_revision_id=head,
        target_kind="world",
        target_id=space,
    )
    with db.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return record_deletion_parent(conn, request, lock=False)


def test_protected_extensions_survive_withdrawal(extended):
    db, repo, _, root, legacy, proof = extended
    space = proof.space_id
    head = repo.get_head(space).head_revision_id
    protected = {head, root.publication_receipt.published_revision_id}
    if legacy:
        protected.add(legacy.publication_receipt.published_revision_id)
    assert _audit(db, space) == protected
    assert _audit(db, space, lock=True) == protected
    before = _plan(db, space, head)
    assert protected <= set(before.impact.world_revisions)
    repo.withdraw_native_source(
        space_id=space,
        source_artifact_id=proof.source_artifact_id,
        source_revision_id=proof.source_revision_id,
    )
    assert _audit(db, space) == protected
    assert _plan(db, space, head).graph_payload == before.graph_payload
    assert repo.get_head(space).head_revision_id == head


@pytest.mark.parametrize("damage", ["missing", "fingerprint", "body", "publication", "epoch"])
def test_changed_extension_blocks_the_inventory_and_world_plan(extended, damage):
    db, repo, _, _, _, proof = extended
    space = proof.space_id
    head = repo.get_head(space).head_revision_id
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        if damage == "missing":
            result = conn.execute(
                """DELETE FROM dungeonmind.knowledge_native_source_extensions
                   WHERE space_id=%s AND extension_id=%s""",
                (space, proof.extension_id),
            )
        elif damage == "fingerprint":
            result = conn.execute(
                """UPDATE dungeonmind.knowledge_native_source_extensions SET record_fingerprint=%s
                   WHERE space_id=%s AND extension_id=%s""",
                ("f" * 64, space, proof.extension_id),
            )
        elif damage == "body":
            result = conn.execute(
                """UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes='wrong'
                   WHERE space_id=%s AND admission_id=%s""",
                (space, proof.original_admission_id),
            )
        elif damage == "publication":
            result = conn.execute(
                """UPDATE dungeonmind.knowledge_publication_receipts SET record_fingerprint=%s
                   WHERE space_id=%s AND publication_id=%s""",
                ("f" * 64, space, proof.extension_id),
            )
        else:
            result = conn.execute(
                "UPDATE dungeonmind.knowledge_native_source_authority SET epoch=epoch-1"
            )
        assert result.rowcount == 1
    with pytest.raises(PersistenceIntegrityError):
        _audit(db, space)
    with pytest.raises(PersistenceIntegrityError):
        _plan(db, space, head)
    assert repo.get_head(space).head_revision_id == head
