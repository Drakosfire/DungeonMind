"""Scope every stage of free-text resolution to the same visible record projection."""

from dataclasses import replace
from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.builder import NATIVE_AUDIENCE_GRAPH_SCHEMA
from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.application.vnext.initialization import initialize_empty_knowledge_space
from dungeonmind.application.vnext.materialization import NATIVE_VNEXT_GRAPH_SCHEMA
from dungeonmind.application.vnext.records import ParsedLiteralValue
from dungeonmind.contracts.vnext.common import (
    DomainMetadataEntry,
    DomainTemporalScope,
    ScopeBinding,
)
from dungeonmind.contracts.vnext.domain import LiteralValue, SemanticProfilePredicate, TermRefValue
from dungeonmind.contracts.vnext.prospective import ProspectiveKnowledgeContributionV2
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_display_backfill,
)
from dungeonmind.infrastructure.postgres.record_add import RecordAddCommand
from dungeonmind.infrastructure.postgres.record_facts import (
    RecordFactQuery,
    read_visible_record_facts,
)
from dungeonmind.infrastructure.postgres.record_matches import (
    RecordMatchQuery,
    read_visible_record_matches,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_object import _projection, _reader
from tests.integration.test_postgres_record_only_storage import _migrate
from tests.unit.test_vnext_cas_publication import NOW, SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors, _meta
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_prospective_publication import (
    _accepted,
    _assertion,
    _contribution,
    _entity,
    _publication,
)

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture(params=[False, True])
def matches(isolated, request):
    db = isolated
    audience, multi_scope_detail = (
        request.param if isinstance(request.param, tuple) else (request.param, False)
    )
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(db)
    domain, profile = _lab_descriptors()
    domain.domain_metadata_schemas.extend(("lab:fact_root", "lab:other_metadata"))
    domain.temporal_extension_schemas.append("lab:time")
    profile.predicates.extend(
        [
            SemanticProfilePredicate(term="lab:class", allowed_value_kinds=["term_ref"]),
            SemanticProfilePredicate(term="lab:detail", allowed_value_kinds=["literal"]),
        ]
    )
    rid = initialize_empty_knowledge_space(
        repository=repo,
        space_id=SPACE,
        initialization_id="init",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
        graph_schema=NATIVE_AUDIENCE_GRAPH_SCHEMA if audience else NATIVE_VNEXT_GRAPH_SCHEMA,
    ).published_revision_id
    convert_fixture(db, repo.get_revision(SPACE, rid).revision)
    source = RecordSourceCommand(
        _request(space_id=SPACE, parent_revision_id=rid), domain, profile, lambda *_: True
    )
    intent = source.prepare(db)
    source.dispatch(db, intent)
    receipt = source.read(db, intent)
    rid = receipt.publication_receipt.published_revision_id
    ids = {}
    for label, name in (("first", "Straße"), ("second", "Strasse"), ("other", "Raven")):
        items = [_entity()]
        for key, value in (
            ("title", LiteralValue(value=name)),
            ("class", TermRefValue(term="lab:person")),
            ("detail", LiteralValue(value={"detail": label} if label == "other" else label)),
        ):
            item = _assertion(item_id=key, client_op_id=key, predicate="lab:" + key, value=value)
            metadata = _meta(receipt.bindings[0].evidence_ref_id)
            if key in {"title", "class"} and label in {"first", "second"}:
                term = "lab:fact_root" if label == "first" else "lab:other_metadata"
                metadata = metadata.model_copy(update={"domain_metadata": [
                    DomainMetadataEntry(schema=term, payload={"schema": "lab:fact_root"})
                ]})
            if label == "first" and key == "title":
                metadata = metadata.model_copy(update={
                    "temporal_scope": DomainTemporalScope(schema="lab:time", payload={"day": 1}),
                })
            if multi_scope_detail and label == "other" and key == "detail":
                metadata = metadata.model_copy(update={
                    "scope": [*metadata.scope, ScopeBinding(axis="lab:scope", value="two")]
                })
            items.append(item.model_copy(update={"metadata": metadata}))
        contribution = _contribution(items)
        if audience:
            data = contribution.model_dump(mode="json")
            data["schema_version"] = "dm_prospective_knowledge_contribution_v2"
            for item in data["items"][1:]:
                item["metadata"].pop("standing")
                item["metadata"]["lifecycle"] = "active"
            contribution = ProspectiveKnowledgeContributionV2.model_validate(data)
        command = RecordAddCommand(
            contribution=contribution,
            dispositions=tuple(_accepted(*(i.item_id for i in items))),
            publication=replace(_publication(rid), operation_ids=(label,)),
            publication_id=label,
            domain_contract=domain,
            semantic_profile=profile,
            source=source,
            source_intent=intent,
            authorize=lambda *_: True,
        )
        _, read = _reader(db, command, _projection(audience))
        person = read()
        rid = person.current_revision_id
        ids[label] = person.entity_id
        ids[label + "_title"] = next(
            a.assertion_id for a in person.assertions if a.predicate == "lab:title"
        )
    query = RecordMatchQuery("Ask STRASSE", "lab:title", "lab:class", "lab:detail")
    projection = _projection(audience, revision_id=rid)
    match = partial(
        read_visible_record_matches,
        db,
        query=query,
        request=projection,
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda _, rows: [r[0] for r in rows],
        authorize=lambda conn, key, scope: key == query and scope == projection,
        detail_subjects=lambda names: (
            frozenset(i for i, _ in names) if len(names) > 1 else frozenset()
        ),
    )
    return match, ids, repo, receipt


def test_scoped_matches_no_full_export(matches, monkeypatch):
    match, ids, _, _ = matches
    execute = Connection.execute
    selections = []

    def capture(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            assert "record_string_words" in sql or "ANY(" in sql
            if "subject_entity_id" in sql:
                selections.append(args[0])
        return execute(conn, sql, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", capture)
    result = match()
    a, b = ids["first"], ids["second"]
    assert set(result.names) == {(a, "Straße"), (b, "Strasse")}
    assert set(result.terms) == {(a, "lab:person"), (b, "lab:person")}
    assert set(result.details) == {(a, "first"), (b, "second")}
    assert selections == [
        (SPACE, sorted([a, b]), "lab:class", "term_ref"),
        (SPACE, sorted([a, b]), "lab:detail", "literal"),
    ]
    selections.clear()
    restricted = match(
        domain_policy=ExcludeByAssertionIdPolicy("lab.always", frozenset({ids["second_title"]}))
    )
    assert restricted.names == ((a, "Straße"),) and not restricted.details
    assert selections == [(SPACE, [a], "lab:class", "term_ref")]


def test_exact_query_and_source_scope(matches):
    match, ids, repo, receipt = matches
    with pytest.raises(PermissionError):
        match(query=replace(match.keywords["query"], detail_predicate="lab:title"))
    with pytest.raises(PermissionError):
        match(detail_subjects=lambda _: frozenset({ids["other"]}))
    with pytest.raises(KnowledgeStaleParentRevisionError):
        match(
            request=match.keywords["request"].model_copy(update={"revision_id": "stale"}),
            authorize=lambda *_: True,
        )
    hidden = match(
        source_projection=lambda _, rows: [
            r[0].model_copy(update={"status": "retracted"}) for r in rows
        ],
        detail_subjects=lambda _: pytest.fail("no admitted names"),
    )
    assert not (hidden.names or hidden.details or hidden.terms)

    def withdraw(names):
        repo.withdraw_native_source(
            space_id=SPACE,
            source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
        )
        return frozenset(subject for subject, _ in names)

    original = match(detail_subjects=withdraw)
    assert len(original.details) == 2
    after = match()
    assert after.head.source_epoch > original.head.source_epoch
    assert not (after.names or after.terms or after.details)


def test_projected_facts_and_scope_witnesses(matches):
    match, ids, _, _ = matches
    query = RecordFactQuery(
        frozenset({"lab:title"}),
        "lab:class",
        frozenset(),
        frozenset({"lab:detail"}),
        frozenset(),
        "lab:scope",
    )
    options = dict(match.keywords)
    del options["detail_subjects"]
    options.update(query=query, authorize=lambda _, q, p: q == query and p == options["request"])
    read = partial(read_visible_record_facts, *match.args, **options)
    result = read()
    assert result.scopes == {"one"}
    assert len(result.assertions) == 6
    assert {a.predicate for a in result.assertions} == {"lab:title", "lab:detail"}
    hidden = read(
        domain_policy=ExcludeByAssertionIdPolicy("lab.always", frozenset({ids["second_title"]}))
    )
    assert {a.subject_entity_id for a in hidden.assertions} == {ids["first"], ids["other"]}
    with pytest.raises(PermissionError):
        read(query=replace(query, subjects=frozenset({ids["first"]})))
    with pytest.raises(KnowledgeStaleParentRevisionError):
        read(
            request=options["request"].model_copy(update={"revision_id": "stale"}),
            authorize=lambda *_: True,
        )
    query = replace(query, predicates=frozenset(), terms=frozenset({"lab:person"}))
    terms = read(query=query)
    assert len(terms.assertions) == 6
    assert {a.predicate for a in terms.assertions} == {"lab:class", "lab:detail"}
    query = replace(query, terms=frozenset())
    scopes_only = read(query=query)
    assert not scopes_only.assertions and scopes_only.scopes == {"one"}
    query = replace(query, subjects=frozenset({ids["first"]}))
    pinned = read(query=query)
    assert len(pinned.assertions) == 1 and pinned.assertions[0].subject_entity_id == ids["first"]
    withdrawn = read(
        query=query,
        source_projection=lambda _, rows: [
            r[0].model_copy(update={"status": "retracted"}) for r in rows
        ],
    )
    assert not withdrawn.scopes and not withdrawn.assertions


def test_fact_metadata_filters_roots_before_admission(matches, monkeypatch):
    from dungeonmind.infrastructure.postgres import record_facts

    match, ids, repo, receipt = matches
    query = RecordFactQuery(
        frozenset({"lab:title"}), "lab:class", frozenset({"lab:person"}),
        frozenset({"lab:detail"}), frozenset(), "lab:scope",
        scope_output="multiple_scope_details", root_metadata_schema="lab:fact_root",
    )
    options = dict(match.keywords)
    del options["detail_subjects"]
    options.update(query=query, authorize=lambda _, q, p: q == query and p == options["request"])
    read = partial(read_visible_record_facts, *match.args, **options)
    candidate_counts = []
    admit = record_facts._admit_rows

    def count(conn, head, rows, *args, **kwargs):
        candidate_counts.append(len(rows))
        return admit(conn, head, rows, *args, **kwargs)

    monkeypatch.setattr(record_facts, "_admit_rows", count)
    result = read()
    assert candidate_counts == [2, 1, 0]
    assert {claim.subject_entity_id for claim in result.assertions} == {ids["first"]}
    predicates = {claim.predicate for claim in result.assertions}
    assert predicates == {"lab:title", "lab:class", "lab:detail"}
    assert not result.scopes

    query = replace(query, root_metadata_schema=None, details=frozenset())
    candidate_counts.clear()
    control = read(query=query)
    assert candidate_counts == [6]
    assert [a for a in control.assertions if a.subject_entity_id == ids["first"]] == [
        a for a in result.assertions if a.predicate != "lab:detail"
    ]

    query = replace(query, root_metadata_schema="lab:fact_root")
    repo.withdraw_native_source(
        space_id=SPACE, source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    after = read(query=query)
    assert after.head.source_epoch > result.head.source_epoch
    assert not after.assertions


@pytest.mark.parametrize("text_projection", [False, True])
def test_fact_root_subjects_constrain_roots_and_keep_details(matches, monkeypatch, text_projection):
    from dungeonmind.infrastructure.postgres import record_facts

    match, ids, repo, receipt = matches
    query = RecordFactQuery(
        frozenset({"lab:title"}), "lab:class", frozenset({"lab:person"}),
        frozenset({"lab:detail"}), frozenset({ids["other"]}), "lab:scope",
        scope_output="multiple_scope_details",
        root_subjects=frozenset({ids["first"]}),
        literal_text_predicates=frozenset({"lab:title"}) if text_projection else None,
    )
    options = dict(match.keywords)
    del options["detail_subjects"]
    options.update(query=query, authorize=lambda _, q, p: q == query and p == options["request"])
    read = partial(read_visible_record_facts, *match.args, **options)
    roots_sent = []
    select = record_facts._fact_root_rows

    def count(*args, **kwargs):
        rows = select(*args, **kwargs)
        roots_sent.append(len(rows))
        return rows

    monkeypatch.setattr(record_facts, "_fact_root_rows", count)
    scoped = read()
    assert roots_sent == [2]
    assert {(a.subject_entity_id, a.predicate) for a in scoped.assertions} == {
        (ids["first"], "lab:title"),
        (ids["first"], "lab:class"),
        (ids["first"], "lab:detail"),
        (ids["other"], "lab:detail"),
    }
    assert next(a.value.value for a in scoped.assertions if a.predicate == "lab:title") == "Straße"
    with pytest.raises(PermissionError):
        read(query=replace(query, root_subjects=frozenset({ids["second"]})))

    query = replace(query, root_subjects=frozenset())
    no_roots = read(query=query)
    assert roots_sent == [2, 0]
    assert {(a.subject_entity_id, a.predicate) for a in no_roots.assertions} == {
        (ids["other"], "lab:detail"),
    }
    query = replace(query, root_subjects=frozenset({f" {ids['first']} "}))
    assert read(query=query) == no_roots
    with pytest.raises(ValueError, match="expected exact root subjects"):
        read(query=replace(query, root_subjects=frozenset({"   "})))

    query = replace(query, details=frozenset(), scope_output="inventory")
    inventory = read(query=query)
    assert not inventory.assertions and inventory.scopes == {"one"}

    query = replace(query, root_subjects=frozenset({ids["first"]}))
    repo.withdraw_native_source(
        space_id=SPACE, source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    withdrawn = read(query=query)
    assert withdrawn.head.source_epoch > scoped.head.source_epoch
    assert not withdrawn.assertions and not withdrawn.scopes


def test_fact_literal_projection_preserves_metadata_and_authority(matches, monkeypatch):
    from dungeonmind.infrastructure.postgres import record_facts

    match, ids, repo, receipt = matches
    db, = match.args
    query = RecordFactQuery(
        frozenset({"lab:title", "lab:detail", "lab:class"}), "lab:class", frozenset(),
        frozenset(), frozenset(), "lab:scope", scope_output="multiple_scope_details",
    )
    options = dict(match.keywords)
    del options["detail_subjects"]
    options.update(query=query, authorize=lambda _, q, p: q == query and p == options["request"])
    read = partial(read_visible_record_facts, db, **options)
    ordinary = read()

    query = replace(query, literal_text_predicates=frozenset({"lab:title"}))
    fallback = read(query=query)
    assert fallback.assertions == tuple(
        replace(a, value=ParsedLiteralValue(value=None, canonical_json_text="null"))
        if a.predicate == "lab:detail" else a
        for a in ordinary.assertions
    )
    wider = replace(query, literal_text_predicates=frozenset({"lab:title", "lab:detail"}))
    query = wider
    wide_fallback = read(query=query)
    assert wider.literal_text_predicates == {"lab:title", "lab:detail"}
    without_object_value = [
        a for a in wide_fallback.assertions if a.predicate == "lab:detail"
        and isinstance(a.value, ParsedLiteralValue) and a.value.value is None
    ]
    assert [a.subject_entity_id for a in without_object_value] == [ids["other"]]
    query = replace(query, literal_text_predicates=frozenset({"lab:title"}))

    parse = record_facts._parse_display_rows
    projected_counts = []

    def count(rows, *, audience, defer_payload_hash):
        assert defer_payload_hash is True
        projected_counts.append(sum(row["projection"] is not None for row in rows))
        return parse(rows, audience=audience, defer_payload_hash=defer_payload_hash)

    monkeypatch.setattr(record_facts, "_parse_display_rows", count)
    upgrade = _migrate(db, "upgrade", "0057_record_display_projection")
    assert upgrade.returncode == 0, upgrade.stderr
    try:
        assert read(query=query) == fallback
        assert projected_counts == [0]
        batch = record_display_backfill.backfill_display_batch(db, space=SPACE, limit=1)
        assert batch.inserted == 1
        assert read(query=query) == fallback
        assert projected_counts[-1] == 1
        batch = record_display_backfill.backfill_display_batch(db, space=SPACE, limit=50)
        assert batch.inserted == 8
        assert read(query=query) == fallback
        assert projected_counts[-1] == 9

        query = wider
        assert read(query=query) == wide_fallback
        count_before_policy = len(projected_counts)
        hidden = read(
            query=query,
            domain_policy=ExcludeByAssertionIdPolicy("lab.always", frozenset({ids["first_title"]})),
        )
        assert hidden.assertions == tuple(
            a for a in wide_fallback.assertions if a.assertion_id != ids["first_title"]
        )
        assert len(projected_counts) == count_before_policy

        repo.withdraw_native_source(
            space_id=SPACE, source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
        )
        result = read(query=query)
        assert result.head.source_epoch > fallback.head.source_epoch
        assert not result.assertions
    finally:
        downgrade = _migrate(db, "downgrade", "0053_direct_record_retirement")
        assert downgrade.returncode == 0, downgrade.stderr


@pytest.mark.parametrize("matches", [(False, True), (True, True)], indirect=True)
def test_multiple_scope_details_preserve_admission_without_scope_inventory(matches, monkeypatch):
    match, ids, _, _ = matches
    query = RecordFactQuery(
        frozenset(), "lab:class", frozenset(), frozenset({"lab:detail"}),
        frozenset({ids["first"]}), "lab:scope", scope_output="multiple_scope_details",
    )
    options = dict(match.keywords)
    del options["detail_subjects"]
    options.update(query=query, authorize=lambda _, q, p: q == query and p == options["request"])
    read = partial(read_visible_record_facts, *match.args, **options)
    executed = []
    execute = Connection.execute

    def capture(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            executed.append(str(sql))
        return execute(conn, sql, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", capture)
    result = read()
    assert not result.scopes
    assert {row.subject_entity_id for row in result.assertions} == {ids["first"], ids["other"]}
    exceptional, = [row for row in result.assertions if row.subject_entity_id == ids["other"]]
    assert {binding.value for binding in exceptional.metadata.scope} == {"one", "two"}
    assert not any("scope,0,value" in sql for sql in executed)
    assert sum("jsonb_array_length" in sql for sql in executed) == 1

    hidden = read(domain_policy=ExcludeByAssertionIdPolicy(
        "lab.always", frozenset({exceptional.assertion_id}),
    ))
    assert {row.subject_entity_id for row in hidden.assertions} == {ids["first"]}
    withdrawn = read(source_projection=lambda _, rows: [
        row[0].model_copy(update={"status": "retracted"}) for row in rows
    ])
    assert not withdrawn.assertions
    with pytest.raises(PermissionError):
        read(query=replace(query, scope_output="inventory"))


def test_empty_selection_still_checks_contract(matches):
    from dungeonmind.application.vnext.errors import KnowledgeReadContextIntegrityError

    match, _, _, _ = matches
    query = RecordFactQuery(
        frozenset(), "lab:class", frozenset(), frozenset(), frozenset(), "lab:other"
    )
    with pytest.raises(KnowledgeReadContextIntegrityError, match="policy identity"):
        read_visible_record_facts(
            *match.args,
            query=query,
            request=match.keywords["request"],
            domain_contract=match.keywords["domain_contract"],
            semantic_profile=match.keywords["semantic_profile"],
            domain_policy=AlwaysAdmitPolicy("other"),
            source_projection=match.keywords["source_projection"],
            authorize=lambda *_: True,
        )


def test_admission_evidence_is_projected_before_returning_facts(matches, monkeypatch):
    from dungeonmind.application.vnext.read_context import KnowledgeReadContext

    match, ids, _, _ = matches
    original = KnowledgeReadContext.admit_candidates

    def project(context, candidates):
        result = original(context, candidates)
        return replace(result, independent_evidence=((ids["first_title"], ("remaining",)),))

    monkeypatch.setattr(KnowledgeReadContext, "admit_candidates", project)
    query = RecordFactQuery(
        frozenset({"lab:title"}), "lab:class", frozenset(), frozenset(), frozenset(), "lab:scope"
    )
    facts = read_visible_record_facts(
        *match.args,
        query=query,
        request=match.keywords["request"],
        domain_contract=match.keywords["domain_contract"],
        semantic_profile=match.keywords["semantic_profile"],
        domain_policy=match.keywords["domain_policy"],
        source_projection=match.keywords["source_projection"],
        authorize=lambda *_: True,
    )
    claim = next(a for a in facts.assertions if a.assertion_id == ids["first_title"])
    assert claim.metadata.evidence_ref_ids == ("remaining",)
