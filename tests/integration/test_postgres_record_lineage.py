"""Authorized header intervals across the snapshot and record boundary."""

from types import SimpleNamespace
from typing import Any

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.errors import KnowledgeReadContextIntegrityError
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_append, record_lineage
from dungeonmind.infrastructure.postgres.record_conversion import restore_snapshot_history
from dungeonmind.infrastructure.postgres.record_lineage import (
    read_retained_record_lineage_if_active,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_deletion_confirm import _fence
from tests.integration.test_postgres_record_head import root
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "isolated", "root"]
pytestmark = pytest.mark.integration


def _links(db, rid, ancestor, authorize=lambda *_: True):
    return read_retained_record_lineage_if_active(
        db, space_id=SPACE, revision_id=rid, ancestor_revision_id=ancestor, authorize=authorize
    )


def test_authorize_exact_interval_before_any_result(isolated, root):
    def deny(conn, space, rid, ancestor):
        assert (space, rid, ancestor) == (SPACE, root.revision_id, "missing")
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        assert (
            conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
            == "repeatable read"
        )
        return 1

    with pytest.raises(PermissionError):
        _links(isolated, root.revision_id, "missing", deny)
    assert _links(isolated, root.revision_id, root.revision_id) is None
    convert_fixture(isolated, root)
    (link,) = _links(isolated, root.revision_id, root.revision_id)
    assert link.graph_payload_sha256 == root.graph_payload_sha256
    assert link.record_header_sha256 is None and link.parent_revision_id is None
    assert link.domain_contract_ref == root.domain_contract_ref
    assert link.semantic_profile_ref == root.semantic_profile_ref
    restore_snapshot_history(isolated, space_id=SPACE, expected_head_revision_id=root.revision_id)
    assert _links(isolated, root.revision_id, root.revision_id) is None


def test_exact_interval_after_another_publication_without_graph_reads(admitted, monkeypatch):
    db, receipt, _ = admitted
    source, person, _ = _person(admitted)
    genesis = receipt.publication_receipt.expected_parent_revision_id
    execute: Any = Connection.execute
    queries = []

    def observe(conn, query, *args, **kwargs):
        queries.append(query if isinstance(query, str) else query.as_string(conn))
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", observe)
    links = _links(db, person, genesis)
    assert [link.revision_id for link in links] == [person, source, genesis]
    assert [link.parent_revision_id for link in links] == [source, genesis, None]
    assert links[-1].graph_payload_sha256 and links[-1].record_header_sha256 is None
    assert all(
        link.record_header_sha256 and link.graph_payload_sha256 is None for link in links[:2]
    )
    assert sum("between" in sql.lower() for sql in queries) == 1
    for query in queries:
        sql = (
            query.lower()
            .replace("graph_payload_sha256", "")
            .replace("graph_payload is not null", "")
        )
        assert "graph_payload" not in sql and "knowledge_record_versions" not in sql
        assert "artifact" not in sql and "select *" not in sql
    assert _links(db, source, genesis) == links[1:]
    assert _links(db, person, source) == links[:2]
    for rid, ancestor in ((source, person), (person, "absent"), ("absent", source)):
        with pytest.raises(KnowledgeReadContextIntegrityError):
            _links(db, rid, ancestor)


@pytest.mark.parametrize("historical", [False, True])
def test_single_record_link_uses_the_verified_header(admitted, monkeypatch, historical):
    db, _, _ = admitted
    source, child, _ = _person(admitted)
    selected = source if historical else child
    reads = []
    interval_queries = []
    execute: Any = Connection.execute
    verify = record_append._verify_record_header

    def observe_header(row, space, revision):
        reads.append(revision)
        return verify(row, space, revision)

    def observe_query(conn, query, *args, **kwargs):
        if "AND e.event_id BETWEEN" in str(query):
            interval_queries.append(query)
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(record_append, "_verify_record_header", observe_header)
    monkeypatch.setattr(record_lineage, "_verify_record_header", observe_header)
    monkeypatch.setattr(Connection, "execute", observe_query)
    (link,) = _links(db, selected, selected)
    assert link.revision_id == selected and link.record_header_sha256
    assert reads.count(selected) == 1
    assert not interval_queries


@pytest.mark.parametrize("converted", [False, True])
def test_single_link_still_refuses_a_drifted_publication_clock(admitted, converted):
    db, receipt, _ = admitted
    source, _, _ = _person(admitted)
    selected = receipt.publication_receipt.expected_parent_revision_id if converted else source
    with db.transaction() as conn:
        conn.execute(
            """UPDATE dungeonmind.knowledge_head_events
               SET occurred_at=occurred_at+interval '1 second'
               WHERE space_id=%s AND target_revision_id=%s""",
            (SPACE, selected),
        )
    with pytest.raises(PersistenceIntegrityError):
        _links(db, selected, selected)


@pytest.mark.parametrize("damage", ["event", "record", "snapshot"])
def test_damaged_publication_fails_closed(admitted, damage):
    db, receipt, _ = admitted
    source, person, _ = _person(admitted)
    genesis = receipt.publication_receipt.expected_parent_revision_id
    with db.transaction() as conn:
        if damage == "event":
            conn.execute(
                """UPDATE dungeonmind.knowledge_head_events
                   SET occurred_at=occurred_at+interval '1 second'
                   WHERE space_id=%s AND target_revision_id=%s""",
                (SPACE, source),
            )
        else:
            conn.execute(
                """UPDATE dungeonmind.knowledge_revisions
                   SET revision_payload=jsonb_set(revision_payload, '{operation_ids}', '["drift"]')
                   WHERE space_id=%s AND revision_id=%s""",
                (SPACE, source if damage == "record" else genesis),
            )
    with pytest.raises(PersistenceIntegrityError):
        _links(db, person, genesis)
    assert len(_links(db, person, person)) == 1


def test_retired_intermediate_cannot_be_skipped(admitted):
    db, _, _ = admitted
    source, person, ids = _person(admitted)
    host = Host(SimpleNamespace(database=db))
    saved = host.api.confirm(**_fence(host, "assertion", ids["Scout"]), confirmed=True)
    child = saved["result_revision_id"]
    with pytest.raises(KnowledgeReadContextIntegrityError):
        _links(db, child, source)
    with pytest.raises(KnowledgeReadContextIntegrityError):
        _links(db, person, source)
    assert len(_links(db, child, child)) == 1
