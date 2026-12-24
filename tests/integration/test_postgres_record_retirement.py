"""Compare physical interval selection with confirmed snapshot deletion and record exports."""

import json
from types import SimpleNamespace

import pytest

from dungeonmind.application.vnext.deletion import DeletionRefused, survivors
from dungeonmind.contracts.vnext.deletion import DeletionRequest
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_retirement as retirement
from dungeonmind.infrastructure.postgres.record_import import import_record_history
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _export, _publish
from tests.integration.test_postgres_relational_history import _publish as snapshot
from tests.integration.test_postgres_vnext_deletion import Host, _graph
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _plan(db, request):
    with db.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return retirement.plan_record_retirement(conn, request, lock_sources=False)


def _import(pg, head):
    import_record_history(pg.database, space_id=SPACE, expected_head_revision_id=head)


def _residuals(pg):
    with pg.database.transaction() as conn:
        return {
            r["revision_id"]: canonical_sha256(r["graph_payload"])
            for r in conn.execute(
                """SELECT revision_id, graph_payload FROM dungeonmind.knowledge_revisions
                   WHERE space_id=%s AND retired_payload_sha256 IS NOT NULL""",
                (SPACE,),
            )
        }


def test_only_matching_intervals_removed_and_residuals_match_two_confirmed_purges(pg):
    repo, first = _graph(pg)
    graph = repo.get_revision(SPACE, first).graph_payload
    edge = next(a for a in graph["assertions"] if a["assertion_id"] == "edge:0")
    edge["value"]["entity_id"] = "ent:bob"
    second = snapshot(repo, graph).revision.revision_id
    _import(pg, second)
    host = Host(pg)
    request = DeletionRequest(**host.request("entity", "ent:alice"))
    plan = _plan(pg.database, request)
    assert plan.space_id == SPACE and plan.request_sha256 == canonical_sha256(request.wire())
    assert [rid for rid, _ in plan.residuals] == [first, second]
    assert len(plan.versions) == 6
    assert {key for _, key, _ in plan.versions} >= {
        "ent:alice",
        "alias:ace",
        "edge:0",
        "edge:1",
        "edge:2",
    }
    with pg.database.transaction() as conn:
        start = conn.execute(
            "SELECT event_id FROM dungeonmind.knowledge_head_events WHERE target_revision_id=%s",
            (first,),
        ).fetchone()["event_id"]
    assert [(key, step) for _, key, step in plan.versions if key == "edge:0"] == [("edge:0", start)]
    assert not _residuals(pg)
    reply = host.api.confirm(**host.fence(host.api.preview(request=request.wire())), confirmed=True)
    assert _residuals(pg) == dict(plan.residuals)

    _import(pg, reply["result_revision_id"])
    again = DeletionRequest(**host.request("entity", "ent:bob"))
    second_plan = _plan(pg.database, again)
    assert len(second_plan.residuals) == 3
    host.api.confirm(**host.fence(host.api.preview(request=again.wire())), confirmed=True)
    assert _residuals(pg) == dict(second_plan.residuals)


@pytest.mark.parametrize("kind", ["entity", "assertion"])
def test_record_suffix_targets_exact_version_keys_and_leaves_evidence(admitted, kind, monkeypatch):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    person = _publish(db, make("person", source))
    ids = {item.client_op_id: item.durable_id for item in person.results}
    target = ids["entity-op"] if kind == "entity" else ids["Scout"]
    host = Host(SimpleNamespace(database=db))
    stale = DeletionRequest(**host.request(kind, target))
    link = _publish(db, make("link", person.published_revision_id, ids["entity-op"]))
    with pytest.raises(DeletionRefused, match="stale_revision"):
        _plan(db, stale)
    request = DeletionRequest(**host.request(kind, target))
    with monkeypatch.context() as patch:
        patch.setattr(retirement, "_source_proofs", lambda *a, **k: set())
        with pytest.raises(PersistenceIntegrityError, match="source proof inventory"):
            _plan(db, request)
    plan = _plan(db, request)
    expected = {*ids.values(), link.results[0].durable_id} if kind == "entity" else {target}
    assert {key for _, key, _ in plan.versions} == expected
    pins = (person.published_revision_id, link.published_revision_id)
    assert plan.residuals == tuple(
        (rid, canonical_sha256(survivors(json.loads(_export(db, rid)), request))) for rid in pins
    )
    assert all(collection != "evidence" for collection, _, _ in plan.versions)
    # Remove exactly the planned keys in a rollback-only disposable transaction.
    # Compare what remains at each event with the precomputed residual digest.
    with db.connect() as conn, conn.transaction(force_rollback=True):
        for collection, key, start in plan.versions:
            assert conn.execute(
                """DELETE FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind=%s AND record_id=%s AND start_at=%s""",
                (SPACE, collection, key, start),
            ).rowcount == 1
        for rid, digest in plan.residuals:
            header, step = retirement._header(conn, SPACE, rid)
            assert canonical_sha256(retirement._record_graph(conn, header, step)) == digest
    assert _export(db, link.published_revision_id) is not None
    assert _export(db, source) is not None
    protected = DeletionRequest(**host.request("entity", "ent:alice"))
    with pytest.raises(DeletionRefused, match="shared_source_proof"):
        _plan(db, protected)


def test_incomplete_sql_selection_and_absent_target_refused(pg, monkeypatch):
    _, first = _graph(pg)
    _import(pg, first)
    host = Host(pg)
    with pytest.raises(DeletionRefused, match="unavailable"):
        _plan(pg.database, DeletionRequest(**host.request("entity", "absent")))
    with pytest.raises(DeletionRefused, match="unsupported_target"):
        _plan(pg.database, DeletionRequest(**host.request()))
    monkeypatch.setattr(retirement, "_matching_versions", lambda *_: [])
    with pytest.raises(PersistenceIntegrityError, match="closure mismatch"):
        _plan(pg.database, DeletionRequest(**host.request("entity", "ent:alice")))


def test_corrupt_source_transition_blocks_later_record_retirement(admitted):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    person = _publish(db, make("person", source))
    entity = next(item.durable_id for item in person.results if item.result_kind == "entity")
    host = Host(SimpleNamespace(database=db))
    request = DeletionRequest(**host.request("entity", entity))
    with db.transaction() as conn:
        assert (
            conn.execute(
                """UPDATE dungeonmind.knowledge_publication_receipts
                SET record_fingerprint=repeat('0',64) WHERE published_revision_id=%s""",
                (source,),
            ).rowcount
            == 1
        )
    with pytest.raises(PersistenceIntegrityError, match="receipt drift"):
        _plan(db, request)
