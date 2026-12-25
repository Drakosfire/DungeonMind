"""Prove display visibility and support against the full native reader."""

from functools import partial
from types import SimpleNamespace

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.application.vnext.entity_reads import EntityReadService
from dungeonmind.application.vnext.native_source_access import (
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.search import SearchReadService
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
from dungeonmind.infrastructure.postgres.record_search_display import (
    open_record_search_if_active,
    read_record_search_subjects_if_active,
)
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


def _open(db, rid, query, seeds, **options):
    projection = RecordAssertionProjection(
        _projection(revision_id=rid, **options),
        *_lab_descriptors(),
        AlwaysAdmitPolicy("lab.always"),
    )
    return partial(
        open_record_search_if_active,
        db,
        space_id=SPACE,
        revision_id=rid,
        query=query,
        seed_ids=seeds,
        limit=20,
        authorize=lambda c, s, r, q, n, keys: (s, r, q, n, keys) == (SPACE, rid, query, 20, seeds),
        project=lambda pin: projection,
        source_projection=lambda _, rows: [row[0] for row in rows],
        select_display=lambda result: tuple(
            dict.fromkeys((*result.visible_seeds, *(hit.entity.entity_id for hit in result.hits)))
        ),
    )


def _compare(db, rid, query, seeds, monkeypatch, **options):
    read = _open(db, rid, query, seeds, **options)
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
    expected = SearchReadService().search_entities(context, query, limit=20)
    reader = EntityReadService()
    keys = set(seeds).union(hit.entity.entity_id for hit in expected.hits)
    visible = {
        item.identity.entity_id
        for item in reader.get_complete_entities(context, sorted(keys))
        if item.assertions
    }
    execute = Connection.execute

    def observe(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            assert "start_at<=" in sql and "end_at>" in sql
            assert "record_id=" in sql or "%(ids)s" in sql or "record_search_keys" in sql
        return execute(conn, sql, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Connection, "execute", observe)
        with read() as result:
            matches = result.matches
            assert matches.identity == expected.identity
            assert matches.completeness == expected.completeness
            assert matches.visible_seeds == tuple(sorted(visible.intersection(seeds)))
            assert matches.hits == tuple(
                hit for hit in expected.hits if hit.entity.entity_id in visible
            )
            assert result.source_reader.epoch == access.source_view.epoch
    ids = read.keywords["select_display"](matches)
    assert result.complete == reader.get_complete_entities(context, ids)
    assert result.subjects == reader.get_entities(context, ids)
    return result


def test_historical_link_and_withdrawal(admitted, edge, monkeypatch):
    db, _, make = admitted
    _, _, read, undo = edge
    key = read.keywords["selection"]
    rid = read().child_revision_id
    _publish(db, make("newer", rid))
    seeds = (key.target_id, "missing", key.target_id)
    result = _compare(db, rid, "Scout", seeds, monkeypatch)
    assert result.matches.visible_seeds == (key.target_id,)
    assert result.matches.hits and result.complete[0].assertions
    assert not result.subjects[0].assertions
    assert _compare(db, rid, key.target_id, (), monkeypatch).matches.hits
    undo()
    after = _compare(db, rid, key.target_id, seeds, monkeypatch)
    assert not after.matches.hits and not after.matches.visible_seeds
    assert not after.complete and not after.subjects
    assert _compare(db, rid, "Scout", seeds, monkeypatch).matches.hits


@pytest.mark.parametrize("private_source", [True, False])
def test_audience_hides_exact_hit_and_seed(isolated, monkeypatch, private_source):
    saved = _publish(isolated, _audience_creation(isolated, private_source))
    key = next(row.durable_id for row in saved.results if row.client_op_id == "entity-op")
    args = isolated, saved.published_revision_id, key, (key,), monkeypatch
    hidden = _compare(*args, audience=True)
    assert not hidden.matches.hits and not hidden.matches.visible_seeds
    visible = _compare(*args, audience=True, audience_labels=["lab:hidden"])
    assert visible.matches.hits and visible.matches.visible_seeds == (key,)
    assert visible.subjects[0].assertions
    with (
        pytest.raises(PermissionError),
        _open(*args[:-1], audience=True)(select_display=lambda _: (key,)),
    ):
        pytest.fail("hidden seed")


def test_retained_snapshot_and_selection_limits(isolated):
    with isolated.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo, rid = _graph(SimpleNamespace(database=isolated))
    read = _open(isolated, rid, "ent:alice", ("ent:alice",))
    with read() as snapshot:
        assert snapshot is None
    convert_fixture(isolated, repo.get_revision(SPACE, rid).revision)
    for args in (
        dict(query="other"),
        dict(seed_ids=()),
        dict(limit=2),
        dict(select_display=lambda _: ("other",)),
    ):
        with pytest.raises(PermissionError), read(**args):
            pytest.fail("widened selection")
    with read() as result:
        assert not result.matches.hits and not result.complete


def _navigation(db, rid, query, monkeypatch, **scope):
    options = _open(db, rid, query, (), **scope).keywords.copy()
    del options["seed_ids"], options["select_display"]
    options["authorize"] = lambda c, s, r, q, n, k: (s, r, q, n, k) == (SPACE, rid, query, 20, 1)
    read = partial(read_record_search_subjects_if_active, db, subject_limit=1, **options)
    full = _compare(db, rid, query, (), monkeypatch, **scope)
    witnessed = tuple(hit for hit in full.matches.hits if hit.admitted_match_assertions)
    execute = Connection.execute
    displays = []

    def observe(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            assert "kind='aliases'" not in sql and "body#>>'{value,entity_id}'" not in sql
            if "body->>'subject_entity_id'" in sql:
                displays.append(args[0]["ids"])
            assert "start_at<=" in sql and "end_at>" in sql
        return execute(conn, sql, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Connection, "execute", observe)
        result = read()
        with pytest.raises(PermissionError):
            read(subject_limit=2)
    assert result.matches.hits == witnessed
    assert result.matches.identity == full.matches.identity
    assert result.matches.completeness == full.matches.completeness
    expected = {row.identity.entity_id: row for row in full.subjects}
    assert result.subjects == tuple(expected[hit.entity.entity_id] for hit in witnessed[:1])
    assert displays == ([[witnessed[0].entity.entity_id]] if witnessed else [])
    return result


def test_navigation_only_loads_first_witnessed_subject(admitted, edge, monkeypatch):
    db, _, make = admitted
    _, _, read, undo = edge
    key = read.keywords["selection"]
    rid = read().child_revision_id
    later = _publish(db, make("another", rid)).published_revision_id
    assert not _navigation(db, rid, key.source_id, monkeypatch).subjects
    assert _navigation(db, rid, "lab:reports_to", monkeypatch).subjects
    assert len(_navigation(db, later, "Scout", monkeypatch).matches.hits) == 2
    undo()
    assert not _navigation(db, rid, "lab:reports_to", monkeypatch).subjects


def test_navigation_requires_visible_source(isolated, monkeypatch):
    rid = _publish(isolated, _audience_creation(isolated, True)).published_revision_id
    args = isolated, rid, "Scout", monkeypatch
    assert not _navigation(*args, audience=True).subjects
    assert _navigation(*args, audience=True, audience_labels=["lab:hidden"]).subjects
