"""Exercise the exact repository span query with unrelated admissions present."""

import pytest

from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.infrastructure.postgres.vnext_sources import _read_native_span_rows
from tests.integration.test_postgres_vnext_native_source_admission import _init, _repository
from tests.unit.test_vnext_native_source_admission import _request

pytestmark = pytest.mark.integration


def _walk(node):
    yield node
    for plan in node.get("Plans", []):
        yield from _walk(plan)


def test_exact_span_set_uses_space_and_admission_index(pg):
    repo = _repository(pg)
    domain, profile, initial = _init(repo)
    space = initial.space_id
    parent = initial.published_revision_id
    for key in ("wanted", "unrelated"):
        receipt = publish_native_text_source_evidence(
            repository=repo,
            domain_contract=domain,
            semantic_profile=profile,
            request=_request(space_id=space, parent_revision_id=parent, admission_id=key),
        )
        parent = receipt.published_revision_id
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        before = _read_native_span_rows(conn, space, "wanted")
        assert len(before) == 1
        # Only the index distribution matters here. Add unrelated physical
        # rows under a different admission in the rollback-only fixture.
        conn.execute(
            """
            INSERT INTO dungeonmind.knowledge_native_source_spans
                (span_id,evidence_ref_id,space_id,admission_id,proof)
            SELECT 's'||n,'e'||n,%s,'unrelated','{}'::jsonb
            FROM generate_series(1,8192) n
        """,
            (space,),
        )
        conn.execute("ANALYZE dungeonmind.knowledge_native_source_spans")

        class Explain:
            def execute(self, statement, params):
                query = statement.as_string(conn)
                assert params == (space, "wanted")
                plan = conn.execute(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, params
                ).fetchone()["QUERY PLAN"][0]["Plan"]
                matches = [
                    node
                    for node in _walk(plan)
                    if node.get("Index Name") == "native_spans_by_admission"
                ]
                assert len(matches) == 1, plan
                index = matches[0]
                assert index["Actual Rows"] == 1
                assert all(k in index["Index Cond"] for k in ("space_id", "admission_id"))
                print(
                    "matched rows",
                    index["Actual Rows"],
                    "shared blocks",
                    plan["Shared Hit Blocks"] + plan["Shared Read Blocks"],
                )
                return conn.execute(statement, params)

        assert _read_native_span_rows(Explain(), space, "wanted") == before
        conn.execute("DROP INDEX dungeonmind.native_spans_by_admission")
        assert _read_native_span_rows(conn, space, "wanted") == before
