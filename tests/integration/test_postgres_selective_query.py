"""Selective query reads use the same exact-pin admission and ordering."""

import pytest

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.entity_reads import EntityClaimsResult, EntityReadService
from dungeonmind.application.vnext.evidence_reads import EvidenceReadService
from dungeonmind.application.vnext.materialization import encode_native_graph_payload
from dungeonmind.application.vnext.native_source_access import (
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.records import ParsedEntity
from dungeonmind.application.vnext.search import SearchReadService
from dungeonmind.contracts.vnext.common import LabelsAllVisibility, ScopeSelector
from dungeonmind.contracts.vnext.domain import Entity, LiteralValue
from dungeonmind.domain.errors import PersistenceIntegrityError, PersistenceUnavailableError
from dungeonmind.infrastructure.postgres.selective_native_sources import (
    open_selective_native_text_source_access_context,
)
from dungeonmind.infrastructure.postgres.selective_query import (
    SelectiveFactCache,
    SelectiveQueryRead,
    open_selective_query,
    open_selective_source_query,
)
from tests.integration import test_postgres_selective_neighborhood as neighborhood
from tests.unit.test_vnext_neighborhood import _literal

selective_graph = neighborhood.selective_graph

pytestmark = pytest.mark.integration


def _source_options(context):
    return dict(
        space_id=context.request.space_id,
        revision_id=context.request.revision_id,
        domain_contract=context.domain_contract,
        audience_labels=context.request.audience_labels,
    )


def _open(database, source, context):
    return open_selective_query(
        database,
        request=context.request,
        domain_contract=context.domain_contract,
        semantic_profile=context.semantic_profile,
        domain_policy=context.domain_policy,
        source_context=source,
    )


@pytest.mark.parametrize("strict_scope", [True, False])
def test_selective_query_matches_search_entities_and_selected_claims(
    pg, selective_graph, strict_scope,
):
    repo, _, ordinary = selective_graph
    if not strict_scope:
        ordinary = type(ordinary)(
            parsed=ordinary.parsed,
            request=ordinary.request.model_copy(update={"scope_selector": ScopeSelector()}),
            domain_contract=ordinary.domain_contract,
            semantic_profile=ordinary.semantic_profile,
            domain_policy=ordinary.domain_policy,
            source_reader=ordinary.source_reader,
        )
    full_source = open_native_text_source_access_context(
        repository=repo, **_source_options(ordinary),
    )
    with _open(pg.database, full_source, ordinary) as inactive:
        assert inactive is None
    neighborhood._publish(pg.database, ordinary)
    source = open_selective_native_text_source_access_context(repo, **_source_options(ordinary))
    assert source is not None

    queries = ("a", "b", "b b", "related", "test:edge", "nothing matches")
    entities = ("b", "a", "missing", "b")
    claims = ("ab", "bd", "be", "missing", "ab")
    with _open(pg.database, source, ordinary) as reader:
        assert reader is not None
        for query in queries:
            assert reader.search_entities(query) == SearchReadService().search_entities(
                ordinary, query,
            )
        assert reader.get_complete_entities(entities) == (
            EntityReadService().get_complete_entities(ordinary, entities)
        )
        assert reader.get_assertions_evidence(claims) == (
            EvidenceReadService().get_assertions_evidence(ordinary, claims)
        )
    with pytest.raises(PersistenceUnavailableError, match="scope is closed"):
        reader.search_entities("b")


def test_claim_projection_matches_complete_claims_without_alias_work(
    pg, selective_graph, monkeypatch,
):
    repo, _, ordinary = selective_graph
    neighborhood._publish(pg.database, ordinary)
    source = open_selective_native_text_source_access_context(repo, **_source_options(ordinary))
    ids = ("b", "missing", "a", "b")
    expected = EntityReadService().get_complete_entities(ordinary, ids)
    projected = tuple(
        EntityClaimsResult(item.identity, item.found, item.assertions, item.completeness)
        for item in expected
    )
    evidence = EvidenceReadService().get_assertions_evidence(ordinary, ("cb", "ab", "cb"))
    original = SelectiveQueryRead._buckets

    def watch(reader, family, keys):
        assert family != "aliases"
        return original(reader, family, keys)

    monkeypatch.setattr(SelectiveQueryRead, "_buckets", watch)
    with _open(pg.database, source, ordinary) as reader:
        assert reader.get_entity_claims(ids) == projected
        retained = reader.retain_complete_facts()
    assert tuple(a.assertion_id for a in projected[0].assertions) == ("ab", "b-title", "cb")
    assert retained.get_entity_claim("b") == projected[0]
    assert retained.get_assertions_evidence(("cb", "ab", "cb")) == evidence
    with pytest.raises(PersistenceIntegrityError, match="was not captured"):
        retained.get_complete_entity("b")


def test_claim_projection_respects_withdrawal_at_acquisition_epoch(pg):
    from dungeonmind.application.vnext._read_artifact import parse_verified_source_rows
    from dungeonmind.application.vnext.initialization import initialize_empty_knowledge_space
    from dungeonmind.application.vnext.native_source_admission import (
        publish_native_text_source_evidence,
    )
    from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
    from dungeonmind.contracts.vnext.projection import ProjectionRequest
    from tests.integration.test_postgres_vnext_native_source_admission import (
        _knowledge,
        _repository,
    )
    from tests.unit.test_vnext_native_source_admission import NOW, _domain, _profile, _request

    repo = _repository(pg)
    domain = _domain().model_copy(update={"claim_modes": ["test:fact"]})
    profile = _profile()
    genesis = initialize_empty_knowledge_space(
        repository=repo,
        space_id="space:selective-source-claims",
        initialization_id="init:selective-source-claims",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    request = _request(
        space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id,
    )
    source = publish_native_text_source_evidence(
        repository=repo, request=request, domain_contract=domain, semantic_profile=profile,
    )
    parent = _knowledge(repo).get_revision(source.space_id, source.published_revision_id)
    assert parent is not None
    assertion = _literal("claim", "a", evidence_id=source.bindings[0].evidence_ref_id)
    assertion = assertion.model_copy(update={
        "metadata": assertion.metadata.model_copy(update={"scope": []}),
    })
    payload = {
        **parent.graph_payload,
        "entities": [Entity(entity_id="a").model_dump(mode="json")],
        "assertions": [assertion.model_dump(mode="json")],
    }
    stored = repo.publish_revision(PublishKnowledgeRevisionCommand(
        space_id=source.space_id,
        parent_revision_id=source.published_revision_id,
        expected_parent_revision_id=source.published_revision_id,
        operation_ids=["op:source-claim"],
        graph_schema=parent.revision.graph_schema,
        graph_payload=payload,
        domain_contract_ref=parent.revision.domain_contract_ref,
        semantic_profile_ref=parent.revision.semantic_profile_ref,
        created_at=NOW.replace(minute=2),
    ))
    projection_request = ProjectionRequest(
        space_id=source.space_id, revision_id=stored.revision.revision_id,
        scope_selector=ScopeSelector(include_unscoped=True),
        standing_selector=[assertion.metadata.standing],
    )
    context = KnowledgeReadContext(
        parsed=parse_verified_source_rows(stored, stored.graph_payload),
        request=projection_request,
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy(policy_id=domain.admission_policy_id),
        source_reader=repo.open_native_source_view(source.space_id),
    )
    from dungeonmind.infrastructure.postgres.selective_read_projection import (
        publish_selective_read_projection,
    )
    publish_selective_read_projection(
        pg.database, space_id=source.space_id, revision_id=stored.revision.revision_id,
    )

    before = open_selective_native_text_source_access_context(repo, **_source_options(context))
    repo.withdraw_native_source(
        space_id=source.space_id, source_artifact_id=source.source_artifact_id,
        source_revision_id=source.source_revision_id,
    )
    after = open_selective_native_text_source_access_context(repo, **_source_options(context))
    for access, expected in ((before, ("claim",)), (after, ())):
        assert access is not None
        with _open(pg.database, access, context) as reader:
            assert reader is not None
            projected, = reader.get_entity_claims(("a",))
            assert projected.found
            assert tuple(item.assertion_id for item in projected.assertions) == expected


def test_selective_query_fails_closed_when_an_incoming_bucket_disappears(pg, selective_graph):
    repo, _, ordinary = selective_graph
    neighborhood._publish(pg.database, ordinary)
    source = open_selective_native_text_source_access_context(repo, **_source_options(ordinary))
    assert source is not None
    with pg.database.transaction() as connection:
        connection.execute(
            "DELETE FROM dungeonmind.selective_read_buckets WHERE family='incoming' AND key='b'"
        )
    with _open(pg.database, source, ordinary) as reader:
        assert reader is not None
        with pytest.raises(PersistenceIntegrityError, match="posting bucket seal mismatch"):
            reader.get_complete_entities(("b",))
        with pytest.raises(PersistenceIntegrityError, match="posting bucket seal mismatch"):
            reader.get_entity_claims(("b",))


def test_one_projection_backs_source_query_and_retained_claim_reads(
    pg, selective_graph, monkeypatch,
):
    repo, _, ordinary = selective_graph
    full_source = open_native_text_source_access_context(
        repository=repo, **_source_options(ordinary),
    )
    options = dict(
        request=ordinary.request,
        resolve_descriptors=lambda *_: (ordinary.domain_contract, ordinary.semantic_profile),
        domain_policy=ordinary.domain_policy,
        source_audience_labels=ordinary.request.audience_labels,
    )
    with open_selective_source_query(repo, **options) as inactive:
        assert inactive is None
    neighborhood._publish(pg.database, ordinary)
    from dungeonmind.infrastructure.postgres import selective_query

    load = selective_query._load_activation
    opens = []

    def track(connection, pin):
        opens.append(pin)
        return load(connection, pin)

    def forbidden(*args, **kwargs):
        pytest.fail("the selective path built the full Graph or reloaded already verified records")

    monkeypatch.setattr(selective_query, "_load_activation", track)
    monkeypatch.setattr(
        "dungeonmind.application.vnext._read_artifact._build_parsed_knowledge_revision_from_records",
        forbidden,
    )
    fetch = selective_query._fetch

    def no_evidence_reload(connection, pin, table, family, keys):
        if table == "selective_read_records" and family == "evidence":
            pytest.fail("query reloaded evidence authenticated by the combined opener")
        return fetch(connection, pin, table, family, keys)

    # The membership loader uses its own module's fetch. Search and claim
    # discovery must use the decoded records from that membership directory.
    monkeypatch.setattr(selective_query, "_fetch", no_evidence_reload)
    with open_selective_source_query(repo, **options) as opened:
        assert opened is not None
        source, reader = opened
        assert source.parsed.evidence_by_id == full_source.parsed.evidence_by_id
        assert source.source_view.epoch == full_source.source_view.epoch
        for query in ("b b", "test:edge", "unknown phrase"):
            assert reader.search_entities(query) == (
                SearchReadService().search_entities(ordinary, query)
            )
        # Separate waves deliberately keep ab and cb in different contexts.
        reader.get_complete_entities(("a",))
        reader.get_complete_entities(("c",))
        retained = reader.retain_complete_facts()
        assert reader.get_entity_claims(("b", "a")) == EntityReadService().get_entity_claims(
            ordinary, ("b", "a"),
        )
    assert opens == [(ordinary.request.space_id, ordinary.request.revision_id)]
    monkeypatch.setattr(selective_query, "_fetch", forbidden)
    ids = ("cb", "ab", "cb")
    assert retained.get_assertions_evidence(ids) == (
        EvidenceReadService().get_assertions_evidence(ordinary, ids)
    )
    assert retained.get_complete_entity("a") == EntityReadService().get_complete_entity(
        ordinary, "a",
    )
    with pytest.raises(PersistenceIntegrityError, match="assertion was not captured"):
        retained.get_assertions_evidence(("bd",))
    with pytest.raises(PersistenceIntegrityError, match="entity was not captured"):
        retained.get_complete_entity("b")

@pytest.fixture
def dense_search(pg, selective_graph):
    repo, parent, context = selective_graph
    pin = context.request.revision_id
    entities = {"topic": Entity(entity_id="topic")}
    assertions = {}
    for rank in range(40):
        subject = f"entity:{rank:02d}"
        entities[subject] = Entity(entity_id=subject)
        # The first wave appears strongest, but its sources are private to the
        # hidden audience. Equal-strength admitted entities resolve by identity.
        for index in range(12 if rank < 8 else 9):
            key = f"assertion:{rank:02d}:{index:02d}"
            template = _literal(key, subject)
            metadata = template.metadata.model_dump(mode="json")
            metadata["evidence_ref_ids"] = []
            if rank < 8:
                metadata["visibility"] = LabelsAllVisibility(labels=["test:hidden"]).model_dump(
                    mode="json"
                )
            values = template.model_dump(mode="json")
            values["metadata"] = metadata
            values["value"] = LiteralValue(value="topic").model_dump(mode="json")
            assertions[key] = type(template).model_validate(values)
    stored = repo.publish_revision(parent.model_copy(update={
        "parent_revision_id": pin,
        "expected_parent_revision_id": pin,
        "operation_ids": ["op:dense"],
        "graph_payload": encode_native_graph_payload(
            entities=entities, assertions=assertions, aliases={}, evidence={},
        ),
    }))
    revision = stored.revision.revision_id
    source = open_native_text_source_access_context(
        repository=repo, **(_source_options(context) | {"revision_id": revision}),
    )
    expected = KnowledgeReadContext(
        parsed=source.parsed, request=context.request.model_copy(update={"revision_id": revision}),
        domain_contract=context.domain_contract, semantic_profile=context.semantic_profile,
        domain_policy=context.domain_policy, source_reader=source.source_view,
    )
    neighborhood._publish(pg.database, expected)
    return source, expected, len(assertions)


@pytest.mark.parametrize("query", ["topic", "topic topic", "test:title"])
def test_dense_bounded_search_matches_order_after_denied_high_rank_entities(
    pg, dense_search, monkeypatch, query,
):
    from dungeonmind.infrastructure.postgres.selective_query import SelectiveQueryRead

    source, context, total = dense_search
    load = SelectiveQueryRead._facts
    pulled = []

    def track(reader, family, identifiers):
        if family == "assertions":
            pulled.extend(identifiers)
        return load(reader, family, identifiers)

    monkeypatch.setattr(SelectiveQueryRead, "_facts", track)
    with _open(pg.database, source, context) as reader:
        assert reader is not None
        expected = SearchReadService().search_entities(context, query, limit=5)
        assert len(expected.hits) == 5
        assert len([hit for hit in expected.hits if hit.entity.entity_id == "topic"]) == (
            1 if query == "topic" else 0
        )
        assert reader.search_entities(query, limit=5) == expected
    assert 96 < len(pulled) < total // 2


def test_dense_bounded_search_rejects_forged_subject_assignment(pg, dense_search):
    source, context, _ = dense_search
    with pg.database.transaction() as connection:
        connection.execute(
            """UPDATE dungeonmind.selective_read_records
            SET value=jsonb_set(value, '{subject_entity_id}', '"entity:00"')
            WHERE family='assertions' AND key='assertion:09:00'"""
        )
    with _open(pg.database, source, context) as reader:
        assert reader is not None
        with pytest.raises(PersistenceIntegrityError, match="subject assignment seal mismatch"):
            reader.search_entities("topic", limit=5)

def test_warm_facts_skip_payload_reads_but_reverify_primary(pg, selective_graph, monkeypatch):
    repo, _, ordinary = selective_graph
    neighborhood._publish(pg.database, ordinary)
    options = dict(
        request=ordinary.request,
        resolve_descriptors=lambda *_: (ordinary.domain_contract, ordinary.semantic_profile),
        domain_policy=ordinary.domain_policy,
        source_audience_labels=ordinary.request.audience_labels,
        fact_cache=SelectiveFactCache(),
    )
    from dungeonmind.infrastructure.postgres import selective_query

    fetch = selective_query._fetch
    loads = []

    def track(connection, pin, table, family, keys):
        if table == "selective_read_records" and keys:
            loads.append((family, tuple(keys)))
        return fetch(connection, pin, table, family, keys)

    monkeypatch.setattr(selective_query, "_fetch", track)
    expected = SearchReadService().search_entities(ordinary, "test:relates")
    assert expected.hits
    for _ in range(2):
        with open_selective_source_query(repo, **options) as opened:
            assert opened is not None
            _, reader = opened
            assert reader.search_entities("test:relates") == expected
    assert sum(family == 'assertions' for family, _ in loads) == 1

    with pg.database.transaction() as connection:
        connection.execute(
            "UPDATE dungeonmind.knowledge_revisions "
            "SET graph_payload = graph_payload || jsonb_build_object('corrupt', true) "
            "WHERE revision_id = %s",
            (ordinary.request.revision_id,),
        )
    with (
        pytest.raises(PersistenceIntegrityError, match="primary revision drift"),
        open_selective_source_query(repo, **options),
    ):
        pytest.fail("warm cache bypassed exact primary verification")


def test_cache_bounds_and_partition_use_current_per_record_seal():
    cache = SelectiveFactCache(max_records=2, max_wire_bytes=3)
    pin = ("s", "r1")
    rows = {name: (ParsedEntity(name), 2) for name in ("a", "b")}
    cache._remember(pin, "entities", rows, {"a": "first", "b": "second"})
    assert cache._read(pin, "entities", ("a", "b"), {"a": "first", "b": "second"}) == {
        "b": ParsedEntity("b"),
    }
    assert not cache._read(pin, "entities", ("b",), {"b": "changed"})
    assert not cache._read(("s", "r2"), "entities", ("b",), {"b": "second"})
    cache._remember(pin, "entities", {"too-large": (ParsedEntity("too-large"), 4)},
                    {"too-large": "large"})
    assert not cache._read(pin, "entities", ("too-large",), {"too-large": "large"})


def test_selective_source_query_schema_factory_receives_the_verified_pin(pg, selective_graph):
    repo, _, ordinary = selective_graph
    neighborhood._publish(pg.database, ordinary)
    schemas = []

    def request_for_schema(schema):
        schemas.append(schema)
        return ordinary.request

    def resolve_descriptors(*_):
        return ordinary.domain_contract, ordinary.semantic_profile

    options = dict(
        request=ordinary.request,
        resolve_descriptors=resolve_descriptors,
        domain_policy=ordinary.domain_policy,
    )
    with open_selective_source_query(
        repo, **options, request_for_schema=request_for_schema
    ) as read:
        assert read is not None
        assert read[1].search_entities("b") == SearchReadService().search_entities(ordinary, "b")
    assert schemas == [ordinary.parsed.graph_schema]
    with (
        pytest.raises(PersistenceIntegrityError, match="factory changed its pin"),
        open_selective_source_query(
            repo,
            **options,
            request_for_schema=lambda _: ordinary.request.model_copy(
                update={"revision_id": "unrelated"}
            ),
        ),
    ):
        pytest.fail("mismatched factory result reached a query")


@pytest.mark.parametrize(
    ("witness", "scope_size", "dense", "denial"),
    [
        ("Q04", 1, False, None), ("Q09", 1, False, None), ("Q04", 47, False, None),
        ("Q09", 46, False, None), ("Q09", 48, False, None), ("Q09", 48, True, None),
        pytest.param("Q09", 48, True, "assertion", id="player-hidden-placements"),
        pytest.param("Q09", 48, True, "evidence", id="player-hidden-evidence"),
        pytest.param("Q09", 48, True, "planned", id="dense-planned-placements"),
        pytest.param("Q09", 48, True, "policy", id="dense-custom-policy-denials"),
        pytest.param("Q09", 48, True, "metadata", id="undeclared-domain-metadata"),
        pytest.param("Q09", 48, False, "fair", id="multipartition-source-fairness"),
        pytest.param("Q09", 1, False, "conflict", id="contradictory-timeline-placement"),
        pytest.param("Q09", 8, False, "passage-priority", id="priority-before-passage-cap"),
        pytest.param("Q09", 8, False, "subject-priority", id="priority-before-subject-cap"),
    ],
)
def test_event_passages_return_verified_label_and_reopen_exact_bytes(
    pg, monkeypatch, witness, scope_size, dense, denial,
):
    from dataclasses import asdict
    from hashlib import sha256
    from time import perf_counter

    from psycopg import Connection

    from dungeonmind.application.vnext._selective_read_proof import source_support_key
    from dungeonmind.application.vnext.event_passage_reads import (
        EventPassageRequest,
        EventPassageSourcePin,
        EventPassageTerms,
    )
    from dungeonmind.application.vnext.initialization import initialize_empty_knowledge_space
    from dungeonmind.application.vnext.native_source_access import open_admitted_native_text
    from dungeonmind.application.vnext.native_source_admission import (
        publish_native_text_source_evidence,
    )
    from dungeonmind.contracts.vnext.common import (
        DomainMetadataEntry,
        DomainTemporalScope,
        KnowledgeStanding,
        LabelsAnyVisibility,
        ScopeBinding,
    )
    from dungeonmind.contracts.vnext.domain import Assertion, AssertionMetadata, EntityRefValue
    from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
    from dungeonmind.contracts.vnext.projection import ProjectionRequest
    from dungeonmind.domain.canonical import canonical_json
    from dungeonmind.infrastructure.postgres import selective_query
    from dungeonmind.infrastructure.postgres.selective_query import read_selective_event_passages
    from dungeonmind.infrastructure.postgres.selective_read_projection import (
        publish_selective_read_projection,
    )
    from dungeonmind.infrastructure.postgres.vnext_sources import (
        PostgresNativeSourceEvidenceRepository,
    )
    from tests.unit.test_vnext_native_source_admission import NOW, _domain, _profile, _request

    repo = PostgresNativeSourceEvidenceRepository(pg.database)
    from dungeonmind.contracts.vnext.domain import SemanticProfileDescriptorV3

    terms = EventPassageTerms(
        placement_predicate="test:on_timeline" if witness == "Q04" else "test.custom:on_timeline",
        label_predicate="test:name",
        observed_claim_mode="test:observed", temporal_schema="test:anchor",
    )
    domain = _domain(visibility_labels=["test:gm"]).model_copy(update={
        "claim_modes": [terms.observed_claim_mode, "test:planned"],
        "scope_axes": ["test:partition"],
        "temporal_extension_schemas": [terms.temporal_schema],
    })
    profile = type(_profile()).model_validate({
        **_profile().model_dump(),
        "predicates": [
            {"term": terms.placement_predicate, "allowed_value_kinds": ["entity_ref"]},
            {"term": terms.label_predicate, "allowed_value_kinds": ["literal"]},
        ],
    })
    if witness == "Q09":
        profile = SemanticProfileDescriptorV3.model_validate({
            **profile.model_dump(),
            "schema_version": "dm_semantic_profile_v3",
            "term_namespaces": ["test", "test.custom"],
            "predicates": [{"term": terms.label_predicate, "allowed_value_kinds": ["literal"]}],
            "open_predicate_namespaces": [
                {"namespace": "test.custom", "allowed_value_kinds": ["entity_ref"]},
            ],
        })
    space = "space:event-passages"
    genesis = initialize_empty_knowledge_space(
        repository=repo, space_id=space, initialization_id="init:events",
        created_at=NOW, domain_contract=domain, semantic_profile=profile,
    )
    body = "Under a violet dawn, the caravan departed." if witness == "Q04" else (
        "Session notes\nThe gate opened beneath the lanterns."
    )
    parent_revision = genesis.published_revision_id
    inaccessible_evidence = []
    if denial == "evidence":
        private_request = _request(
            space_id=space, parent_revision_id=parent_revision,
            admission_id="admit:private", body="GM-only source.",
            visibility=LabelsAnyVisibility(labels=["test:gm"]),
        )
        private = publish_native_text_source_evidence(
            repository=repo, request=private_request, domain_contract=domain,
            semantic_profile=profile,
        )
        parent_revision = private.published_revision_id
        inaccessible_evidence = [private.bindings[0].evidence_ref_id]
    other_sources = []
    other_evidence = []
    for index in range(scope_size - 1):
        other_request = _request(
            space_id=space, parent_revision_id=parent_revision,
            admission_id=f"admit:unseen-{index}", body=f"Unrelated source {index}",
        )
        other = publish_native_text_source_evidence(
            repository=repo, request=other_request, domain_contract=domain,
            semantic_profile=profile,
        )
        parent_revision = other.published_revision_id
        other_evidence.append(other.bindings[0].evidence_ref_id)
        other_sources.append(EventPassageSourcePin(
            source_artifact_id=other.source_artifact_id,
            source_revision_id=other.source_revision_id,
            content_sha256=other_request.expected_body_sha256,
        ))
    source_request = _request(space_id=space, parent_revision_id=parent_revision, body=body)
    encoded = body.encode()
    split = encoded.index(b" ")
    spans = [
        source_request.spans[0].model_copy(update={
            "client_ref": f"part-{index}", "start_byte": start, "end_byte": end,
            "expected_slice_sha256": sha256(encoded[start:end]).hexdigest(),
        })
        for index, (start, end) in enumerate(((0, split), (split, len(encoded))))
    ]
    source_request = source_request.model_copy(update={"spans": spans})
    source = publish_native_text_source_evidence(
        repository=repo, request=source_request, domain_contract=domain, semantic_profile=profile,
    )
    parent = repo.get_revision(space, source.published_revision_id)
    evidence_ids = [binding.evidence_ref_id for binding in source.bindings]
    label = "The Northern Exodus" if witness == "Q04" else "Opening the Ash Gate"
    metadata = AssertionMetadata(
        standing="established", visibility={"kind": "public"}, epistemic_basis="asserted",
        claim_mode=terms.observed_claim_mode,
        temporal_scope=DomainTemporalScope(schema_term=terms.temporal_schema, payload={"day": 1}),
    )
    assertions = [
        Assertion(
            assertion_id="placement", subject_entity_id="event",
            predicate=terms.placement_predicate,
            value=EntityRefValue(entity_id="timeline"),
            metadata=metadata.model_copy(update={"evidence_ref_ids": evidence_ids}),
        ),
        Assertion(
            assertion_id="name", subject_entity_id="event", predicate=terms.label_predicate,
            value=LiteralValue(value=label), metadata=metadata,
        ),
    ]
    filler_entities = []
    if denial in {"passage-priority", "subject-priority"}:
        earlier = min(range(len(other_sources)), key=lambda i: other_sources[i].source_artifact_id)
        assert other_sources[earlier].source_artifact_id < source.source_artifact_id
        for index in range(128 if denial == "subject-priority" else 40):
            entity_id = f"aaa:{index:03}"
            filler_entities.append(entity_id)
            assertions.extend((
                Assertion(
                    assertion_id=f"filler-placement:{index:03}", subject_entity_id=entity_id,
                    predicate=terms.placement_predicate, value=EntityRefValue(entity_id="timeline"),
                    metadata=metadata.model_copy(update={
                        "evidence_ref_ids": [other_evidence[earlier]],
                    }),
                ),
                Assertion(
                    assertion_id=f"filler-name:{index:03}", subject_entity_id=entity_id,
                    predicate=terms.label_predicate, value=LiteralValue(value=f"Other {index}"),
                    metadata=metadata,
                ),
            ))
    if denial == "conflict":
        placement = assertions[0]
        assertions.append(placement.model_copy(update={
            "assertion_id": "other-placement",
            "metadata": placement.metadata.model_copy(update={
                "temporal_scope": DomainTemporalScope(
                    schema_term=terms.temporal_schema, payload={"day": 2},
                ),
            }),
        }))
    if dense:
        for source_index, evidence_id in enumerate(other_evidence):
            for index in range(64):
                assertions.append(Assertion(
                    assertion_id=f"other:{source_index:02}:{index:02}",
                    subject_entity_id="unrelated",
                    predicate=terms.placement_predicate,
                    value=EntityRefValue(entity_id="timeline"),
                    metadata=metadata.model_copy(update={
                        "evidence_ref_ids": [evidence_id, *inaccessible_evidence],
                        "domain_metadata": [
                            DomainMetadataEntry(schema="test:undeclared", payload={}),
                        ] if denial == "metadata" else [],
                        "claim_mode": "test:planned" if denial == "planned"
                        else terms.observed_claim_mode,
                        "visibility": LabelsAllVisibility(labels=["test:gm"])
                        if denial == "assertion" else metadata.visibility,
                    }),
                ))
    if denial == "fair":
        def key(item):
            return source_support_key(item.source_artifact_id, item.source_revision_id)

        early = min(range(len(other_sources)), key=lambda index: key(other_sources[index]))
        assert key(other_sources[early]) < source_support_key(
            source.source_artifact_id, source.source_revision_id,
        )
        for index in range(64):
            assertions.append(Assertion(
                assertion_id=f"partition:{index:02}", subject_entity_id="unrelated",
                predicate=terms.placement_predicate, value=EntityRefValue(entity_id="timeline"),
                metadata=metadata.model_copy(update={
                    "evidence_ref_ids": [other_evidence[early]],
                    "scope": [ScopeBinding(axis="test:partition", value=str(index))],
                }),
            ))
    if denial in {"assertion", "evidence", "planned", "policy", "metadata", "fair", "conflict"}:
        for index in range(40):
            assertions.append(Assertion(
                assertion_id=f"hidden-label:{index:02}",
                subject_entity_id="event",
                predicate=terms.label_predicate,
                value=LiteralValue(value="GM-only conflicting label"),
                metadata=metadata.model_copy(update={
                    "visibility": LabelsAllVisibility(labels=["test:gm"])
                    if denial not in {"policy", "metadata"} else metadata.visibility,
                    "domain_metadata": [
                        DomainMetadataEntry(schema="test:undeclared", payload={}),
                    ] if denial == "metadata" else [],
                }),
            ))
    payload = {
        **parent.graph_payload,
        "entities": [
            Entity(entity_id=key).model_dump(mode="json")
            for key in sorted(("event", "timeline", "unrelated", *filler_entities))
        ],
        "assertions": [item.model_dump(mode="json") for item in sorted(
            assertions, key=lambda item: item.assertion_id,
        )],
    }
    child = repo.publish_revision(PublishKnowledgeRevisionCommand(
        space_id=space, parent_revision_id=source.published_revision_id,
        expected_parent_revision_id=source.published_revision_id,
        operation_ids=["op:event"], graph_schema=parent.revision.graph_schema,
        graph_payload=payload,
        domain_contract_ref=parent.revision.domain_contract_ref,
        semantic_profile_ref=parent.revision.semantic_profile_ref, created_at=NOW,
    ))
    revision = child.revision.revision_id
    publish_selective_read_projection(
        pg.database, space_id=space, revision_id=revision, event_terms=terms,
    )
    projection = ProjectionRequest(
        space_id=space, revision_id=revision, scope_selector=ScopeSelector(
            include_unscoped=True, wildcard_axes=["test:partition"],
        ),
        standing_selector=[KnowledgeStanding.ESTABLISHED],
    )
    source_pin = EventPassageSourcePin(
        source_artifact_id=source.source_artifact_id, source_revision_id=source.source_revision_id,
        content_sha256=source_request.expected_body_sha256,
    )
    request = EventPassageRequest(
        graph_revision_id=revision, sources=(*other_sources, source_pin), terms=terms,
    )

    policy = (
        ExcludeByAssertionIdPolicy(
            domain.admission_policy_id,
            frozenset(item.assertion_id for item in assertions[2:]),
        )
        if denial == "policy" else AlwaysAdmitPolicy(domain.admission_policy_id)
    )

    def read(passage_request):
        return read_selective_event_passages(
            repo, request=projection, passage_request=passage_request, domain_contract=domain,
            semantic_profile=profile, domain_policy=policy,
            source_audience_labels=(),
        )

    if filler_entities:
        from pydantic import ValidationError

        subjects_read = []
        buckets = SelectiveQueryRead._buckets

        def record_subjects(reader, family, keys):
            if family == "subject_assertion_count":
                subjects_read.append(tuple(keys))
            return buckets(reader, family, keys)

        monkeypatch.setattr(SelectiveQueryRead, "_buckets", record_subjects)
        ordinary = read(request)
        assert ordinary == read(request.model_copy(update={"source_priority": ()}))
        assert not ordinary.complete and len(ordinary.passages) == 32
        assert all(row.event_id != "event" for row in ordinary.passages)

        prioritized = request.model_copy(update={"source_priority": (source_pin,)})
        result = read(prioritized)
        assert not result.complete and len(result.passages) == 32
        assert tuple(row.event_id for row in result.passages[:-2]) == tuple(filler_entities[:30])
        assert tuple(row.event_id for row in result.passages[-2:]) == ("event", "event")
        assert result == read(prioritized.model_copy(update={"sources": request.sources[::-1]}))
        if denial == "subject-priority":
            assert subjects_read[0] == tuple(filler_entities)
            assert subjects_read[2] == ("event", *filler_entities[:-1])
        else:
            assert set(subjects_read[0]) == set(subjects_read[2]) == {"event", *filler_entities}

        context = open_native_text_source_access_context(
            repository=repo, space_id=space, revision_id=revision, domain_contract=domain,
        )
        for row in result.passages[-2:]:
            reopened = open_admitted_native_text(context, row.evidence_ref_id)
            assert reopened.status == "available"
            assert (
                reopened.span_start_byte, reopened.span_end_byte, reopened.span_sha256,
            ) == (row.start_byte, row.end_byte, row.slice_sha256)

        wrong_digest = source_pin.model_copy(update={"content_sha256": "0" * 64})
        with pytest.raises(ValidationError, match="outside the exact request scope"):
            read(request.model_copy(update={"source_priority": (wrong_digest,)}))
        with pytest.raises(ValidationError, match="priority pins must be unique"):
            read(request.model_copy(update={"source_priority": (source_pin, source_pin)}))
        return

    fetch = selective_query._fetch
    row_counts = []

    def measure_fetch(*args, **kwargs):
        fetched = fetch(*args, **kwargs)
        row_counts.append((args[3], len(fetched)))
        return fetched

    monkeypatch.setattr(selective_query, "_fetch", measure_fetch)
    execute = Connection.execute
    sql_selects = []

    def measure_sql(connection, query, *args, **kwargs):
        cursor = execute(connection, query, *args, **kwargs)
        if cursor.statusmessage and cursor.statusmessage.startswith("SELECT "):
            sql_selects.append(cursor.rowcount)
        return cursor

    with monkeypatch.context() as metrics:
        metrics.setattr(Connection, "execute", measure_sql)
        started = perf_counter()
        result = read(request)
        first_ms = (perf_counter() - started) * 1000
        cold_rows = row_counts.copy()
        first_selects = tuple(sql_selects)
        sql_selects.clear()
        started = perf_counter()
        assert read(request) == result
        second_ms = (perf_counter() - started) * 1000
        assert tuple(sql_selects) == first_selects
    returned_bytes = len(canonical_json([asdict(row) for row in result.passages]).encode())
    print(
        f"{witness} scope={scope_size} selective_rows={sum(n for _, n in cold_rows)} "
        f"sql_selects={len(first_selects)} sql_returned_rows={sum(first_selects)} "
        f"result_bytes={returned_bytes} first_ms={first_ms:.2f} repeat_ms={second_ms:.2f}"
    )
    assert result.complete is (denial != "fair" and (bool(denial) or not dense))
    if dense and denial is None:
        assert ("source_support_page", 64) in cold_rows
        # The last source is still reached. Some unrelated postings are deliberately unread.
        assert ("assertions", 2017) in cold_rows
    if denial == "conflict":
        assert result.complete
        assert result.passages == ()
        return
    assert [(p.start_byte, p.end_byte) for p in result.passages] == [
        (0, split), (split, len(encoded)),
    ]
    source_context = open_native_text_source_access_context(
        repository=repo, space_id=space, revision_id=revision, domain_contract=domain,
    )
    for passage in result.passages:
        assert (passage.event_id, passage.label, passage.timeline_entity_id) == (
            "event", label, "timeline",
        )
        reopened = open_admitted_native_text(source_context, passage.evidence_ref_id)
        assert reopened.status == "available"
        assert (
            reopened.span_start_byte, reopened.span_end_byte, reopened.span_sha256,
            reopened.body_text,
        ) == (passage.start_byte, passage.end_byte, passage.slice_sha256, body)
    truncated = read(request.model_copy(update={"limit": 1}))
    assert not truncated.complete
    assert truncated.passages == result.passages[:1]
    assert read(request.model_copy(update={"sources": tuple(reversed(request.sources))})) == result
    assert read(request.model_copy(update={"sources": ()})).passages == ()
    with pytest.raises(ValueError, match="Graph pin"):
        read(request.model_copy(update={"graph_revision_id": "wrong"}))
    with pytest.raises(ValueError, match="terms do not match"):
        read(request.model_copy(update={
            "terms": terms.model_copy(update={"observed_claim_mode": "test:planned"}),
        }))
    with pytest.raises(ValueError, match="source pin"):
        read(request.model_copy(update={"sources": (
            source_pin.model_copy(update={"content_sha256": "0" * 64}),
        )}))
    if scope_size == 1:
        with pg.database.transaction() as connection:
            connection.execute(
                """
                UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes = %s
                WHERE space_id = %s AND source_revision_id = %s
                """,
                (b"x" * len(encoded), space, source.source_revision_id),
            )
        with pytest.raises(PersistenceIntegrityError, match="source body digest"):
            read(request)
        with pg.database.transaction() as connection:
            connection.execute(
                """
                UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes = %s
                WHERE space_id = %s AND source_revision_id = %s
                """,
                (encoded, space, source.source_revision_id),
            )
        assert read(request) == result
        head = repo.get_head(space)
        withdrawal_epoch = repo.withdraw_native_source(
            space_id=space,
            source_artifact_id=source.source_artifact_id,
            source_revision_id=source.source_revision_id,
        )
        assert withdrawal_epoch == result.source_authority_epoch + 1
        assert repo.get_head(space) == head
        with pytest.raises(ValueError, match="source pin is unavailable"):
            read(request)


def test_selective_projection_reactivates_v1_atomically(pg, selective_graph, monkeypatch):
    from dungeonmind.application.vnext import _selective_read_proof
    from dungeonmind.application.vnext._selective_read_proof import (
        SOURCE_SUPPORT_DIRECTORY,
        open_selective_read_proof,
    )
    from dungeonmind.application.vnext.event_passage_reads import EventPassageTerms
    from dungeonmind.infrastructure.postgres import selective_read_projection
    from dungeonmind.infrastructure.postgres._selective_revision import _load_activation

    _, _, ordinary = selective_graph
    pin = (ordinary.parsed.space_id, ordinary.parsed.revision_id)

    terms = EventPassageTerms(
        placement_predicate="test:relates", label_predicate="test:title",
        observed_claim_mode="test:fact", temporal_schema="test:anchor",
    )
    legacy = neighborhood._publish(pg.database, ordinary)
    assert neighborhood._publish(pg.database, ordinary) == legacy
    with monkeypatch.context() as limits:
        limits.setattr(_selective_read_proof, "_MAX_EVENT_DIRECTORY_BYTES", 0)
        with pytest.raises(PersistenceUnavailableError, match="directory bytes"):
            selective_read_projection.publish_selective_read_projection(
                pg.database, space_id=pin[0], revision_id=pin[1], event_terms=terms,
            )
        assert neighborhood._publish(pg.database, ordinary) == legacy


    with pg.database.transaction() as connection:
        revision, digest, content = _load_activation(connection, pin)
        proof = open_selective_read_proof(content, expected_sha256=digest, revision=revision)
        assert SOURCE_SUPPORT_DIRECTORY not in proof.buckets
        upgraded = selective_read_projection.publish_selective_read_projection(
            pg.database, space_id=pin[0], revision_id=pin[1], event_terms=terms,
        )
        assert _load_activation(connection, pin)[1] == upgraded
    assert legacy != upgraded
    assert neighborhood._publish(pg.database, ordinary) == upgraded
    with pg.database.transaction() as connection:
        revision, digest, content = _load_activation(connection, pin)
        proof = open_selective_read_proof(content, expected_sha256=digest, revision=revision)
        assert SOURCE_SUPPORT_DIRECTORY in proof.buckets
