"""Exercise Alembic's record-only schema on fresh and converted databases."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

from dungeonmind.application.vnext import create_empty_space
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresDatabase,
    PostgresNativeSourceEvidenceRepository,
)
from dungeonmind.infrastructure.postgres.record_initialization import (
    PostgresRecordGenesisRepository,
)
from dungeonmind.infrastructure.postgres.record_world_copy import copy_record_native_world
from tests.integration.conftest import RECOVERY_SCHEMA
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_migrations import _admin_url, _replace_db
from tests.integration.test_postgres_record_append import isolated, seed
from tests.integration.test_postgres_record_source import _operation
from tests.integration.test_postgres_vnext_deletion import Host
from tests.integration.test_postgres_vnext_native_source_admission import _init
from tests.unit.test_vnext_native_source_admission import NOW

__all__ = ["isolated", "seed"]
pytestmark = pytest.mark.integration
_RECORD_ONLY_SCHEMA = "0057_record_display_projection"


def _migrate(db, *args):
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=Path(__file__).parents[2],
        env={**os.environ, "DUNGEONMIND_DATABASE_URL": db._database_url},
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_record_only(db):
    with db.transaction() as conn:
        assert conn.execute("SELECT version_num FROM dungeonmind.alembic_version").fetchone() == {
            "version_num": _RECORD_ONLY_SCHEMA,
        }
        assert conn.execute(
            """SELECT convalidated FROM pg_constraint
               WHERE conrelid='dungeonmind.knowledge_graph_storage'::regclass
                 AND conname='graph_storage_record_only'"""
        ).fetchone() == {"convalidated": True}
        assert conn.execute(
            """SELECT to_regprocedure('dungeonmind.select_genesis_storage()') IS NULL AS removed"""
        ).fetchone() == {"removed": True}


def test_fresh_install_and_previously_fenced_database_share_the_same_schema(database_url):
    name = "record_only_" + uuid4().hex
    db = PostgresDatabase(_replace_db(database_url, name))
    with psycopg.connect(_admin_url(database_url), autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            result = _migrate(db, "upgrade", "head")
            assert result.returncode == 0, result.stderr
            _assert_record_only(db)
            repo = PostgresRecordGenesisRepository(db)
            domain, profile, receipt = _init(repo)
            result = _migrate(db, "downgrade", RECOVERY_SCHEMA)
            assert result.returncode == 0, result.stderr
            assert _init(repo)[2] == receipt
            with pytest.raises(PersistenceIntegrityError, match="requires new record storage"):
                create_empty_space(
                    repository=repo,
                    allocation_id="fixture:no-record-default",
                    created_at=NOW,
                    domain_contract=domain,
                    semantic_profile=profile,
                )
            assert repo.get_space_provisioning_receipt("fixture:no-record-default") is None

            # Model a host that applied the 0053 operator cutover without
            # advancing its Alembic revision.
            with db.transaction() as conn:
                conn.execute("""
                    ALTER TABLE dungeonmind.knowledge_graph_storage
                        ALTER COLUMN record_backed SET DEFAULT true,
                        ADD CONSTRAINT graph_storage_record_only CHECK (record_backed);
                    DROP TRIGGER select_genesis_storage ON dungeonmind.knowledge_graph_storage;
                    DROP FUNCTION dungeonmind.select_genesis_storage();
                """)
            result = _migrate(db, "upgrade", "head")
            assert result.returncode == 0, result.stderr
            _assert_record_only(db)
            assert _init(repo)[2] == receipt
        finally:
            admin.execute(f'DROP DATABASE "{name}"')


def test_cutover_refuses_snapshot_then_fences_writes_and_preserves_recovery(seed):
    db, root, pins = seed
    repo = PostgresNativeSourceEvidenceRepository(db)
    legacy = create_empty_space(
        repository=repo, allocation_id="fixture:snapshot", created_at=NOW, **pins,
    )
    legacy_id = legacy.publication_receipt.published_revision_id
    legacy_root = repo.get_revision(legacy.space_id, legacy_id)
    assert legacy_root is not None

    refused = _migrate(db, "upgrade", "head")
    assert refused.returncode and "graph_storage_record_only" in refused.stderr
    with db.transaction() as conn:
        assert conn.execute("SELECT version_num FROM dungeonmind.alembic_version").fetchone() == {
            "version_num": RECOVERY_SCHEMA,
        }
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
    result = _migrate(db, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    _assert_record_only(db)

    assert repo.get_revision(legacy.space_id, legacy_id) == legacy_root
    assert repo._read_record_graph(root.space_id, pin) == retained_graph
    assert source.read(db, intent) == receipt
    with pytest.raises(PersistenceIntegrityError, match="native_revision_storage"):
        create_empty_space(repository=repo, allocation_id="fixture:blocked", created_at=NOW, **pins)
    assert repo.get_space_provisioning_receipt("fixture:blocked") is None
    with db.transaction() as conn:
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
