"""Compare exact entity reads with the retained full native reader."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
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
from dungeonmind.domain.errors import PersistenceUnavailableError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres._selective_fact_cache import SelectiveFactCache
from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
from dungeonmind.infrastructure.postgres.record_entity import (
    read_record_entity_claims_if_active,
    read_record_entity_if_active,
)
from dungeonmind.infrastructure.postgres.record_head import read_retained_record_metadata_if_active
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _audience_creation, _projection
from tests.integration.test_postgres_vnext_deletion import _graph
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _read(db, rid, entity, *, complete=True, full=False, cache=None, **scope):
    request = _projection(revision_id=rid, **scope)
    domain, profile = _lab_descriptors()
    policy = AlwaysAdmitPolicy("lab.always")
    if full:
        access = open_native_text_source_access_context(
            repository=PostgresNativeSourceEvidenceRepository(db),
            space_id=SPACE,
            revision_id=rid,
            domain_contract=domain,
        )
        context = KnowledgeReadContext(
            parsed=access.parsed,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
            domain_policy=policy,
            source_reader=access.source_view,
        )
        reader = EntityReadService()
        if isinstance(entity, tuple):
            return reader.get_entity_claims(context, entity)
        return (reader.get_complete_entity if complete else reader.get_entity)(context, entity)
    if isinstance(entity, tuple):
        return read_record_entity_claims_if_active(
            db,
            space_id=SPACE,
            revision_id=rid,
            entity_ids=entity,
            fact_cache=cache,
            authorize=lambda _, s, r, keys: (s, r, keys) == (SPACE, rid, entity),
            project=lambda pin: RecordAssertionProjection(request, domain, profile, policy),
            source_projection=lambda _, rows: [row[0] for row in rows],
        )
    return read_record_entity_if_active(
        db,
        space_id=SPACE,
        revision_id=rid,
        entity_id=entity,
        complete=complete,
        authorize=lambda conn, space, rev, selected: (space, rev, selected) == (SPACE, rid, entity),
        project=lambda pin: RecordAssertionProjection(request, domain, profile, policy),
        source_projection=lambda _, rows: [row[0] for row in rows],
    )


@pytest.mark.parametrize("complete", [False, True])
def test_pinned_entity_before_and_after_link(admitted, complete, monkeypatch):
    db, receipt, make = admitted
    source, rid, ids = _person(admitted)
    entity = ids["entity-op"]
    link = _publish(db, make("link", rid, entity))
    child = link.published_revision_id
    read = partial(_read, db, complete=complete)
    execute = Connection.execute

    def observe(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            assert "start_at<=" in sql and "end_at>" in sql
            assert any(k in sql for k in ("record_id=", "subject_entity_id", "body->>'entity_id'"))
            if not complete:
                assert "kind='aliases'" not in sql and "body#>>'{value,entity_id}'" not in sql
        return execute(conn, sql, *args, **kwargs)

    for pin, key in (
        (source, entity),
        (rid, entity),
        (child, entity),
        (child, "ent:alice"),
        (child, "missing"),
    ):
        expected = read(pin, key, full=True)
        with monkeypatch.context() as guard:
            guard.setattr(Connection, "execute", observe)
            assert read(pin, key) == expected
    assert read(child, entity).assertions
    assert not read(source, entity).found
    keys = (entity, "ent:missing", entity)
    cache = SelectiveFactCache()
    assert read(child, keys, cache=cache) == read(child, keys, full=True)
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    assert read(child, keys, cache=cache) == read(child, keys, full=True)
    after = read(child, entity)
    assert after == read(child, entity, full=True) and not after.assertions


def test_retained_reads_share_transport_and_reacquire_source_authority(admitted, monkeypatch):
    db, receipt, _ = admitted
    _, rid, ids = _person(admitted)
    domain, profile = _lab_descriptors()
    request = _projection(revision_id=rid)
    policy = AlwaysAdmitPolicy("lab.always")
    connections = []
    allowed = True

    def authorize(conn, space, revision, *_selection):
        connections.append(conn)
        read_only = conn.execute("SHOW transaction_read_only").fetchone()
        assert read_only["transaction_read_only"] == "on"
        assert conn.execute("SHOW transaction_isolation").fetchone()[
            "transaction_isolation"
        ] == "repeatable read"
        return allowed and (space, revision) == (SPACE, rid)

    head = partial(
        read_retained_record_metadata_if_active,
        db,
        space_id=SPACE,
        revision_id=rid,
        authorize=authorize,
    )
    claims = partial(
        read_record_entity_claims_if_active,
        db,
        space_id=SPACE,
        revision_id=rid,
        entity_ids=(ids["entity-op"],),
        authorize=authorize,
        project=lambda _: RecordAssertionProjection(request, domain, profile, policy),
        source_projection=lambda _, rows: [row[0] for row in rows],
        fact_cache=SelectiveFactCache(),
    )
    opened = []
    connect = db.connect

    def track():
        conn = connect()
        opened.append(conn)
        return conn

    monkeypatch.setattr(db, "connect", track)
    repo = PostgresNativeSourceEvidenceRepository(db)
    with db.reuse_record_read_connection():
        assert repo.get_head(SPACE).head_revision_id == rid
        view = repo.open_native_source_view(SPACE)
        before = head()
        assert before is not None and claims()[0].assertions
        assert view.epoch == before.source_epoch
        assert opened == [connections[0]]
        repo.withdraw_native_source(
            space_id=SPACE,
            source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
        )
        assert len(opened) > 1 and all(conn.closed for conn in opened[1:])
        after_write = len(opened)
        after = head()
        assert after is not None and after.source_epoch > before.source_epoch
        assert repo.open_native_source_view(SPACE).epoch == after.source_epoch
        assert not claims()[0].assertions
        allowed = False
        with pytest.raises(PermissionError):
            claims()
        assert repo.get_head(SPACE).head_revision_id == rid
        assert len(opened) == after_write
        assert len(connections) == 5 and all(conn is connections[0] for conn in connections)
    assert connections[0].closed
    allowed = True
    assert head() == after
    assert connections[-1] is not connections[0]


def test_head_checks_see_new_publications_and_respect_read_scope_owner(admitted):
    db, receipt, _ = admitted
    repo = PostgresNativeSourceEvidenceRepository(db)
    with db.reuse_record_read_connection():
        initial = receipt.publication_receipt.published_revision_id
        assert repo.get_head(SPACE).head_revision_id == initial
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(copy_context().run, repo.get_head, SPACE)
            with pytest.raises(PersistenceUnavailableError, match="another thread"):
                future.result()
        with db._retained_record_snapshot() as snapshot:
            # A nested check cannot commit or replace the caller's snapshot.
            before = snapshot.execute("SELECT transaction_timestamp() AS ts").fetchone()
            _, rid, _ = _person(admitted)
            assert repo.get_head(SPACE).head_revision_id == rid
            assert snapshot.execute("SELECT transaction_timestamp() AS ts").fetchone() == before
        assert repo.get_head(SPACE).head_revision_id == rid


def test_converted_alias_loop_and_incoming_endpoint(isolated):
    db = isolated
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo, rid = _graph(SimpleNamespace(database=db))
    root = repo.get_revision(SPACE, rid)
    assert _read(db, rid, "ent:alice") is None
    expected = _read(db, rid, "ent:alice", full=True)
    convert_fixture(db, root.revision)
    actual = _read(db, rid, "ent:alice")
    keys = ("ent:alice", "ent:missing", "ent:bob", "ent:alice")
    assert _read(db, rid, keys) == _read(db, rid, keys, full=True)
    with pytest.raises(PermissionError):
        read_record_entity_claims_if_active(
            db,
            space_id=SPACE,
            revision_id=rid,
            entity_ids=keys,
            authorize=lambda *_: 1,
            project=lambda *_: pytest.fail("denied"),
            source_projection=lambda *_: pytest.fail("denied"),
        )
    assert actual == expected
    assert actual.work.alias_candidates == 1
    assert actual.work.incoming_entity_ref_candidates == 2
    assert actual.work.outgoing_entity_ref_candidates == 2
    with pytest.raises(PermissionError):
        read_record_entity_if_active(
            db,
            space_id=SPACE,
            revision_id="absent",
            entity_id="other",
            complete=True,
            authorize=lambda *_: 1,
            project=lambda *_: pytest.fail("denied"),
            source_projection=lambda *_: pytest.fail("denied"),
        )


@pytest.mark.parametrize("private_source", [True, False])
def test_audience_entity_matches_full_reader(isolated, private_source):
    saved = _publish(isolated, _audience_creation(isolated, private_source))
    entity = next(row.durable_id for row in saved.results if row.client_op_id == "entity-op")
    read = partial(_read, isolated, saved.published_revision_id, entity, audience=True)
    assert read() == read(full=True) and not read().assertions
    visible = read(audience_labels=["lab:hidden"])
    assert visible.assertions and visible == read(full=True, audience_labels=["lab:hidden"])

    for labels in ([], ["lab:hidden"]):
        batch = partial(
            _read,
            isolated,
            saved.published_revision_id,
            (entity,),
            audience=True,
            **({"audience_labels": labels} if labels else {}),
        )
        assert batch() == batch(full=True)
