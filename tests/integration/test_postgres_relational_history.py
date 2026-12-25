"""Rehearse historical conversion only on the isolated PostgreSQL fixture."""

from datetime import timedelta

import pytest

from dungeonmind.application.vnext.audience_migration import (
    publish_audience_graph_migration,
    rollback_audience_graph_migration,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import relational_history as history
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_audience_migration import GM, NOW, PLAYER, _fixture
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command

pytestmark = pytest.mark.integration


def _publish(repo, graph):
    head = repo.get_head(SPACE)
    parent = head.head_revision_id if head else None
    return repo.publish_revision(
        genesis_command(
            payload=graph,
            parent_revision_id=parent,
            expected_parent_revision_id=parent,
            operation_ids=[f"op:{len(repo.head_events(SPACE))}"],
        )
    )


def test_only_changed_rows_versioned_and_old_order_preserved(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    graph = genesis_command().graph_payload
    graph["assertions"][0]["value"]["value"] = 1
    first = _publish(repo, graph)
    extra = {"schema_version": "dm_entity_v1", "entity_id": "ent:00"}
    graph["entities"].insert(0, extra)
    _publish(repo, graph)
    graph["assertions"][0]["value"]["value"] = 1.0
    _publish(repo, graph)
    graph["entities"].reverse()
    _publish(repo, graph)
    graph["entities"].remove(extra)
    _publish(repo, graph)
    graph["entities"].insert(0, extra)
    _publish(repo, graph)
    _publish(repo, graph)
    before = repo.head_events(SPACE)
    # Three initial rows, insertion, numeric replacement, two order overrides,
    # restored sorted entity, reinserted entity, and no changes for the final edit.
    expected = history.HistoryRehearsal(7, 0, 26, 9)
    assert history.rehearse_history(pg.database, space_id=SPACE) == expected
    assert repo.head_events(SPACE) == before
    assert repo.get_revision(SPACE, first.revision.revision_id) == first


def test_schema_migration_and_rollback_preserve_receipts_and_other_space(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    unrelated = repo.publish_revision(genesis_command())
    domain, seed = _fixture()
    original = repo.publish_revision(seed)
    space = seed.space_id
    migrate = dict(
        space_id=space,
        expected_parent_revision_id=original.revision.revision_id,
        domain_contract=domain,
        publication_id="pub:migrate",
        created_at=NOW + timedelta(seconds=1),
        gm_label=GM,
        player_label=PLAYER,
    )
    migration = publish_audience_graph_migration(repo, **migrate)
    rollback = dict(
        space_id=space,
        migration_publication_id="pub:migrate",
        publication_id="pub:rollback",
        created_at=NOW + timedelta(seconds=2),
    )
    restored = rollback_audience_graph_migration(repo, **rollback)
    result = history.rehearse_history(pg.database, space_id=space)
    assert result.retained_revisions == 3
    assert result.record_versions < result.snapshot_records
    assert publish_audience_graph_migration(repo, **migrate) == migration
    assert rollback_audience_graph_migration(repo, **rollback) == restored
    assert repo.get_revision(SPACE, unrelated.revision.revision_id) == unrelated


def test_retirement_breaks_transition_proof_without_resurrecting_content(pg, monkeypatch):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    graph = genesis_command().graph_payload
    first = _publish(repo, graph)
    graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:bob"})
    retired = _publish(repo, graph)
    repo.publish_revision(genesis_command().model_copy(update={"space_id": "space:other"}))
    host = Host(pg)
    preview = host.api.preview(request=host.request("entity", "ent:bob"))
    host.api.confirm(**host.fence(preview), confirmed=True)
    verified = []
    verify = history._verify_change

    def record(conn, step, revision, expected):
        verified.append(revision.revision_id)
        verify(conn, step, revision, expected)

    monkeypatch.setattr(history, "_verify_change", record)
    result = history.rehearse_history(pg.database, space_id=SPACE)
    # The next available revision has an unavailable parent despite the gap in event IDs.
    assert verified == [first.revision.revision_id]
    assert result == history.HistoryRehearsal(2, 1, 6, 3, residual_records=3)
    assert repo.get_revision(SPACE, retired.revision.revision_id) is None
    with pg.database.transaction() as conn:
        conn.execute(
            """UPDATE dungeonmind.knowledge_revisions SET retired_payload_sha256=%s
               WHERE space_id=%s AND revision_id=%s""",
            ("0" * 64, SPACE, retired.revision.revision_id),
        )
    with pytest.raises(PersistenceIntegrityError, match="retired snapshot integrity"):
        history.rehearse_history(pg.database, space_id=SPACE)


@pytest.mark.parametrize(
    ("statement", "error"),
    [
        ("DELETE FROM dungeonmind.knowledge_head_events", "coverage"),
        ("UPDATE dungeonmind.knowledge_head_events SET event_kind='rollback'", "nonlinear"),
        ("UPDATE dungeonmind.knowledge_revisions SET record_fingerprint='bad'", "fingerprint"),
    ],
)
def test_history_must_be_complete_linear_and_verified(pg, statement, error):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    repo.publish_revision(genesis_command())
    with pg.database.transaction() as conn:
        conn.execute(statement)
    with pytest.raises(PersistenceIntegrityError, match=error):
        history.rehearse_history(pg.database, space_id=SPACE)


def test_failure_during_reconstruction_cannot_publish_partial_state(pg, monkeypatch):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    original = repo.publish_revision(genesis_command())
    real_export = history._export

    def damaged(conn, step):
        graph = real_export(conn, step)
        graph["assertions"].clear()
        return graph

    with monkeypatch.context() as patch:
        patch.setattr(history, "_export", damaged)
        with pytest.raises(PersistenceIntegrityError, match="canonical export"):
            history.rehearse_history(pg.database, space_id=SPACE)
    assert history.rehearse_history(pg.database, space_id=SPACE) == history.HistoryRehearsal(
        1, 0, 3, 3
    )
    assert repo.get_revision(SPACE, original.revision.revision_id) == original
    assert len(repo.head_events(SPACE)) == 1


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM pg_temp.dm_versions WHERE start_at=1",
        "UPDATE pg_temp.dm_versions SET end_at=NULL WHERE end_at=1 AND kind='entities'",
        "UPDATE pg_temp.dm_versions SET body='{}' WHERE start_at=1",
        "UPDATE pg_temp.dm_versions SET position_override=7 WHERE end_at=1 AND kind='entities'",
        "UPDATE pg_temp.dm_versions SET end_at=1 WHERE kind='evidence'",
        """INSERT INTO pg_temp.dm_versions (kind, record_id, start_at, body)
           VALUES ('entities', 'extra', 1, '{"entity_id":"extra"}')""",
    ],
)
def test_bounded_proof_rejects_missing_extra_or_changed_endpoints(pg, damage):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    graph = genesis_command().graph_payload
    graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:bob"})
    original = _publish(repo, graph)
    graph["entities"].pop()
    graph["assertions"][0]["value"]["value"] = "Scout"
    child = _publish(repo, graph)
    with pg.database.transaction() as conn:
        history._create_tables(conn)
        before = history._stage(conn, 0, original.graph_payload)
        after = history._stage(conn, 1, child.graph_payload)
        expected = history._expected(child.revision, before, after)
        assert (expected.opened, expected.closed) == (1, 2)
        history._verify_change(conn, 1, child.revision, expected)
        assert conn.execute(damage).rowcount == 1
        with pytest.raises(PersistenceIntegrityError, match="change proof mismatch"):
            history._verify_change(conn, 1, child.revision, expected)


def test_proof_binds_exact_publication_even_with_no_record_changes(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    graph = genesis_command().graph_payload
    first = _publish(repo, graph)
    second = _publish(repo, graph)
    with pg.database.transaction() as conn:
        history._create_tables(conn)
        before = history._stage(conn, 0, first.graph_payload)
        after = history._stage(conn, 1, second.graph_payload)
        proof = history._expected(second.revision, before, after)
        assert proof.opened == proof.closed == 0
        history._verify_change(conn, 1, second.revision, proof)
        for field, wrong in [
            ("space_id", "another-space"),
            ("revision_id", "another-child"),
            ("parent_revision_id", None),
            ("operation_ids", ["another-operation"]),
        ]:
            altered = second.revision.model_copy(update={field: wrong})
            with pytest.raises(PersistenceIntegrityError, match="change proof mismatch"):
                history._verify_change(conn, 1, altered, proof)


def test_indexed_change_read_retrieves_only_one_new_record(pg):
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    graph = genesis_command().graph_payload
    graph["entities"].extend(
        {"schema_version": "dm_entity_v1", "entity_id": f"ent:n{i:05d}"} for i in range(10000)
    )
    first = _publish(repo, graph)
    graph["entities"].insert(0, {"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    second = _publish(repo, graph)
    with pg.database.transaction() as conn:
        history._create_tables(conn)
        before = history._stage(conn, 0, first.graph_payload)
        after = history._stage(conn, 1, second.graph_payload)
        proof = history._expected(second.revision, before, after)
        assert (proof.opened, proof.closed) == (1, 0)
        conn.execute("ANALYZE pg_temp.dm_versions")
        history._verify_change(conn, 1, second.revision, proof)
        plan = conn.execute(
            "EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + history._ENDPOINTS, (1, 2, 1, 1)
        )
        print("\n".join(row["QUERY PLAN"] for row in plan))
        rows = conn.execute(history._ENDPOINTS, (1, 2, 1, 1)).fetchall()
        assert [(row["opened"], row["record_id"]) for row in rows] == [(True, "ent:00")]


def test_positions_are_scoped_unique_and_follow_real_event_order(pg):
    from psycopg.errors import UniqueViolation

    repo = PostgresKnowledgeRevisionRepository(pg.database)
    graph = genesis_command().graph_payload
    first = _publish(repo, graph)
    repo.publish_revision(genesis_command().model_copy(update={"space_id": "space:other"}))
    second = _publish(repo, graph)
    third = _publish(repo, graph)
    with pg.database.connect() as conn:
        positions = history._lineage(conn, SPACE)
        assert positions[1][0] > positions[0][0] + 1
        assert [rid for _, rid in positions] == [
            row.revision.revision_id for row in (first, second, third)
        ]
        for column, value, constraint in (
            ("target_revision_id", first.revision.revision_id, "native_position_per_revision"),
            ("previous_revision_id", first.revision.revision_id, "native_position_per_parent"),
            ("previous_revision_id", None, "native_position_per_parent"),
        ):
            with pytest.raises(UniqueViolation) as error, conn.transaction():
                conn.execute(
                    f"UPDATE dungeonmind.knowledge_head_events SET {column}=%s WHERE event_id=%s",
                    (value, positions[2][0]),
                )
            assert error.value.diag.constraint_name == constraint
    assert history.rehearse_history(pg.database, space_id=SPACE).retained_revisions == 3
