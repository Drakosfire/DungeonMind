"""Search index keys preserve Core tokenization, membership and exact term lookup."""

import json

import pytest
from psycopg import sql

from dungeonmind.domain.canonical import sha256_text
from dungeonmind.infrastructure.postgres import record_search_index as search
from dungeonmind.infrastructure.postgres._assertion_rows import _AssertionRowCache
from dungeonmind.infrastructure.postgres._selective_fact_cache import SelectiveFactCache
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_literal import NAME, rows
from tests.integration.test_postgres_record_versions import OTHER, _insert, _position
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["rows"]
pytestmark = pytest.mark.integration


def test_database_matches_python_normalization(pg):
    forms = ["", "İstanbul AİB \u212a", "straße_A.73 — Éos", "Ⅷ a\u0301b 🐉", "long" * 1500]
    forms.extend("a" + c + "b" for c in map(chr, range(1, 0x110000)) if c.lower() != c)
    bodies = [
        dict(predicate=NAME, value=dict(kind="literal", value=v))
        for v in [*forms, 42, True, {}, None]
    ]
    bodies.extend(
        [
            dict(predicate=NAME, value=dict(kind="entity_ref", entity_id="ent:alice")),
            dict(predicate=NAME, value=dict(kind="term_ref", term="lab:term")),
        ]
    )
    with pg.database.transaction() as conn:
        assert (
            conn.execute("SELECT dungeonmind.record_search_policy() AS p").fetchone()["p"]
            == search._POLICY
        )
        keys = conn.execute(
            """SELECT dungeonmind.record_search_keys(%s,v) AS keys
            FROM jsonb_array_elements(%s::jsonb) AS t(v)""",
            (SPACE, json.dumps(bodies)),
        ).fetchall()
        for body, row in zip(bodies, keys, strict=True):
            assert row["keys"] == search._keys(SPACE, search._terms(body)), body


def test_exact_candidates_by_event_and_rebuild(rows, monkeypatch):
    with rows.transaction() as conn:
        move = _migration(conn, monkeypatch, "0048_record_search")
        event = _position(conn)
        first = conn.execute(
            "SELECT min(event_id) AS n FROM dungeonmind.knowledge_head_events WHERE space_id=%s",
            (SPACE,),
        ).fetchone()["n"]
        _insert(
            conn,
            event,
            kind="assertions",
            key="title",
            body=dict(
                assertion_id="title",
                subject_entity_id="s:A",
                predicate=NAME,
                value=dict(kind="term_ref", term="lab:title"),
            ),
        )
        conn.execute("SET CONSTRAINTS ALL IMMEDIATE")

        def ids(query, at=event, space=SPACE):
            candidates, _ = search._search_candidates(conn, space, at, query)
            return sorted(row["record_id"] for row in candidates)

        def verify():
            assert ids("strasse", first) == ["c"]
            assert ids("strasse") == ["b", "e"]
            _, lookup = search._search_candidates(conn, SPACE, event, "strasse")
            assert lookup == {
                "wstrasse": ("b", "e"),
                "p" + NAME: ("b",),
                "p" + NAME.upper(): ("e",),
            }
            assert ids("stra") == ["a"]
            assert ids("new or missing") == ["c"]
            assert ids("lab:title") == ["title"]
            assert ids("title") == []
            assert "title" in ids(NAME) and "e" not in ids(NAME)
            assert ids("strasse", _position(conn, OTHER), OTHER) == ["f"]
            assert ids("42") == ["h"]

        verify()
        move["downgrade"]()
        assert (
            conn.execute(
                "SELECT to_regclass('dungeonmind.native_assertion_search') AS i"
            ).fetchone()["i"]
            is None
        )
        move["upgrade"]()
        verify()
        extra = search._keys(SPACE, {"wstrasse", "wnew"})
        monkeypatch.setattr(search, "_keys", lambda *_: extra)
        assert ids("new") == ["c"]
        monkeypatch.setattr(search, "_POLICY", "different")
        verify()

        cache = _AssertionRowCache(SelectiveFactCache(), (SPACE, "retained"), audience=False)
        load = cache.load

        def matching_rows_only(candidates):
            assert [row["record_id"] for row in candidates] == ["c"]
            load(candidates)

        monkeypatch.setattr(cache, "load", matching_rows_only)
        candidates, _ = search._search_candidates(
            conn, SPACE, event, "new", assertion_cache=cache
        )
        assert [row["record_id"] for row in candidates] == ["c"]


@pytest.mark.parametrize("mode", ["force_generic_plan", "force_custom_plan"])
def test_sparse_historical_search_uses_index(rows, mode):
    with rows.transaction() as conn:
        # A tiny table may legitimately use a scan. Include unrelated current strings.
        conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_record_versions
                (space_id,space_key,kind,record_id,start_at,body)
            SELECT %s,%s,'assertions','k'||n,%s,
                jsonb_build_object('assertion_id','k'||n,'predicate',%s::text,
                    'subject_entity_id','s'||n,
                    'value',jsonb_build_object('kind','literal','value','Other '||n))
            FROM generate_series(1,3000) n
            """,
            (SPACE, sha256_text(SPACE), _position(conn), NAME),
        )
        conn.execute("ANALYZE dungeonmind.knowledge_record_versions")
        conn.execute(sql.SQL("SET LOCAL plan_cache_mode={}").format(sql.Literal(mode)))
        query = (
            search._SEARCH.replace("%(space)s", "$1")
            .replace("%(event)s", "$2")
            .replace("%(keys)s", "$3")
        )
        conn.execute("PREPARE words(text,bigint,bytea[]) AS " + query)
        try:
            plan = conn.execute(
                sql.SQL("EXPLAIN EXECUTE words({}, {}, {})").format(
                    sql.Literal(SPACE),
                    sql.Literal(_position(conn)),
                    sql.Literal(search._keys(SPACE, {"wstrasse"})),
                )
            ).fetchall()
        finally:
            conn.execute("DEALLOCATE words")
        description = "\n".join(row["QUERY PLAN"] for row in plan)
        assert "native_assertion_search" in description, description
        assert "Index Cond:" in description and "&&" in description, description
