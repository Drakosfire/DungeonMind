"""Characterize a fixed source + entity write on a growing synthetic World.

The integration pg fixture truncates its database. Run only on a disposable cluster.
Use DM_GRAPH_WRITE_SIZES=100,1000,10000 and pytest -s for the scale comparison.
"""

import json
import os
from time import perf_counter_ns, thread_time_ns

import pytest

from dungeonmind.application.vnext.materialization import encode_native_graph_payload
from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.contracts.vnext.domain import Entity, LiteralValue
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from tests.integration.test_postgres_vnext_deletion import Host
from tests.integration.test_postgres_vnext_prospective_publication import _publish
from tests.unit.test_vnext_cas_publication import SPACE, _parsed_parent, genesis_command
from tests.unit.test_vnext_governed_materialization import (
    _evidence,
    _lab_descriptors,
    _literal,
    _meta,
)
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_prospective_publication import _assertion, _contribution, _entity

pytestmark = pytest.mark.integration


def _seed(pg, repo, size, deleted):
    entities = {f"ent:{i}": Entity(entity_id=f"ent:{i}") for i in range(size)}
    facts = {
        f"fact:{i}": _literal(f"fact:{i}", entity_id, f"Example {i}")
        for i, entity_id in enumerate(entities)
    }
    if deleted:
        entities["ent:retired"] = Entity(entity_id="ent:retired")
    payload = encode_native_graph_payload(
        entities=entities,
        assertions=facts,
        aliases={},
        evidence={"ev:lab": _evidence()},
    )
    root = repo.publish_revision(genesis_command(payload=payload))
    if deleted:
        host = Host(pg)
        preview = host.api.preview(request=host.request("entity", "ent:retired"))
        host.api.confirm(**host.fence(preview), confirmed=True)
    else:
        # Match the two-revision history and final parent facts in the deletion arm.
        repo.publish_revision(
            genesis_command(
                payload=payload,
                operation_ids=["op:control"],
                parent_revision_id=root.revision.revision_id,
                expected_parent_revision_id=root.revision.revision_id,
            )
        )
    parent = repo.get_revision(SPACE, repo.get_head(SPACE).head_revision_id)
    assert len(repo.head_events(SPACE)) == 2
    assert len(parent.graph_payload["entities"]) == size
    assert all(e["entity_id"] != "ent:retired" for e in parent.graph_payload["entities"])
    return parent


def _measure(stats, name, action):
    start, cpu = perf_counter_ns(), thread_time_ns()
    result = action()
    stats[name] = {
        "wall_ms": round((perf_counter_ns() - start) / 1e6, 3),
        "thread_ms": round((thread_time_ns() - cpu) / 1e6, 3),
    }
    return result


def _write(repo, original, stats):
    domain, profile = _lab_descriptors()
    request = _request(
        space_id=SPACE,
        parent_revision_id=original.revision.revision_id,
        body="Example person holds the titles Scout and Guide.",
    )

    def admit():
        return publish_native_text_source_evidence(
            repository=repo,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )

    source = _measure(stats, "source", admit)
    parent = _measure(stats, "load_parent", lambda: _parsed_parent(repo))
    assert parent.revision_id == source.published_revision_id
    ref = source.bindings[0].evidence_ref_id
    items = [_entity()]
    for key in ("Scout", "Guide"):
        item = _assertion(
            item_id=f"item:{key}",
            client_op_id=f"title:{key}",
            predicate="lab:title",
            value=LiteralValue(value=key),
        )
        items.append(item.model_copy(update={"metadata": _meta(ref)}))
    contribution = _contribution(items)

    def commit():
        return _publish(repo, parent, contribution, "prepared:small-write")

    aggregate = _measure(stats, "commit", commit)
    receipt = aggregate.publication_receipt
    assert receipt.expected_parent_revision_id == parent.revision_id
    child = _measure(
        stats, "read_child", lambda: repo.get_revision(SPACE, receipt.published_revision_id)
    )
    return source, aggregate, child, admit, commit


@pytest.mark.parametrize(
    "size", [int(n) for n in os.getenv("DM_GRAPH_WRITE_SIZES", "10").split(",")]
)
@pytest.mark.parametrize("deleted", [False, True])
def test_fixed_write_and_recovery(pg, size, deleted):
    repo = PostgresNativeSourceEvidenceRepository(pg.database)
    original = _seed(pg, repo, size, deleted)
    stats = {"parent_entities": size, "prior_deletion": deleted}
    with pg.database.connect() as conn:
        start = conn.execute("SELECT pg_current_wal_insert_lsn() AS pos").fetchone()["pos"]
        source, aggregate, child, admit, commit = _measure(
            stats, "total", lambda: _write(repo, original, stats)
        )
        stats["cluster_wal_bytes"] = int(
            conn.execute(
                "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), %s) AS bytes",
                (start,),
            ).fetchone()["bytes"]
        )
        revisions = [source.published_revision_id, child.revision.revision_id]
        stats["artifact_bytes"] = sum(
            row["artifact_length"]
            for row in conn.execute(
                """SELECT artifact_length FROM dungeonmind.knowledge_native_read_artifacts
               WHERE space_id=%s AND revision_id=ANY(%s)""",
                (SPACE, revisions),
            )
        )
    assert repo.get_head(SPACE).head_revision_id == child.revision.revision_id
    assert aggregate.publication_receipt.graph_payload_sha256 == child.graph_payload_sha256
    assert source.publication_receipt.expected_parent_revision_id == original.revision.revision_id
    evidence = repo.get_revision(SPACE, source.published_revision_id)
    stats["canonical_graph_bytes"] = sum(
        len(row._payload_json.encode()) for row in (evidence, child)
    )
    stats["net_graph_growth_bytes"] = len(child._payload_json.encode()) - len(
        original._payload_json.encode()
    )
    before = original.graph_payload
    admitted = evidence.graph_payload
    rows = child.graph_payload
    for key in ("entities", "assertions", "aliases"):
        assert before[key] == admitted[key]
    assert rows["aliases"] == before["aliases"]
    assert all(old in admitted["evidence"] for old in before["evidence"])
    assert rows["evidence"] == admitted["evidence"]
    assert {e["evidence_ref_id"] for e in rows["evidence"]} == {
        "ev:lab",
        source.bindings[0].evidence_ref_id,
    }
    results = {r.client_op_id: r.durable_id for r in aggregate.prospective_result.results}
    assert set(results) == {"entity-op", "title:Scout", "title:Guide"}
    entities = {e["entity_id"]: e for e in rows["entities"]}
    assert len(entities) == len(rows["entities"]) == size + 1
    assert all(entities[old["entity_id"]] == old for old in before["entities"])
    assert results["entity-op"] in entities
    assert results["entity-op"] not in {old["entity_id"] for old in before["entities"]}
    facts = {a["assertion_id"]: a for a in rows["assertions"]}
    assert len(facts) == len(rows["assertions"]) == size + 2
    assert all(facts[old["assertion_id"]] == old for old in before["assertions"])
    for title in ("Scout", "Guide"):
        assert facts[results[f"title:{title}"]] == _literal(
            results[f"title:{title}"],
            results["entity-op"],
            title,
            evidence_id=source.bindings[0].evidence_ref_id,
        ).model_dump(mode="json")
    events = repo.head_events(SPACE)
    assert len(events) == 4
    assert admit() == source
    assert commit() == aggregate
    assert repo.head_events(SPACE) == events
    print("small_graph_write", json.dumps(stats, sort_keys=True))
