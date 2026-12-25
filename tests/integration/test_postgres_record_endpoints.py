"""Current endpoint probes for the record-backed catalogue."""

import pytest
from psycopg import sql

from dungeonmind.domain.canonical import sha256_text
from dungeonmind.infrastructure.postgres.record_neighborhood import (
    _INCIDENT_ASSERTIONS,
    _incident_assertions,
)
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_versions import OTHER, _insert, _position
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

pytestmark = pytest.mark.integration


@pytest.fixture
def rows(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    rid = repo.publish_revision(genesis_command()).revision.revision_id
    repo.publish_revision(genesis_command().model_copy(update={"space_id": OTHER}))
    with pg.database.transaction() as conn:
        first = _position(conn)
    repo.publish_revision(genesis_command(parent_revision_id=rid, expected_parent_revision_id=rid))
    with pg.database.transaction() as conn:
        last = _position(conn)

        def add(key, subject, target, *, old=False, space=SPACE, kind="entity_ref"):
            _insert(
                conn,
                first if old else _position(conn, space),
                last if old else None,
                space=space,
                kind="assertions",
                key=key,
                body=dict(
                    assertion_id=key,
                    subject_entity_id=subject,
                    value=dict(kind=kind, entity_id=target),
                ),
            )

        add("out", "a", "b")
        add("second", "a", "b")
        add("in", "c", "a")
        add("loop", "a", "a")
        add("fact", "a", "unused", kind="literal")
        add("case", "A", "B")
        add("foreign", "a", "b", space=OTHER)
        add("old", "c", "a", old=True)
        add("changed", "a", "b", old=True)
        add("changed", "c", "d")
        add("unrelated", "c", "a", kind="literal")
    return pg.database


def test_current_endpoints_survive_index_removal_and_rebuild(rows, monkeypatch):
    with rows.transaction() as conn:
        move = _migration(conn, monkeypatch, "0042_record_endpoints")

        def hits(space, *ids):
            return sorted(r["record_id"] for r in _incident_assertions(conn, space, frozenset(ids)))

        for change in (lambda: None, move["downgrade"], move["upgrade"]):
            change()
            assert hits(SPACE) == []
            assert hits(SPACE, "a") == ["fact", "in", "loop", "out", "second"]
            assert hits(SPACE, "a", "b") == hits(SPACE, "a")
            assert hits(SPACE, "b") == ["out", "second"]
            assert hits(SPACE, "d") == ["changed"]
            assert hits(OTHER, "a") == ["foreign"]
            assert hits(SPACE, "missing") == []


@pytest.mark.parametrize("generic", [False, True])
def test_sparse_selection_probes_both_directions(rows, generic):
    with rows.transaction() as conn:
        conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_record_versions
                (space_id,space_key,kind,record_id,start_at,body)
            SELECT %s,%s,'assertions','k'||n,%s,
                jsonb_build_object('assertion_id','k'||n,'subject_entity_id','s'||n,
                    'value',jsonb_build_object('kind','entity_ref','entity_id','t'||n))
            FROM generate_series(1,3000) n
        """,
            (SPACE, sha256_text(SPACE), _position(conn)),
        )
        conn.execute("ANALYZE dungeonmind.knowledge_record_versions")
        if generic:
            conn.execute("SET LOCAL plan_cache_mode=force_generic_plan")
            statement = _INCIDENT_ASSERTIONS.replace("%(space)s", "$1").replace("%(ids)s", "$2")
            conn.execute("PREPARE probe(text,text[]) AS " + statement)
            explain = sql.SQL(
                "EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE probe({}, ARRAY['a','b'])"
            ).format(sql.Literal(SPACE))
            result = conn.execute(explain)
            conn.execute("DEALLOCATE probe")
        else:
            result = conn.execute(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + _INCIDENT_ASSERTIONS,
                {"space": SPACE, "ids": ["a", "b"]},
            )
        plan = result.fetchone()["QUERY PLAN"][0]["Plan"]

        def nodes(node):
            yield node
            for child in node.get("Plans", ()):
                yield from nodes(child)

        assert plan["Actual Rows"] == 5
        indexes = {n["Index Name"] for n in nodes(plan) if "Index Name" in n}
        assert indexes == {"native_current_subject", "native_current_target"}, plan
        for node in nodes(plan):
            assert node["Actual Rows"] <= 5 and node.get("Rows Removed by Filter", 0) <= 5, plan
            if "Index Name" in node:
                assert "space_id" in node["Index Cond"] and "body" in node["Index Cond"], plan
