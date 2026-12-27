"""Exact citation membership and verified text share one authorized publication read."""

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.errors import (
    KnowledgeReadContextIntegrityError,
    NativeTextSourceAccessIntegrityError,
)
from dungeonmind.application.vnext.native_source_access import (
    list_admitted_native_text_sources,
    open_admitted_native_text,
    open_native_text_source_access_context,
    refresh_native_text_source_access_context,
)
from dungeonmind.domain.errors import PersistenceUnavailableError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_assertion import (
    open_record_assertion_if_active,
    open_record_assertions_if_active,
)
from dungeonmind.infrastructure.postgres.record_source_catalog import read_admitted_record_excerpts
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_assertion import _read
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _audience_creation
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _open(db, rid, aid, **options):
    read = _read(db, rid, aid, **options)
    return open_record_assertion_if_active(*read.args, **read.keywords)


def test_verified_text_and_catalog_on_the_pinned_connection(admitted, monkeypatch):
    db, receipt, make = admitted
    source, rid, ids = _person(admitted)
    _publish(db, make("link", rid, ids["entity-op"]))
    ref = receipt.bindings[0].evidence_ref_id
    repo = PostgresNativeSourceEvidenceRepository(db)
    full = open_native_text_source_access_context(
        repository=repo, space_id=SPACE, revision_id=rid, domain_contract=_lab_descriptors()[0]
    )
    expected = open_admitted_native_text(full, ref)
    catalog = list_admitted_native_text_sources(full, evidence_ref_ids=[ref])
    assert expected.status == "available" and catalog.complete and catalog.sources
    execute = Connection.execute
    connections = set()

    def observe(conn, sql, *args, **kwargs):
        connections.add(conn)
        if "knowledge_record_versions" in str(sql):
            assert "record_id=" in sql
        return execute(conn, sql, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Connection, "execute", observe)
        with _open(db, rid, ids["Scout"]) as selected:
            assert selected.result.available
            access = selected.support
            assert access.revision_id == rid
            assert list_admitted_native_text_sources(access) == catalog
            assert open_admitted_native_text(access, ref) == expected
            assert open_admitted_native_text(access, "other").status == "unavailable"
            excerpts = read_admitted_record_excerpts(access, (ref, "other"), max_bytes=1024)
            assert excerpts is not None and set(excerpts) == {ref}
            excerpt = excerpts[ref]
            assert expected.body_text is not None
            body = expected.body_text.encode("utf-8")
            selected_bytes = body[expected.span_start_byte:expected.span_end_byte]
            assert excerpt.text.encode("utf-8") == selected_bytes
            assert excerpt.source_artifact_id == expected.source_artifact_id
            assert excerpt.proof.source_revision_id == expected.source_revision_id
            assert excerpt.proof.span_id == receipt.bindings[0].span_id
            assert excerpt.proof.slice_sha256 == expected.span_sha256
            assert excerpt.body_sha256 == expected.body_sha256
            assert excerpt.source_authority_epoch == expected.source_authority_epoch
        assert len(connections) == 1
    with pytest.raises(PersistenceUnavailableError, match="closed"):
        open_admitted_native_text(access, ref)
    with pytest.raises(PersistenceUnavailableError, match="closed"):
        read_admitted_record_excerpts(access, (ref,), max_bytes=1024)
    with pytest.raises(KnowledgeReadContextIntegrityError, match="fresh admission"):
        refresh_native_text_source_access_context(repository=repo, context=access)
    # The evidence already existed at the source revision, but the claim did not.
    with _open(db, source, ids["Scout"]) as absent:
        assert not absent.result.available
        assert open_admitted_native_text(absent.support, ref).status == "unavailable"
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with _open(db, rid, ids["Scout"]) as withdrawn:
        assert not withdrawn.result.available
        assert not list_admitted_native_text_sources(withdrawn.support).sources
        assert open_admitted_native_text(withdrawn.support, ref).status == "unavailable"
        assert read_admitted_record_excerpts(withdrawn.support, (ref,), max_bytes=1024) == {}


@pytest.mark.parametrize("private_source", [True, False])
def test_hidden_claim_or_source_cannot_grant_membership(isolated, private_source):
    command = _audience_creation(isolated, private_source)
    saved = _publish(isolated, command)
    rid = saved.published_revision_id
    aid = next(r.durable_id for r in saved.results if r.client_op_id == "title")
    with _open(isolated, rid, aid, audience=True, audience_labels=["lab:hidden"]) as visible:
        ref = visible.result.evidence[0].evidence_ref_id
        assert open_admitted_native_text(visible.support, ref).status == "available"
    with _open(isolated, rid, aid, audience=True) as hidden:
        assert not hidden.result.available
        assert not hidden.support.parsed.evidence_by_id
        assert open_admitted_native_text(hidden.support, ref).status == "unavailable"
        assert read_admitted_record_excerpts(hidden.support, (ref,), max_bytes=1024) == {}
    with _batch(isolated, rid, ("missing", aid), audience=True) as batch:
        assert not any(row.available for row in batch.results)
        assert not batch.support.parsed.evidence_by_id
        assert open_admitted_native_text(batch.support, ref).status == "unavailable"


def test_open_checks_source_bytes(admitted):
    db, receipt, _ = admitted
    _, rid, ids = _person(admitted)
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        conn.execute("UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes='other'")
    with _open(db, rid, ids["Scout"]) as selected:
        assert selected.result.available
        with pytest.raises(NativeTextSourceAccessIntegrityError):
            open_admitted_native_text(selected.support, receipt.bindings[0].evidence_ref_id)


def _batch(db, rid, keys, **options):
    read = _read(db, rid, keys, **options)
    kwargs = read.keywords.copy()
    kwargs["assertion_ids"] = kwargs.pop("assertion_id")
    return open_record_assertions_if_active(db, **kwargs)


def test_ordered_grant_has_one_admitted_membership(admitted, monkeypatch):
    db, receipt, make = admitted
    _, rid, ids = _person(admitted)
    _publish(db, make("link", rid, ids["entity-op"]))
    keys = (ids["Guide"], "absent", ids["Scout"])
    expected = tuple(_read(db, rid, key)() for key in keys)
    ref = receipt.bindings[0].evidence_ref_id
    execute = Connection.execute
    connections, selected = set(), []

    def observe(conn, sql, *args, **kwargs):
        connections.add(conn)
        if "knowledge_record_versions" in str(sql):
            assert "record_id=" in sql
            selected.append(args[0][1])
        return execute(conn, sql, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", observe)
    with _batch(db, rid, keys) as batch:
        assert batch.results == expected
        assert [result.available for result in batch.results] == [True, False, True]
        assert tuple(batch.support.parsed.evidence_by_id) == (ref,)
        assert open_admitted_native_text(batch.support, ref).status == "available"
    assert len(connections) == 1
    assert selected == [list(keys), "entities", "evidence"]
    with pytest.raises(PersistenceUnavailableError, match="closed"):
        open_admitted_native_text(batch.support, ref)


def test_grant_requires_exact_order_before_any_fact_selection(admitted):
    db, _, _ = admitted
    _, rid, ids = _person(admitted)
    keys = (ids["Guide"], ids["Scout"])
    read = _read(db, rid, keys)
    options = read.keywords.copy()
    del options["assertion_id"]
    options["project"] = lambda _: pytest.fail("unauthorized projection")
    with pytest.raises(PermissionError), open_record_assertions_if_active(
        db, assertion_ids=keys[::-1], **options
    ):
        pytest.fail("reordered grant")
    for invalid in ((), ("",), keys + keys):
        with pytest.raises(ValueError, match="distinct"), _batch(db, rid, invalid):
            pytest.fail("invalid grant")
