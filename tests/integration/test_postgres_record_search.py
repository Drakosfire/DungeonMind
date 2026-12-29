"""Compare complete ordered search results with the full native reader."""

from functools import partial

import pytest
from psycopg import Cursor

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.errors import SearchReadIntegrityError
from dungeonmind.application.vnext.native_source_access import (
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.search import SearchReadService
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_search_index,
)
from dungeonmind.infrastructure.postgres._selective_fact_cache import SelectiveFactCache
from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
from dungeonmind.infrastructure.postgres.record_search import read_record_search_if_active
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_link_undo import edge
from tests.integration.test_postgres_record_matches import matches
from tests.integration.test_postgres_record_object import _audience_creation, _projection
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "edge", "isolated", "matches"]
pytestmark = pytest.mark.integration


def _compare(
    db, rid, queries, monkeypatch, *, limit=20, excluded=(), descriptors=None, cache=None, **scope
):
    domain, profile = descriptors or _lab_descriptors()
    policy = (
        ExcludeByAssertionIdPolicy("lab.always", frozenset(excluded))
        if excluded
        else AlwaysAdmitPolicy("lab.always")
    )
    projection = _projection(revision_id=rid, **scope)
    access = open_native_text_source_access_context(
        repository=PostgresNativeSourceEvidenceRepository(db),
        space_id=SPACE,
        revision_id=rid,
        domain_contract=domain,
    )
    context = KnowledgeReadContext(
        parsed=access.parsed,
        request=projection,
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=policy,
        source_reader=access.source_view,
    )
    execute = Cursor.execute

    def observe(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            assert "start_at<=" in sql and "end_at>" in sql
            assert "record_id=" in sql or "record_search_keys" in sql
        return execute(conn, sql, *args, **kwargs)

    results = {}
    for query in queries:
        expected = SearchReadService().search_entities(context, query, limit=limit)
        read = partial(
            read_record_search_if_active,
            db,
            space_id=SPACE,
            revision_id=rid,
            query=query,
            fact_cache=cache,
            limit=limit,
            authorize=lambda c, s, r, q, n, expected_query=query: (
                (s, r, q, n) == (SPACE, rid, expected_query, limit)
            ),
            project=lambda pin: RecordAssertionProjection(projection, domain, profile, policy),
            source_projection=lambda _, rows: [row[0] for row in rows],
        )
        with monkeypatch.context() as guard:
            guard.setattr(Cursor, "execute", observe)
            results[query] = read()
            assert results[query] == expected
            with pytest.raises(PermissionError):
                read(limit=limit + 1)
    return results


def test_search_before_link_and_after_withdrawal(admitted, edge, monkeypatch):
    db, receipt, make = admitted
    _, _, read, undo = edge
    key = read.keywords["selection"]
    rid = read().child_revision_id
    _publish(db, make("newer", rid))
    assert not _compare(
        db, receipt.publication_receipt.published_revision_id, ["Scout"], monkeypatch
    )["Scout"].hits
    queries = [
        "Scout",
        "SCOUT guide",
        "scout_scout",
        "  LAB:TITLE  ",
        "lab:reports_to",
        "a\x00Scout",
        "unknown",
        "???",
        key.source_id,
        " " + key.source_id + " ",
    ]
    cache = SelectiveFactCache()
    results = _compare(db, rid, queries, monkeypatch, cache=cache)
    assert _compare(db, rid, queries, monkeypatch, cache=cache) == results
    assert results["Scout"].hits and results["lab:reports_to"].hits
    assert "exact_id" in results[key.source_id].hits[0].match_kinds
    assert not _compare(db, rid, ["Scout"], monkeypatch, limit=0)["Scout"].hits
    undo()
    after = _compare(db, rid, queries, monkeypatch, cache=cache)
    assert not after["lab:reports_to"].hits and after["Scout"].hits


def test_record_search_tokenizes_the_matching_literal_once(admitted, monkeypatch):
    db, receipt, make = admitted
    saved = _publish(db, make("person", receipt.publication_receipt.published_revision_id))
    tokenized = []
    tokenize = record_search_index.tokenize_search_text

    def count(text):
        tokenized.append(text)
        return tokenize(text)

    monkeypatch.setattr(record_search_index, "tokenize_search_text", count)
    results = _compare(db, saved.published_revision_id, ["Scout"], monkeypatch)
    assert results["Scout"].hits
    assert tokenized == ["scout", "Scout"]


def test_warm_search_fetches_only_missing_assertion_bodies(admitted, monkeypatch):
    from dungeonmind.infrastructure.postgres import _assertion_rows

    db, receipt, make = admitted
    saved = _publish(db, make("person", receipt.publication_receipt.published_revision_id))
    cache = SelectiveFactCache()
    bodies_read = []
    fetch = _assertion_rows._fetch_assertion_rows

    def observe(conn, statement, params, *, wire=False):
        rows = fetch(conn, statement, params, wire=wire)
        bodies_read.append(tuple(row["record_id"] for row in rows))
        return rows

    monkeypatch.setattr(_assertion_rows, "_fetch_assertion_rows", observe)
    rid = saved.published_revision_id
    scout = _compare(db, rid, ["Scout"], monkeypatch, cache=cache)["Scout"]
    assert scout.hits
    scout_id = scout.hits[0].admitted_match_assertions[0].assertion_id
    assert bodies_read == [(scout_id,)]
    bodies_read.clear()

    query = "Scout Guide"
    expected = _compare(db, rid, [query], monkeypatch, cache=cache)
    guide_id, = (
        assertion.assertion_id for assertion in expected[query].hits[0].admitted_match_assertions
        if assertion.assertion_id != scout_id
    )
    assert bodies_read == [(guide_id,)]
    bodies_read.clear()
    assert _compare(db, rid, [query], monkeypatch, cache=cache) == expected
    assert bodies_read == []


def test_warm_search_rejects_body_that_does_not_match_selected_seal(admitted, monkeypatch):
    from dungeonmind.domain.errors import PersistenceIntegrityError
    from dungeonmind.infrastructure.postgres import _assertion_rows

    db, receipt, make = admitted
    saved = _publish(db, make("person", receipt.publication_receipt.published_revision_id))
    cache = SelectiveFactCache()
    rid = saved.published_revision_id
    assert _compare(db, rid, ["Scout"], monkeypatch, cache=cache)["Scout"].hits

    fetch = _assertion_rows._fetch_assertion_rows

    def changed_body(conn, statement, params, *, wire=False):
        assert "record_id=ANY" in statement
        rows = fetch(conn, statement, params, wire=wire)
        assert len(rows) == 1
        rows[0]["body"] += b" "
        return rows

    monkeypatch.setattr(_assertion_rows, "_fetch_assertion_rows", changed_body)
    with pytest.raises(PersistenceIntegrityError, match="selected assertion body drift"):
        _compare(db, rid, ["Scout Guide"], monkeypatch, cache=cache)


def test_admission_before_limit(admitted, monkeypatch):
    db, receipt, make = admitted
    rid = receipt.publication_receipt.published_revision_id
    for i in range(3):
        saved = _publish(db, make(f"person-{i}", rid))
        rid = saved.published_revision_id
    hits = _compare(db, rid, ["Scout"], monkeypatch)["Scout"].hits
    assert len(hits) == 3
    excluded = tuple(row.assertion_id for row in hits[0].admitted_match_assertions)
    limited = _compare(db, rid, ["Scout"], monkeypatch, excluded=excluded, limit=1)
    assert limited["Scout"].hits == hits[1:2]


@pytest.mark.parametrize("private_source", [True, False])
def test_search_with_audience_gate(isolated, monkeypatch, private_source):
    saved = _publish(isolated, _audience_creation(isolated, private_source))
    args = isolated, saved.published_revision_id, ["Scout", "lab:title"], monkeypatch
    cache = SelectiveFactCache()
    assert _compare(*args, audience=True, cache=cache, audience_labels=["lab:hidden"])["Scout"].hits
    assert not _compare(*args, audience=True, cache=cache)["Scout"].hits


def test_search_validation_and_snapshot(isolated):
    from tests.integration.conftest import TRUNCATE_SQL
    from tests.integration.record_conversion import convert_fixture
    from tests.unit.test_vnext_cas_publication import genesis_command

    with isolated.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(isolated)
    parent = repo.publish_revision(genesis_command())
    rid = parent.revision.revision_id
    read = partial(
        read_record_search_if_active,
        isolated,
        space_id=SPACE,
        revision_id=rid,
        query="foo",
        limit=1,
        authorize=lambda *_: True,
        project=lambda pin: RecordAssertionProjection(
            _projection(revision_id=rid), *_lab_descriptors(), AlwaysAdmitPolicy("lab.always")
        ),
        source_projection=lambda _, rows: [row[0] for row in rows],
    )
    assert read() is None
    convert_fixture(isolated, parent.revision)
    for changes in [dict(query="  "), dict(limit=-1), dict(limit=True)]:
        with pytest.raises(SearchReadIntegrityError):
            read(**changes)


def test_terms_and_tokens_have_different_match_rules(matches, monkeypatch):
    from dungeonmind.contracts.vnext.projection import ProjectionRequestV2

    match, ids, _, _ = matches
    options = match.keywords
    request = options["request"]
    results = _compare(
        match.args[0],
        request.revision_id,
        ["lab:person", "LAB:CLASS", "person", "strasse", "stra", "First_Raven"],
        monkeypatch,
        descriptors=(options["domain_contract"], options["semantic_profile"]),
        audience=isinstance(request, ProjectionRequestV2),
    )
    assert len(results["lab:person"].hits) == 3
    assert all("term_ref" in hit.match_kinds for hit in results["lab:person"].hits)
    assert len(results["LAB:CLASS"].hits) == 3
    assert not results["person"].hits
    assert [hit.entity.entity_id for hit in results["strasse"].hits] == [ids["second"]]
    assert [hit.entity.entity_id for hit in results["stra"].hits] == [ids["first"]]
    assert len(results["First_Raven"].hits) == 2


@pytest.mark.parametrize("audience", [False, True])
def test_candidate_facts_share_only_exact_metadata(audience):
    from types import SimpleNamespace

    from dungeonmind.infrastructure.postgres.record_neighborhood import _candidate_facts
    from tests.unit.test_vnext_knowledge_read_context import (
        DomainMetadataEntry,
        _assertion_with_metadata,
        _default_metadata,
    )

    def row(assertion_id, payload):
        metadata = _default_metadata(
            domain_metadata=[DomainMetadataEntry(schema="lab:number", payload=payload)]
        )
        body = _assertion_with_metadata(assertion_id, metadata).model_dump(mode="json")
        if audience:
            body["schema_version"] = "dm_assertion_v2"
            del body["metadata"]["standing"]
            body["metadata"]["lifecycle"] = "active"
        return {"record_id": assertion_id, "body": body}

    def query(_sql, params):
        _, kind, ids = params
        assert kind == "entities"
        return SimpleNamespace(
            fetchall=lambda: [{"record_id": key, "body": {"entity_id": key}} for key in ids]
        )

    head = SimpleNamespace(
        space_id="w", revision_id="r", domain_contract_ref=None, semantic_profile_ref=None,
    )
    facts = _candidate_facts(
        SimpleNamespace(execute=query),
        head,
        [row("asrt:one", 1), row("asrt:two", 1), row("asrt:float", 1.0)],
        audience=audience,
    )
    first, repeated, distinct = (
        facts.assertions[key].metadata for key in ("asrt:one", "asrt:two", "asrt:float")
    )
    assert first is repeated
    assert type(first.domain_metadata[0].payload) is int
    assert type(distinct.domain_metadata[0].payload) is float


def test_cached_claim_rechecks_body_and_current_support_role():
    from json import dumps
    from types import SimpleNamespace

    from dungeonmind.domain.errors import PersistenceIntegrityError
    from dungeonmind.infrastructure.postgres._assertion_rows import _AssertionRowCache
    from dungeonmind.infrastructure.postgres.record_neighborhood import _candidate_facts
    from tests.unit.test_vnext_knowledge_read_context import (
        INDEPENDENT_EVIDENCE_GROUPS,
        DomainMetadataEntry,
        EvidenceRefV3,
        _assertion_with_metadata,
        _default_metadata,
    )

    refs = ["ev:a", "ev:b"]
    metadata = _default_metadata(
        evidence_ref_ids=refs,
        domain_metadata=[
            DomainMetadataEntry(
                schema=INDEPENDENT_EVIDENCE_GROUPS,
                payload=[[key] for key in refs],
            )
        ],
    )
    body = _assertion_with_metadata("asrt:one", metadata).model_dump(mode="json", by_alias=True)
    dependencies = {
        "entities": {key: {"entity_id": key} for key in ("priya", "research-team")},
        "evidence": {
            key: EvidenceRefV3(
                evidence_ref_id=key,
                source_artifact_id="doc:one",
                evidence_role="support",
                can_open_source=False,
                can_highlight_span=False,
            ).model_dump(mode="json")
            for key in refs
        },
    }

    def query(sql, args):
        _, kind, ids = args
        return SimpleNamespace(
            fetchall=lambda: [{"record_id": key, "body": dependencies[kind][key]} for key in ids]
        )

    head = SimpleNamespace(
        space_id="w", revision_id="r", domain_contract_ref=None, semantic_profile_ref=None
    )
    cache = SelectiveFactCache()

    def read():
        batch = _AssertionRowCache(cache, (head.space_id, head.revision_id), audience=False)
        rows = [{"record_id": "asrt:one", "body": dumps(body).encode()}]
        batch.load(rows)
        return _candidate_facts(
            SimpleNamespace(execute=query), head, rows, audience=False, assertion_cache=batch
        )

    first = read().assertions["asrt:one"]
    assert read().assertions["asrt:one"] is first
    body["predicate"] = "organization:leads"
    assert read().assertions["asrt:one"].predicate == "organization:leads"
    dependencies["evidence"]["ev:b"]["evidence_role"] = "context"
    with pytest.raises(PersistenceIntegrityError, match="group without support"):
        read()
