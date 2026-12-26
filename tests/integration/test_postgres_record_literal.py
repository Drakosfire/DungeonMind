"""String probes before application admission."""

import pytest
from psycopg import sql

from dungeonmind.domain.canonical import sha256_text
from dungeonmind.infrastructure.postgres import record_literal as literal
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_versions import OTHER, _insert, _position
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

pytestmark = pytest.mark.integration
NAME = "test:label"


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

        def add(key, value, *, old=False, space=SPACE, predicate=NAME, kind="literal"):
            _insert(
                conn,
                first if old else _position(conn, space),
                last if old else None,
                space=space,
                kind="assertions",
                key=key,
                body=dict(
                    assertion_id=key,
                    subject_entity_id="s:" + ("B" if key == "b" else "A"),
                    predicate=predicate,
                    value=dict(kind=kind, value=value),
                ),
            )

        add("a", " Straße\u00a0")
        add("b", "STRASSE")
        add("c", "strasse", old=True)
        add("c", "new")
        add("d", "Strasse", kind="entity_ref")
        add("e", "STRASSE", predicate=NAME.upper())
        add("f", "strasse", space=OTHER)
        add("g", 42)
        add("h", "42")
        add("long", "ß" * 5000)
    return pg.database


def test_python_equivalence(pg):
    forms = ["", "á", "a\u0301", "ΣΣς", "İ", "Å 🐉 \u212a", "x\ty", " A BC "]
    for char in map(chr, range(0x110000)):
        if char != char.casefold():
            forms.append("a" + char + "b")
        if char.isspace():
            forms.append(char + "A" + char)
    with pg.database.transaction() as conn:
        assert (
            conn.execute("SELECT dungeonmind.record_literal_policy() AS p").fetchone()["p"]
            == literal._POLICY
        )
        keys = conn.execute(
            "SELECT dungeonmind.record_literal_key(%s,v) AS key FROM unnest(%s::text[]) v",
            (NAME, forms),
        ).fetchall()
        assert [row["key"] for row in keys] == [
            literal._key(NAME, v.strip().casefold()) for v in forms
        ]


def test_candidates_rebuild_and_policy_mismatch(rows, monkeypatch):
    with rows.transaction() as conn:
        move = _migration(conn, monkeypatch, "0043_record_literal")
        aliases = _migration(conn, monkeypatch, "0050_record_alias")

        def hits(value, space=SPACE):
            return sorted(
                r["record_id"] for r in literal._literal_candidates(conn, space, NAME, value)
            )

        def check():
            assert hits("Straße") == ["a", "b"]
            assert hits("Straße", OTHER) == ["f"]
            assert hits(" strasse") == []
            assert hits("new") == ["c"]
            assert hits("42") == ["h"]
            assert hits("ss" * 5000) == ["long"]

        check()
        # The alias index also depends on record_literal_key.
        aliases["downgrade"]()
        move["downgrade"]()
        assert (
            conn.execute(
                "SELECT to_regclass('dungeonmind.native_current_literal') AS idx"
            ).fetchone()["idx"]
            is None
        )
        move["upgrade"]()
        aliases["upgrade"]()
        assert (
            conn.execute(
                "SELECT to_regclass('dungeonmind.native_current_alias_name') AS idx"
            ).fetchone()["idx"]
            is not None
        )
        check()
        literal_key = literal._key(NAME, "strasse")
        monkeypatch.setattr(literal, "_key", lambda *_: literal_key)
        assert hits("new") == []  # A digest match alone cannot identify the value.
        monkeypatch.setattr(literal, "_POLICY", "other")
        check()


@pytest.mark.parametrize("generic", [False, True])
def test_index_seeks_only_matching_literal(rows, generic):
    with rows.transaction() as conn:
        conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_record_versions
                (space_id,space_key,kind,record_id,start_at,body)
            SELECT %s,%s,'assertions','k'||n,%s,
                jsonb_build_object('assertion_id','k'||n,'predicate',%s::text,
                    'value',jsonb_build_object('kind','literal','value','Other '||n))
            FROM generate_series(1,3000) n
            """,
            (SPACE, sha256_text(SPACE), _position(conn), NAME),
        )
        conn.execute("ANALYZE dungeonmind.knowledge_record_versions")
        key = literal._key(NAME, "strasse")
        if generic:
            conn.execute("SET LOCAL plan_cache_mode=force_generic_plan")
            statement = (
                literal._INDEXED.replace("%(space)s", "$1")
                .replace("%(predicate)s", "$2")
                .replace("%(key)s", "$3")
            )
            conn.execute("PREPARE literal_probe(text,text,bytea) AS " + statement)
            result = conn.execute(
                sql.SQL("EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE literal_probe({},{},{})").format(
                    SPACE, NAME, key
                )
            )
            conn.execute("DEALLOCATE literal_probe")
        else:
            result = conn.execute(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + literal._INDEXED,
                {"space": SPACE, "predicate": NAME, "key": key},
            )
        plan = result.fetchone()["QUERY PLAN"][0]["Plan"]
        assert plan["Actual Rows"] == 2, plan
        seek = plan.get("Plans", [plan])[0]
        assert seek.get("Index Name") == "native_current_literal", plan
        assert "record_literal_key" in seek["Index Cond"] and "space_id" in seek["Index Cond"], plan
        assert seek["Actual Rows"] == 2, plan
        assert plan.get("Rows Removed by Filter", 0) == 0, plan


def test_historical_subject_strings_survive_index_rebuild(rows, monkeypatch):
    with rows.transaction() as conn:
        move = _migration(conn, monkeypatch, "0045_record_string_history")
        first = conn.execute(
            "SELECT min(event_id) AS pos FROM dungeonmind.knowledge_head_events WHERE space_id=%s",
            (SPACE,),
        ).fetchone()["pos"]
        last = _position(conn)

        def hits(event, *ids, space=SPACE):
            candidates = literal._subject_strings_at(conn, space, event, frozenset(ids), NAME)
            return sorted((r["record_id"], r["body"]["value"]["value"]) for r in candidates)

        for action, installed in (
            (lambda: None, True),
            (move["downgrade"], False),
            (move["upgrade"], True),
        ):
            action()
            assert (
                conn.execute(
                    "SELECT to_regclass('dungeonmind.native_string_history') IS NOT NULL AS present"
                ).fetchone()["present"]
                is installed
            )
            assert hits(first, "s:A") == [("c", "strasse")]
            assert hits(last, "s:A", "s:B") == [
                ("a", " Straße\u00a0"),
                ("b", "STRASSE"),
                ("c", "new"),
                ("h", "42"),
                ("long", "ß" * 5000),
            ]
            assert hits(last, "s:B") == [("b", "STRASSE")]
            assert hits(last, "s:b") == hits(last) == []
            assert hits(_position(conn, OTHER), "s:A", space=OTHER) == [("f", "strasse")]


def test_historical_subject_probe_uses_index_with_generic_plan(rows):
    with rows.transaction() as conn:
        # Verify the parameterized access path exists, independent of fixture size.
        conn.execute("SET LOCAL enable_seqscan=off")
        conn.execute("SET LOCAL plan_cache_mode=force_generic_plan")
        statement = (
            literal._SUBJECT_STRINGS.replace("%(space)s", "$1")
            .replace("%(event)s", "$2")
            .replace("%(ids)s", "$3")
            .replace("%(predicate)s", "$4")
        )
        conn.execute("PREPARE labels(text,bigint,text[],text) AS " + statement)
        try:
            plan = conn.execute(
                sql.SQL("EXPLAIN EXECUTE labels({}, {}, ARRAY['s:A','s:B'], {})").format(
                    sql.Literal(SPACE), sql.Literal(_position(conn)), sql.Literal(NAME)
                )
            ).fetchall()
        finally:
            conn.execute("DEALLOCATE labels")
        text = "\n".join(row["QUERY PLAN"] for row in plan)
        assert "native_string_history" in text, text
        conditions = next(line for line in text.splitlines() if "Index Cond:" in line)
        assert all(key in conditions for key in ("subject_entity_id", "space_id", "start_at")), text
