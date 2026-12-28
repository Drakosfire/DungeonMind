"""Endpoint and directed link visibility must match the ordinary admitted catalogue."""

import json
from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.authority import revision_from_command
from dungeonmind.application.vnext.builder import build_parsed_knowledge_revision
from dungeonmind.application.vnext.entity_reads import EntityReadService
from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.application.vnext.materialization import decode_native_graph_payload
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.application.vnext.records import ParsedEntityRefValue, ParsedLiteralValue
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_neighborhood,
)
from dungeonmind.infrastructure.postgres.record_neighborhood import (
    DirectedRecordLink,
    read_visible_record_endpoints,
    read_visible_record_literal,
)
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _export, _publish
from tests.integration.test_postgres_record_object import _projection
from tests.integration.test_postgres_record_relationship import relationship
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "isolated", "relationship"]
pytestmark = pytest.mark.integration


def _read(db, rid):
    domain, profile = _lab_descriptors()
    return partial(
        read_visible_record_endpoints,
        db,
        request=_projection(revision_id=rid),
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda space, sources: [artifact for artifact, _, _ in sources],
        authorize=lambda conn, ids, request: request.space_id == SPACE,
    )


def _full_context(db, rid, policy):
    # The independent full-read oracle uses a snapshot of precisely the exported content.
    raw = _export(db, rid)
    assert raw is not None
    graph = json.loads(raw)
    snapshot = revision_from_command(genesis_command(payload=graph))
    domain, profile = _lab_descriptors()
    return KnowledgeReadContext(
        parsed=build_parsed_knowledge_revision(
            snapshot, decoded_content=decode_native_graph_payload(graph)
        ),
        request=_projection(revision_id=snapshot.revision_id),
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=policy,
        source_reader=PostgresNativeSourceEvidenceRepository(db).open_native_source_view(SPACE),
    )


def _catalogue(db, rid, policy):
    context = _full_context(db, rid, policy)
    listing, assertions = EntityReadService().list_entities_with_assertions(context)
    return {e.entity_id for e in listing.entities}, tuple(
        DirectedRecordLink(a.assertion_id, a.subject_entity_id, a.predicate, a.value.entity_id)
        for a in assertions
        if isinstance(a.value, ParsedEntityRefValue)
    )


@pytest.mark.parametrize("witness_predicate", [None, "lab:title"])
def test_target_only_visibility_and_directed_links_match_catalogue(
    relationship, admitted, witness_predicate
):
    db, receipt, _ = admitted
    key, _, _ = relationship
    rid = key.publication.expected_published_revision_id
    read = partial(_read(db, rid), visibility_witness_predicate=witness_predicate)
    both = frozenset({key.source_id, key.target_id})
    result = read(entity_ids=both | {"unknown"})
    assert result.entity_ids == both
    assert result.links == (
        DirectedRecordLink(key.assertion_id, key.source_id, key.predicate, key.target_id),
    )
    assert (
        result.head.revision_id == rid
        and result.head.source_epoch == receipt.source_authority_epoch
    )
    for ids in ({key.target_id}, {key.source_id}, {"unknown"}):
        selected = read(entity_ids=frozenset(ids))
        assert selected.entity_ids == both.intersection(ids) and not selected.links
    for policy in (
        AlwaysAdmitPolicy("lab.always"),
        ExcludeByAssertionIdPolicy("lab.always", frozenset({key.assertion_id})),
    ):
        expected, links = _catalogue(db, rid, policy)
        actual = read(entity_ids=both, domain_policy=policy)
        assert actual.entity_ids == expected and actual.links == links
    assert actual.entity_ids == {key.source_id} and not actual.links


@pytest.mark.parametrize("witness_predicate", [None, "lab:title"])
def test_restrictions_and_withdrawal_hide_all_dependent_endpoints(
    relationship, admitted, witness_predicate
):
    db, receipt, _ = admitted
    key, _, _ = relationship
    read = partial(
        _read(db, key.publication.expected_published_revision_id),
        visibility_witness_predicate=witness_predicate,
    )
    both = frozenset({key.source_id, key.target_id})

    def hide(space, entries):
        assert space == SPACE
        return [a.model_copy(update={"status": "retracted"}) for a, _, _ in entries]

    hidden = read(entity_ids=both, source_projection=hide)
    assert not hidden.links and not hidden.entity_ids
    assert read(entity_ids=both).entity_ids == both
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    withdrawn = read(entity_ids=both)
    assert not withdrawn.links and not withdrawn.entity_ids
    assert withdrawn.head.source_epoch > hidden.head.source_epoch


def test_witnesses_skip_unrelated_incident_claims(relationship, admitted, monkeypatch):
    db, _, make = admitted
    requested, _, _ = relationship
    person = _publish(db, make("neighbor", requested.publication.expected_published_revision_id))
    neighbor = next(row.durable_id for row in person.results if row.client_op_id == "entity-op")
    extra = _publish(db, make("neighbor-link", person.published_revision_id, neighbor))
    rid = extra.published_revision_id
    unrelated = extra.results[0].durable_id
    ids = frozenset({requested.source_id, requested.target_id})
    candidates = []
    admit = record_neighborhood._admit_rows

    def capture(conn, head, rows, *args):
        candidates.append({row["record_id"] for row in rows})
        return admit(conn, head, rows, *args)

    monkeypatch.setattr(record_neighborhood, "_admit_rows", capture)
    read = _read(db, rid)
    incident = read(entity_ids=ids)
    witnessed = read(entity_ids=ids, visibility_witness_predicate="lab:title")
    assert witnessed == incident
    assert witnessed.entity_ids == ids
    assert witnessed.links == (
        DirectedRecordLink(
            requested.assertion_id, requested.source_id, requested.predicate, requested.target_id
        ),
    )
    assert len(candidates) == 2
    assert unrelated in candidates[0] - candidates[1]
    assert candidates[1] < candidates[0]

    # The target has no visible title of its own. A singleton must fall back
    # to the incoming link and still match the full incident read.
    candidates.clear()
    selected_target = frozenset({requested.target_id})
    target = read(entity_ids=selected_target, visibility_witness_predicate="lab:title")
    assert target.entity_ids == selected_target and target.links == ()
    assert len(candidates) == 2 and requested.assertion_id in candidates[1]


def test_exact_authorized_scope_and_no_unrelated_rows(relationship, admitted, monkeypatch):
    db, receipt, _ = admitted
    key, _, _ = relationship
    rid = key.publication.expected_published_revision_id
    read = _read(db, rid)
    ids = frozenset([key.source_id])
    with pytest.raises(ValueError):
        read(entity_ids=ids, request=_projection())
    with pytest.raises(PermissionError):
        read(entity_ids=ids, request=_projection(revision_id="stale"), authorize=lambda *_: False)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        read(entity_ids=ids, request=_projection(revision_id="stale"))
    with pytest.raises(PersistenceIntegrityError):
        read(entity_ids=ids, request=_projection(True, revision_id=rid))

    statements = []
    execute = Connection.execute

    def capture(conn, query, *args, **kwargs):
        statements.append((conn, str(query), args))
        return execute(conn, query, *args, **kwargs)

    def allow(conn, requested, scope):
        assert requested == ids and scope.revision_id == rid
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return True

    monkeypatch.setattr(Connection, "execute", capture)
    assert read(entity_ids=ids, authorize=allow).entity_ids == ids
    assert len({id(c) for c, _, _ in statements}) == 1
    assert not any("graph_payload," in q or "body_bytes" in q for _, q, _ in statements)
    queries = [args[0] for _, q, args in statements if "knowledge_record_versions" in q]
    assert len(queries) == 3
    assert queries[0] == dict(space=SPACE, ids=sorted(ids))
    assert set(queries[1][2]) == {key.source_id, key.target_id}
    assert queries[2][2] == [receipt.bindings[0].evidence_ref_id]


def test_catalogue_wide_policy_cannot_run_on_an_incomplete_snapshot(relationship, admitted):
    db, _, _ = admitted
    key, _, _ = relationship
    read = _read(db, key.publication.expected_published_revision_id)

    class CataloguePolicy:
        policy_id = "lab.always"

        def narrow(self, *, provenance, **_):
            return len(provenance.artifacts_by_id) == 1

    with pytest.raises(ValueError, match="assertion-local policy"):
        read(entity_ids=frozenset([key.source_id]), domain_policy=CataloguePolicy())


def _literal(db, rid):
    domain, profile = _lab_descriptors()
    return partial(
        read_visible_record_literal,
        db,
        predicate="lab:title",
        value="sCoUt",
        request=_projection(revision_id=rid),
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_projection=lambda space, sources: [a for a, _, _ in sources],
        authorize=lambda conn, predicate, value, request: request.space_id == SPACE,
    )


def test_exact_literal_matches_full_catalogue_before_after_and_on_withdrawal(admitted):
    db, receipt, make = admitted
    parent = receipt.publication_receipt.published_revision_id
    before = _literal(db, parent)
    assert not before().matched
    command = make("person", parent)
    pin = command.prepare(db)
    command.dispatch(db, pin)
    rid = pin.expected_published_revision_id
    with pytest.raises(KnowledgeStaleParentRevisionError):
        before()
    read = _literal(db, rid)
    saved = command.read(db, pin)
    ids = {r.client_op_id: r.durable_id for r in saved.results}
    allowed = AlwaysAdmitPolicy("lab.always")
    hidden = ExcludeByAssertionIdPolicy("lab.always", frozenset([ids["Scout"]]))

    def compare(policy):
        context = _full_context(db, rid, policy)
        _, assertions = EntityReadService().list_entities_with_assertions(context)
        names = {
            a.value.value.strip().casefold()
            for a in assertions
            if a.predicate == "lab:title"
            and isinstance(a.value, ParsedLiteralValue)
            and isinstance(a.value.value, str)
        }
        for value in ("SCOUT", "guide", "scou", "other"):
            assert read(value=value, domain_policy=policy).matched == (value.casefold() in names)

    compare(allowed)
    compare(hidden)
    assert read().matched
    assert not read(domain_policy=hidden).matched
    assert not read(
        request=_projection(revision_id=rid).model_copy(update={"standing_selector": []})
    ).matched
    assert not read(predicate="lab:other").matched

    def restrict(space, entries):
        return [a.model_copy(update={"status": "retracted"}) for a, _, _ in entries]

    denied = read(source_projection=restrict)
    assert not denied.matched
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    withdrawn = read()
    assert not withdrawn.matched and withdrawn.head.source_epoch > denied.head.source_epoch
    compare(allowed)


def test_literal_authorizes_exact_input_and_limits_reads(admitted, monkeypatch):
    db, receipt, make = admitted
    command = make("person", receipt.publication_receipt.published_revision_id)
    pin = command.prepare(db)
    command.dispatch(db, pin)
    rid = pin.expected_published_revision_id
    read = _literal(db, rid)
    with pytest.raises(ValueError):
        read(request=_projection())
    with pytest.raises(ValueError):
        read(value=" Scout")
    with pytest.raises(PermissionError):
        read(authorize=lambda *_: 1, request=_projection(revision_id="wrong"))
    with pytest.raises(PersistenceIntegrityError):
        read(request=_projection(True, revision_id=rid))

    class CataloguePolicy:
        policy_id = "lab.always"

        def narrow(self, **kwargs):
            return True

    with pytest.raises(ValueError, match="assertion-local"):
        read(domain_policy=CataloguePolicy())

    statements = []
    execute = Connection.execute

    def capture(conn, query, *args, **kwargs):
        statements.append((conn, str(query)))
        return execute(conn, query, *args, **kwargs)

    def authorize(conn, predicate, value, scope):
        assert (predicate, value, scope.revision_id) == ("lab:title", "sCoUt", rid)
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        assert (
            conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
            == "repeatable read"
        )
        assert not any("knowledge_record_versions" in q for _, q in statements)
        return True

    monkeypatch.setattr(Connection, "execute", capture)
    assert read(authorize=authorize).matched
    assert len({id(c) for c, _ in statements}) == 1
    assert not any("graph_payload," in q or "body_bytes" in q for _, q in statements)
    selects = [q for _, q in statements if "knowledge_record_versions" in q]
    assert len(selects) == 3 and "record_literal_key" in selects[0]
    statements.clear()
    assert not read(value="missing").matched
    assert sum("knowledge_record_versions" in q for _, q in statements) == 1
