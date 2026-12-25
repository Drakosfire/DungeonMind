"""A pin selects exact entity dependencies on both sides of replacement."""

import pytest
from psycopg import sql

from dungeonmind.infrastructure.postgres import record_entity_history as history
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_literal import rows
from tests.integration.test_postgres_record_versions import OTHER, _insert, _position
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["rows"]
pytestmark = pytest.mark.integration


def test_entity_intervals_survive_rebuild(rows, monkeypatch):
    with rows.transaction() as conn:
        move = _migration(conn, monkeypatch, "0047_record_entity_history")
        first = conn.execute(
            "SELECT min(event_id) AS pos FROM dungeonmind.knowledge_head_events WHERE space_id=%s",
            (SPACE,),
        ).fetchone()["pos"]
        last = _position(conn)

        def insert(start, end, subject, target, key, space=SPACE):
            _insert(
                conn,
                start,
                end,
                space=space,
                kind="assertions",
                key=key,
                body=dict(
                    assertion_id=key,
                    subject_entity_id=subject,
                    value=dict(kind="entity_ref", entity_id=target),
                ),
            )

        insert(first, last, "a", "b", "link")
        insert(last, None, "b", "a", "link")
        insert(first, None, "a", "a", "loop")
        insert(_position(conn, OTHER), None, "a", "b", "foreign", OTHER)
        for start, end, owner in ((first, last, "a"), (last, None, "b")):
            _insert(
                conn,
                start,
                end,
                kind="aliases",
                key="name",
                body=dict(alias_id="name", entity_id=owner),
            )
        conn.execute("SET CONSTRAINTS ALL IMMEDIATE")

        def hits(event, key, complete=True):
            claims, aliases = history._entity_candidates(conn, SPACE, event, key, complete=complete)
            return sorted(c["record_id"] for c in claims), [a["record_id"] for a in aliases]

        for action, present in (
            (lambda: None, True),
            (move["downgrade"], False),
            (move["upgrade"], True),
        ):
            action()
            for field in ("subject", "target", "alias"):
                assert (
                    conn.execute(
                        "SELECT to_regclass(%s) IS NOT NULL AS live",
                        (f"dungeonmind.native_{field}_history",),
                    ).fetchone()["live"]
                    is present
                )
            assert hits(first, "a") == (["link", "loop"], ["name"])
            assert hits(last, "a") == (["link", "loop"], [])
            assert hits(first, "b") == (["link"], [])
            assert hits(last, "b") == (["link"], ["name"])
            assert hits(first, "a", False) == (["link", "loop"], [])
            assert hits(last, "a", False) == (["loop"], [])
            assert hits(last, "A") == ([], [])


@pytest.mark.parametrize(
    ("name", "probe"),
    [("subject", history._SUBJECT), ("target", history._INCOMING), ("alias", history._ALIASES)],
    ids=["subject", "target", "alias"],
)
def test_generic_entity_probe_has_indexed_endpoint_and_event(rows, name, probe):
    with rows.transaction() as conn:
        # Give the planner distinct endpoints of each kind. A one-page fixture
        # with no aliases or targets can use the World exclusion index instead.
        step = _position(conn)
        for i in range(128):
            key = f"link:{i}"
            _insert(
                conn,
                step,
                kind="assertions",
                key=key,
                body=dict(
                    assertion_id=key,
                    subject_entity_id=f"s:{i}",
                    value=dict(kind="entity_ref", entity_id=f"t:{i}"),
                ),
            )
            _insert(
                conn,
                step,
                kind="aliases",
                key=key,
                body=dict(
                    alias_id=key,
                    entity_id=f"s:{i}",
                ),
            )
        conn.execute("ANALYZE dungeonmind.knowledge_record_versions")
        conn.execute("SET LOCAL enable_seqscan=off")
        conn.execute("SET LOCAL plan_cache_mode=force_generic_plan")
        query = (
            (probe + history._INTERVAL)
            .replace("%(entity)s", "$1")
            .replace("%(space)s", "$2")
            .replace("%(event)s", "$3")
        )
        conn.execute("PREPARE entity_pin(text,text,bigint) AS " + query)
        plan = conn.execute(
            sql.SQL("EXPLAIN EXECUTE entity_pin('s:A',{},{})").format(
                sql.Literal(SPACE), sql.Literal(_position(conn))
            )
        ).fetchall()
        text = "\n".join(row["QUERY PLAN"] for row in plan)
        assert f"native_{name}_history" in text, text
        condition = next(line for line in text.splitlines() if "Index Cond:" in line)
        assert all(term in condition for term in ("entity_id", "space_id", "start_at")), text
