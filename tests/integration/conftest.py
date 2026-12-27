"""PostgreSQL integration fixtures, migrated through withdrawal V2.

These fixtures truncate their database: supply an isolated disposable test DSN.
Skip cleanly when DSN is unset.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

# PostgreSQL adapters require the optional ``postgres`` extra. When it is not
# installed (core CI job, minimal local venvs), skip collecting this directory
# instead of failing at import time.
if importlib.util.find_spec("psycopg") is None:
    collect_ignore_glob = ["*"]

REPO_ROOT = Path(__file__).resolve().parents[2]
# Legacy publication and mixed-history tests build snapshots for isolated recovery.
RECOVERY_SCHEMA = "0053_direct_record_retirement"

TRUNCATE_SQL = """
TRUNCATE TABLE
    dungeonmind.knowledge_deletion_receipts,
    dungeonmind.world_identity_claim,
    dungeonmind.deletion_decision,
    dungeonmind.knowledge_operator_source_attestations,
    dungeonmind.knowledge_operator_source_artifacts,
    dungeonmind.knowledge_operator_source_preparations,
    dungeonmind.source_admission_receipts,
    dungeonmind.knowledge_native_source_withdrawals,
    dungeonmind.knowledge_native_source_spans,
    dungeonmind.knowledge_native_source_admissions,
    dungeonmind.knowledge_head_events,
    dungeonmind.knowledge_heads,
    dungeonmind.knowledge_revisions,
    dungeonmind.knowledge_spaces,
    dungeonmind.semantic_documents,
    dungeonmind.active_embedding_runs,
    dungeonmind.embedding_runs,
    dungeonmind.mind_turns,
    dungeonmind.mind_threads,
    dungeonmind.retrieval_sessions,
    dungeonmind.finalized_review_publications,
    dungeonmind.reviewed_world_initializations,
    dungeonmind.adopted_assertion_withdrawals,
    dungeonmind.existing_world_adoptions,
    dungeonmind.contribution_reviews,
    dungeonmind.identity_decisions,
    dungeonmind.graph_contributions,
    dungeonmind.evidence_refs,
    dungeonmind.source_revisions,
    dungeonmind.source_artifacts,
    dungeonmind.world_graph_head_events,
    dungeonmind.world_graph_heads,
    dungeonmind.graph_revisions,
    dungeonmind.campaigns,
    dungeonmind.worlds
RESTART IDENTITY CASCADE
"""


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: requires a live PostgreSQL+pgvector instance "
        "(opt-in; skipped when DUNGEONMIND_DATABASE_URL is unset)",
    )


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("DUNGEONMIND_DATABASE_URL")
    if not url:
        pytest.skip("DUNGEONMIND_DATABASE_URL unset")
    return url


@pytest.fixture(scope="session")
def migrated_database(database_url: str) -> str:
    _migrate(database_url, "upgrade", RECOVERY_SCHEMA)
    return database_url


def _migrate(database_url: str, *args: str) -> None:
    env = {**os.environ, "DUNGEONMIND_DATABASE_URL": database_url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.fail(
            f"alembic {' '.join(args)} failed:"
            f"\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )


@contextmanager
def record_schema(database):
    """Run record writers with the same schema default as a live host."""
    _migrate(database._database_url, "upgrade", "head")
    try:
        yield
    finally:
        _migrate(database._database_url, "downgrade", RECOVERY_SCHEMA)


@pytest.fixture
def db(migrated_database: str):
    from dungeonmind.infrastructure.postgres import PostgresDatabase

    return PostgresDatabase(migrated_database)


@pytest.fixture
def pg(migrated_database: str) -> Iterator:
    from dungeonmind.infrastructure.postgres import (
        PostgresDatabase,
        PostgresRepositoryBundle,
    )

    database = PostgresDatabase(migrated_database)
    with database.connect() as conn:
        conn.execute(TRUNCATE_SQL)
        conn.commit()

    bundle = PostgresRepositoryBundle(database)
    yield bundle

    with database.connect() as conn:
        conn.execute(TRUNCATE_SQL)
        conn.commit()


@pytest.fixture
def repository_bundle(pg):
    from tests.conformance.repository_contract_cases import RepositoryBundle

    return RepositoryBundle(
        world_graph=pg.world_graph,
        contributions=pg.contributions,
        identity=pg.identity_decisions,
        sources=pg.sources,
        sessions=pg.retrieval_sessions,
        threads=pg.threads,
        runs=pg.embedding_runs,
        documents=pg.semantic_documents,
        search=pg.semantic_search,
    )
