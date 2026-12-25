"""Word nomination must preserve the uncapped Python match set."""

import pytest
from psycopg import sql

from dungeonmind.domain.canonical import sha256_text
from dungeonmind.infrastructure.postgres import record_literal as literal
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_literal import NAME, rows
from tests.integration.test_postgres_record_versions import OTHER, _insert, _position
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["rows"]
pytestmark = pytest.mark.integration


def test_python_words_match_database(pg):
    cases = [
        "",
        "    ",
        "…↑🦉🙂?",
        "Æsir—Éowyn in São Paulo",
        "FOO_4.2",
        "İstanbul Μάϊος ς \u03c3 Σ a\u0301 中文 Ⅷ ٣ ²",
        "O\u2019Brian ——— Smith-Jones",
        "a!?b\t_c_d._ 🏰 a a",
        "The Straße",
        "word" * 1200,
    ]
    # Exercise every case-fold expansion and whitespace boundary.
    chars = [c for c in map(chr, range(1, 0x110000)) if c.casefold() != c or c.isspace()]
    cases += ["a" + c + "b" for c in chars]
    with pg.database.transaction() as conn:
        policy = conn.execute("SELECT dungeonmind.record_word_policy() AS p").fetchone()["p"]
        assert policy == literal._WORD_POLICY
        actual = conn.execute(
            "SELECT dungeonmind.record_word_keys(%s,%s,v) AS keys FROM unnest(%s::text[]) v",
            (SPACE, NAME, cases),
        ).fetchall()
        for case, row in zip(cases, actual, strict=True):
            assert row["keys"] == literal._word_keys(SPACE, NAME, literal._words(case)), case


def test_current_word_overlap_rebuild_and_policy_drift(rows, monkeypatch):
    with rows.transaction() as conn:
        move = _migration(conn, monkeypatch, "0046_record_words")
        for key, text in (("first", "Écho One"), ("second", "Écho Two"), ("third", "Two—Lake")):
            _insert(
                conn,
                _position(conn),
                kind="assertions",
                key=key,
                body=dict(
                    assertion_id=key,
                    subject_entity_id=key,
                    predicate=NAME,
                    value=dict(kind="literal", value=text),
                ),
            )
        conn.execute("SET CONSTRAINTS ALL IMMEDIATE")

        def hits(message, space=SPACE):
            return sorted(
                r["record_id"] for r in literal._word_candidates(conn, space, NAME, message)
            )

        def check():
            assert hits("who lives in STRASSE?") == ["a", "b"]
            assert hits("straße", OTHER) == ["f"]
            assert hits("Who visited ÉCHO?") == ["first", "second"]
            assert hits("Écho two") == ["first", "second", "third"]
            assert hits("—") == ["third"]
            assert hits("42") == ["h"]
            assert hits("   ") == hits("strass") == []
            assert hits("new") == ["c"]

        check()
        move["downgrade"]()
        assert (
            conn.execute(
                "SELECT to_regclass('dungeonmind.native_current_words') AS idx"
            ).fetchone()["idx"]
            is None
        )
        move["upgrade"]()
        check()
        # An index hit alone cannot authorize or even establish a spelling.
        extra = literal._word_keys(SPACE, NAME, {"strasse", "new"})
        monkeypatch.setattr(literal, "_word_keys", lambda *_: extra)
        assert hits("new") == ["c"]
        monkeypatch.setattr(literal, "_WORD_POLICY", "newer")
        check()


@pytest.mark.parametrize("mode", ["force_generic_plan", "force_custom_plan"])
def test_sparse_overlap_probes_by_word(rows, mode):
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
            literal._WORD_INDEX.replace("%(space)s", "$1")
            .replace("%(predicate)s", "$2")
            .replace("%(keys)s", "$3")
        )
        conn.execute("PREPARE words(text,text,bytea[]) AS " + query)
        try:
            plan = conn.execute(
                sql.SQL("EXPLAIN EXECUTE words({}, {}, {})").format(
                    sql.Literal(SPACE),
                    sql.Literal(NAME),
                    sql.Literal(literal._word_keys(SPACE, NAME, {"strasse"})),
                )
            ).fetchall()
        finally:
            conn.execute("DEALLOCATE words")
        description = "\n".join(row["QUERY PLAN"] for row in plan)
        assert "native_current_words" in description, description
        assert "Index Cond:" in description and "&&" in description, description
