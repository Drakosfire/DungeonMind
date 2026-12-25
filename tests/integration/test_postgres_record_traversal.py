"""Compare retained record traversal with full native admission and display."""

from functools import partial
from types import SimpleNamespace

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.entity_reads import EntityReadService
from dungeonmind.application.vnext.native_source_access import (
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.neighborhood import NeighborhoodReadService
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
from dungeonmind.infrastructure.postgres.record_traversal import open_record_neighborhood_if_active
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_link_undo import edge
from tests.integration.test_postgres_record_object import _audience_creation, _projection
from tests.integration.test_postgres_vnext_deletion import _graph
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "edge", "isolated"]
pytestmark = pytest.mark.integration


def _open(db, rid, seeds, depth, *, exclude=(), **options):
    domain, profile = _lab_descriptors()
    policy = (
        ExcludeByAssertionIdPolicy("lab.always", frozenset(exclude))
        if exclude
        else AlwaysAdmitPolicy("lab.always")
    )
    projection = RecordAssertionProjection(
        _projection(revision_id=rid, **options), domain, profile, policy
    )
    return partial(
        open_record_neighborhood_if_active,
        db,
        space_id=SPACE,
        revision_id=rid,
        seed_ids=seeds,
        depth=depth,
        authorize=lambda c, s, r, keys, d: (s, r, keys, d) == (SPACE, rid, seeds, depth),
        project=lambda pin: projection,
        source_projection=lambda _, rows: [row[0] for row in rows],
        select_display=lambda result: tuple(row.entity_id for row in reversed(result.entities))[:2],
    )


def _compare(db, rid, seeds, depth, monkeypatch, **options):
    read = _open(db, rid, seeds, depth, **options)
    projection = read.keywords["project"](None)
    access = open_native_text_source_access_context(
        repository=PostgresNativeSourceEvidenceRepository(db),
        space_id=SPACE,
        revision_id=rid,
        domain_contract=projection.domain_contract,
    )
    context = KnowledgeReadContext(
        parsed=access.parsed,
        request=projection.request,
        domain_contract=projection.domain_contract,
        semantic_profile=projection.semantic_profile,
        domain_policy=projection.domain_policy,
        source_reader=access.source_view,
    )
    expected = NeighborhoodReadService().get_neighborhood(
        context, seeds, depth, require_admitted_seeds=True
    )
    ids = read.keywords["select_display"](expected)
    display = EntityReadService().get_entities(context, ids)
    execute = Connection.execute
    layers = []

    def observe(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            assert "start_at<=" in sql and "end_at>" in sql
            assert "record_id=" in sql or "%(ids)s" in sql
            if "body#>>'{value,entity_id}'" in sql:
                layers.append(tuple(args[0]["ids"]))
        return execute(conn, sql, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Connection, "execute", observe)
        with read() as selected:
            assert selected.result == expected
            assert selected.display == display
            assert selected.source_reader.epoch == access.source_view.epoch
    frontier = sorted(key for key, d in expected.entity_depths if d == 1)
    assert layers == [tuple(sorted(set(seeds)))] + (
        [tuple(frontier)] if depth == 2 and frontier else []
    )
    return expected


@pytest.mark.parametrize("depth", [1, 2])
def test_historical_frontier_and_withdrawal(admitted, edge, monkeypatch, depth):
    db, receipt, make = admitted
    _, _, read, undo = edge
    key = read.keywords["selection"]
    rid = read().child_revision_id
    new = _publish(db, make("second", rid))
    second = next(row.durable_id for row in new.results if row.client_op_id == "entity-op")
    link = _publish(db, make("second-edge", new.published_revision_id, second))
    seeds = (key.source_id, "missing", key.source_id)
    before = _compare(db, rid, seeds, depth, monkeypatch)
    assert dict(before.entity_depths)[key.target_id] == 1
    later = _compare(db, link.published_revision_id, seeds, depth, monkeypatch)
    assert (second in dict(later.entity_depths)) == (depth == 2)
    hidden = _compare(db, rid, seeds, depth, monkeypatch, exclude=(key.assertion_id,))
    assert not hidden.traversal_assertions
    undo()
    after = _compare(db, rid, seeds, depth, monkeypatch)
    assert not after.traversal_assertions and after.found_seed_entity_ids == (key.source_id,)
    missing = _compare(
        db, receipt.publication_receipt.published_revision_id, seeds, depth, monkeypatch
    )
    assert not missing.entities


def test_converted_loop_and_display_cannot_widen_selection(isolated, monkeypatch):
    with isolated.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo, rid = _graph(SimpleNamespace(database=isolated))
    seeds = ("ent:alice",)
    read = _open(isolated, rid, seeds, 2)
    with read() as snapshot:
        assert snapshot is None
    convert_fixture(isolated, repo.get_revision(SPACE, rid).revision)
    result = _compare(isolated, rid, seeds, 2, monkeypatch)
    # Converted incident rows alone confer no visibility. This fixture
    # deliberately has no live source for its legacy evidence reference.
    assert result.missing_seed_entity_ids == seeds and not result.traversal_assertions
    with pytest.raises(PermissionError), read(depth=1):
        pytest.fail("wrong depth")
    with pytest.raises(PermissionError), read(select_display=lambda _: ("other",)):
        pytest.fail("widened selection")


@pytest.mark.parametrize("labels", [[], ["lab:hidden"]])
def test_audience_seed_without_edges(isolated, monkeypatch, labels):
    saved = _publish(isolated, _audience_creation(isolated, True))
    key = next(row.durable_id for row in saved.results if row.client_op_id == "entity-op")
    result = _compare(
        isolated,
        saved.published_revision_id,
        (key,),
        2,
        monkeypatch,
        audience=True,
        audience_labels=labels,
    )
    assert bool(result.found_seed_entity_ids) == bool(labels)


def test_admitted_loop_selected_once(admitted, monkeypatch):
    db, receipt, make = admitted
    rid = receipt.publication_receipt.published_revision_id
    saved = _publish(db, make("loop", rid, "ent:alice"))
    result = _compare(db, saved.published_revision_id, ("ent:alice",), 2, monkeypatch)
    assert result.entity_depths == (("ent:alice", 0),)
    assert len(result.traversal_assertions) == 1
