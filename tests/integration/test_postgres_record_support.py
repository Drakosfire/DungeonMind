"""An Undo support check includes hidden claims but excludes closed and foreign rows."""

from functools import partial

import pytest

from dungeonmind.infrastructure.postgres.record_support import _exclusive_record_support
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_versions import OTHER, _insert, _position
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

pytestmark = pytest.mark.integration


@pytest.fixture
def rows(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    first = repo.publish_revision(genesis_command()).revision.revision_id
    repo.publish_revision(genesis_command().model_copy(update={"space_id": OTHER}))
    with pg.database.transaction() as conn:
        before = _position(conn)
    repo.publish_revision(
        genesis_command(parent_revision_id=first, expected_parent_revision_id=first)
    )
    with pg.database.transaction() as conn:
        position = _position(conn)

        def add(kind, key, *, old=False, space=SPACE, **fields):
            field = {
                "assertions": "assertion_id",
                "aliases": "alias_id",
                "entities": "entity_id",
                "evidence": "evidence_ref_id",
            }[kind]
            _insert(
                conn,
                before if old else _position(conn, space),
                position if old else None,
                space=space,
                kind=kind,
                key=key,
                body={field: key, **fields},
            )

        source = dict(source_artifact_id="artifact", source_revision_id="revision")
        claim = dict(metadata={"evidence_ref_ids": ["ref"]})
        add("evidence", "ref", **source)
        add("assertions", "edge", **claim)
        add("evidence", "other", source_artifact_id="other", source_revision_id="revision")
        add("evidence", "earlier", source_artifact_id="artifact", source_revision_id="old")
        add("assertions", "prefix", metadata={"evidence_ref_ids": ["ref2", "REF"]})
        add("evidence", "past", old=True, **source)
        add("aliases", "past", old=True, evidence_ref_ids=["ref"])
        add("evidence", "foreign", space=OTHER, **source)
        add("assertions", "foreign", space=OTHER, **claim)
        check = partial(
            _exclusive_record_support,
            conn,
            space_id=SPACE,
            **source,
            evidence_ref_id="ref",
            assertion_id="edge",
        )
        assert check()
        yield conn, add, check


@pytest.mark.parametrize("kind", ["evidence", "assertions", "entities", "aliases"])
def test_expanded_span_or_additional_support_blocks_undo(rows, kind):
    _, add, check = rows
    if kind == "evidence":
        add(kind, "additional", source_artifact_id="artifact", source_revision_id="revision")
    elif kind == "assertions":
        add(
            kind,
            "additional",
            metadata={"evidence_ref_ids": ["other", "ref"], "visibility": "hidden"},
        )
    else:
        add(kind, "additional", evidence_ref_ids=["other", "ref"])
    assert not check()


def test_support_is_bound_to_all_identities_and_survives_rebuild(rows, monkeypatch):
    conn, _, check = rows
    conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
    migration = _migration(conn, monkeypatch, "0044_record_support")
    for action in ("downgrade", "upgrade"):
        migration[action]()
        indexes = conn.execute("""
            SELECT count(*) AS n FROM pg_index
            WHERE indexrelid IN (to_regclass('dungeonmind.native_current_support'),
                                 to_regclass('dungeonmind.native_current_source'))
              AND indisready AND indisvalid
        """).fetchone()
        assert indexes["n"] == (0 if action == "downgrade" else 2)
        assert check()
        for key in ("source_artifact_id", "source_revision_id", "assertion_id", "evidence_ref_id"):
            assert not check(**{key: "missing"})
        assert not check(space_id=OTHER)
