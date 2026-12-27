"""Exercise the actual owner cutover against a disposable PostgreSQL database."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from psycopg import errors

from dungeonmind.application.vnext import create_empty_space
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_initialization import (
    PostgresRecordGenesisRepository,
)
from dungeonmind.infrastructure.postgres.record_world_copy import copy_record_native_world
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated, seed
from tests.integration.test_postgres_record_source import _operation
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_native_source_admission import NOW

__all__ = ["isolated", "seed"]
pytestmark = pytest.mark.integration
_CUTOVER = Path(__file__).parents[2] / "scripts" / "enforce_record_only_storage.sql"


def _cutover(db):
    with db.connect() as conn:
        conn.autocommit = True
        conn.execute(_CUTOVER.read_text())


def test_cutover_refuses_snapshot_then_fences_writes_and_preserves_recovery(seed):
    db, root, pins = seed
    repo = PostgresNativeSourceEvidenceRepository(db)
    legacy = create_empty_space(
        repository=repo, allocation_id="fixture:snapshot", created_at=NOW, **pins,
    )
    legacy_id = legacy.publication_receipt.published_revision_id
    legacy_root = repo.get_revision(legacy.space_id, legacy_id)
    assert legacy_root is not None

    with pytest.raises(errors.CheckViolation) as refused:
        _cutover(db)
    assert refused.value.diag.constraint_name == "graph_storage_record_only"
    with db.transaction() as conn:
        assert conn.execute(
            """SELECT record_backed FROM dungeonmind.knowledge_graph_storage WHERE space_id=%s""",
            (legacy.space_id,),
        ).fetchone() == {"record_backed": False}
        assert conn.execute(
            """SELECT 1 FROM pg_trigger
               WHERE tgrelid='dungeonmind.knowledge_graph_storage'::regclass
                 AND tgname='select_genesis_storage'"""
        ).fetchone() is not None

    convert_fixture(db, legacy_root.revision)
    source = _operation(root, pins)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    receipt = source.read(db, intent)
    assert receipt is not None
    pin = receipt.publication_receipt.published_revision_id
    retained_graph = repo._read_record_graph(root.space_id, pin)
    _cutover(db)

    assert repo.get_revision(legacy.space_id, legacy_id) == legacy_root
    assert repo._read_record_graph(root.space_id, pin) == retained_graph
    assert source.read(db, intent) == receipt
    with pytest.raises(PersistenceIntegrityError, match="native_revision_storage"):
        create_empty_space(repository=repo, allocation_id="fixture:blocked", created_at=NOW, **pins)
    assert repo.get_space_provisioning_receipt("fixture:blocked") is None
    with db.transaction() as conn:
        assert conn.execute(
            """SELECT convalidated FROM pg_constraint
               WHERE conrelid='dungeonmind.knowledge_graph_storage'::regclass
                 AND conname='graph_storage_record_only'"""
        ).fetchone() == {"convalidated": True}
        assert conn.execute(
            """SELECT 1 FROM pg_trigger
               WHERE tgrelid='dungeonmind.knowledge_graph_storage'::regclass
                 AND tgname='select_genesis_storage'"""
        ).fetchone() is None
        assert conn.execute(
            "SELECT count(*) AS worlds FROM dungeonmind.knowledge_graph_storage"
        ).fetchone() == {"worlds": 2}

    new = create_empty_space(
        repository=PostgresRecordGenesisRepository(db),
        allocation_id="fixture:new-record",
        created_at=NOW,
        **pins,
    )
    with db.transaction() as conn:
        assert conn.execute(
            """SELECT record_backed FROM dungeonmind.knowledge_graph_storage WHERE space_id=%s""",
            (new.space_id,),
        ).fetchone() == {"record_backed": True}

    guest = copy_record_native_world(
        db, operation_id="fixture:guest", source_space_id=root.space_id,
        source_revision_id=pin, created_at=NOW, **pins,
    )
    host = Host(SimpleNamespace(database=db), guest.space_id)
    fence = host.fence(host.api.preview(request=host.request()))
    retired = host.api.confirm(**fence, confirmed=True)
    assert host.api.receipt(**fence) == retired
    assert repo.get_head(guest.space_id) is None
    assert repo._read_record_graph(root.space_id, pin) == retained_graph
