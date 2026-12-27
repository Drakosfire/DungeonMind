"""Only the signed initial stages may add a first set of facts to source-only records."""

from dataclasses import replace

import pytest

from dungeonmind.application.vnext import (
    initialize_empty_knowledge_space,
    publish_native_text_source_evidence,
)
from dungeonmind.application.vnext.materialization import GovernedPublicationIdentity
from dungeonmind.application.vnext.prospective_aliases import publish_prospective_alias_contribution
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import vnext_knowledge, vnext_sources
from dungeonmind.infrastructure.postgres.record_first_publication import (
    InitialPublication,
    PostgresFirstPublicationRepository,
)
from tests.integration.conftest import record_schema
from tests.unit.test_vnext_cas_publication import NOW, SPACE, _parsed_parent
from tests.unit.test_vnext_governed_materialization import _lab_descriptors
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_native_source_evidence_extension import extension, publish, setup_source
from tests.unit.test_vnext_prospective_aliases import alias_request
from tests.unit.test_vnext_prospective_publication import _accepted

pytestmark = pytest.mark.integration
PIN = InitialPublication(
    "space:extension", "init:extension", "admit:map-1", "extension:one", "profile", "first"
)


@pytest.fixture
def pg(pg):
    with record_schema(pg.database):
        yield pg


def _forbid_snapshots(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("snapshot insert")

    for module in (vnext_knowledge, vnext_sources):
        monkeypatch.setattr(module, "_insert_revision", forbidden)


def test_evidence_and_extension_keep_exact_receipts(pg, monkeypatch):
    _forbid_snapshots(monkeypatch)
    repo = PostgresFirstPublicationRepository(pg.database, PIN)
    domain, profile, _, root = setup_source(repo)
    assert repo.accepts_source(repo.get_head(PIN.space_id).head_revision_id)
    req = extension(repo, root)
    receipt = publish(repo, domain, profile, req)
    assert publish(repo, domain, profile, req) == receipt
    assert len(repo.head_events(PIN.space_id)) == 3
    with pg.database.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM dungeonmind.knowledge_record_versions"
            ).fetchone()["n"]
            == 2
        )
        assert not conn.execute(
            "SELECT FROM dungeonmind.knowledge_revisions WHERE graph_payload IS NOT NULL"
        ).fetchone()


def test_initial_alias_replays_and_closes_the_initial_writer(pg, monkeypatch):
    _forbid_snapshots(monkeypatch)
    pin = replace(PIN, space_id=SPACE)
    repo = PostgresFirstPublicationRepository(pg.database, pin)
    domain, profile = _lab_descriptors()
    root = initialize_empty_knowledge_space(
        repository=repo,
        space_id=SPACE,
        initialization_id=pin.initialization_id,
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    request = _request(space_id=SPACE, parent_revision_id=root.published_revision_id)
    source = publish_native_text_source_evidence(
        repository=repo, request=request, domain_contract=domain, semantic_profile=profile
    )
    parent = _parsed_parent(repo)
    alias = alias_request()
    alias.contribution.items = alias.contribution.items[:1]
    alias.aliases[0].evidence_ref_ids = [source.bindings[0].evidence_ref_id]

    def apply():
        return publish_prospective_alias_contribution(
            parent=parent,
            request=alias,
            dispositions=_accepted("create-1", "alias-item"),
            publication=GovernedPublicationIdentity((pin.objects,), NOW, parent.revision_id),
            publication_id=pin.objects,
            domain_contract=domain,
            semantic_profile=profile,
            repository=repo,
        )

    result = apply()
    assert result == apply()
    rid = result.publication_receipt.published_revision_id
    child = repo.get_revision(SPACE, rid)
    assert child.graph_payload["aliases"][0]["alias_id"] == "alias:one"
    assert len(repo.head_events(SPACE)) == 3
    assert not repo.accepts_source(rid)
    another = replace(pin, admission="another")
    with pytest.raises(PersistenceIntegrityError, match="source-only"):
        publish_native_text_source_evidence(
            repository=PostgresFirstPublicationRepository(pg.database, another),
            request=_request(
                space_id=SPACE, parent_revision_id=rid, admission_id=another.admission
            ),
            domain_contract=domain,
            semantic_profile=profile,
        )
    assert repo.get_head(SPACE).head_revision_id == rid


def test_profile_transition_changes_only_the_header_and_rejects_other_scope(pg):
    from tests.unit.test_vnext_profile_transition import fixture, transition

    baseline = fixture()
    pin = replace(PIN, space_id=SPACE, profile=baseline.request.publication_id)
    repo = PostgresFirstPublicationRepository(pg.database, pin)
    root = initialize_empty_knowledge_space(
        repository=repo,
        space_id=SPACE,
        initialization_id=pin.initialization_id,
        created_at=NOW,
        domain_contract=baseline.domain,
        semantic_profile=baseline.current,
    )
    request = baseline.request.model_copy(
        update={"expected_parent_revision_id": root.published_revision_id}
    )
    for wrong in (replace(pin, profile="other"), replace(pin, initialization_id="other")):
        with pytest.raises(PersistenceIntegrityError):
            transition(
                baseline,
                repository=PostgresFirstPublicationRepository(pg.database, wrong),
                request=request,
            )
        assert repo.get_head(SPACE).head_revision_id == root.published_revision_id
    result = transition(baseline, repository=repo, request=request)
    assert result == transition(baseline, repository=repo, request=request)
    assert (
        repo.get_revision(SPACE, result.published_revision_id).revision.semantic_profile_ref
        == request.to_profile_ref
    )
    with pg.database.transaction() as conn:
        assert not conn.execute("SELECT FROM dungeonmind.knowledge_record_versions").fetchone()


@pytest.mark.parametrize("kind", ["entities", "assertions", "aliases", "evidence"])
def test_invalid_collection_cannot_commit_an_unreadable_profile(pg, kind):
    from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
    from tests.unit.test_vnext_profile_transition import fixture

    baseline = fixture()
    pin = replace(PIN, space_id=SPACE, profile=baseline.request.publication_id)
    repo = PostgresFirstPublicationRepository(pg.database, pin)
    receipt = initialize_empty_knowledge_space(
        repository=repo,
        space_id=SPACE,
        initialization_id=pin.initialization_id,
        created_at=NOW,
        domain_contract=baseline.domain,
        semantic_profile=baseline.current,
    )
    root = repo.get_revision(SPACE, receipt.published_revision_id)
    command = PublishKnowledgeRevisionCommand(
        space_id=SPACE,
        parent_revision_id=root.revision.revision_id,
        expected_parent_revision_id=root.revision.revision_id,
        graph_schema=root.revision.graph_schema,
        operation_ids=[pin.profile],
        graph_payload=root.graph_payload | {kind: {}},
        created_at=baseline.request.created_at,
        domain_contract_ref=root.revision.domain_contract_ref,
        semantic_profile_ref=baseline.request.to_profile_ref,
    )
    with pytest.raises(PersistenceIntegrityError, match="invalid initial graph"):
        repo.publish_publication(command, pin.profile)
    assert repo.get_head(SPACE).head_revision_id == root.revision.revision_id
    assert len(repo.head_events(SPACE)) == 1
    assert repo.get_publication_receipt(SPACE, pin.profile) is None
