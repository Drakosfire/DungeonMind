"""Permanent deletion of individual native PDF revisions on disposable PostgreSQL."""

from hashlib import sha256
from io import BytesIO

import pytest
from pydantic import ValidationError
from pypdf import PdfWriter

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.application.vnext.initialization import initialize_empty_knowledge_space
from dungeonmind.application.vnext.native_pdf_access import (
    bind_native_pdf_evidence,
    register_native_pdf_evidence,
)
from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
from dungeonmind.contracts.vnext.native_source import NativeTextSourceOriginV1
from dungeonmind.contracts.vnext.pdf_region import NativePdfRegionV1, NativePdfSourceAdmissionV1
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.vnext_deletion import PostgresDeletionAuthority
from tests.integration.test_postgres_vnext_deletion import Host
from tests.integration.test_postgres_vnext_native_source_evidence_extension import snapshot
from tests.unit.test_vnext_cas_publication import NOW, SPACE
from tests.unit.test_vnext_native_source_admission import _domain, _profile, _request

pytestmark = pytest.mark.integration


def _space(repo, space=SPACE):
    initialize_empty_knowledge_space(
        repository=repo,
        space_id=space,
        initialization_id="init:fixture",
        created_at=NOW,
        domain_contract=_domain(),
        semantic_profile=_profile(),
    )


def _pdf(pg, *, private=False):
    repo = PostgresNativeSourceEvidenceRepository(pg.database)
    _space(repo)
    upload, data, revision = _upload(repo, private=private)
    host = Host(pg)
    host.scope.update(dependent_citations=0, dependent_publications=0, shared_byte_references=0)
    return repo, host, upload, data, revision


def _upload(repo, *, private=False):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = BytesIO()
    writer.write(buf)
    data = buf.getvalue()
    upload = NativePdfSourceAdmissionV1.model_validate(
        {
            "space_id": SPACE,
            "admission_id": "fixture:pdf",
            "created_at": NOW,
            "source_classification": "test:pdf",
            "authority": "primary",
            "content_sha256": sha256(data).hexdigest(),
            "visibility": {"kind": "labels_any", "labels": ["role:private"]}
            if private
            else {"kind": "public"},
        }
    )
    return upload, data, repo.retain_native_pdf_source(upload, data)


def _intent(host, revision):
    return host.request("pdf_revision", revision.source_revision_id) | {
        "content_sha256": revision.content_sha256,
    }


def _region(revision):
    return NativePdfRegionV1(
        source_revision_id=revision.source_revision_id,
        content_sha256=revision.content_sha256,
        page=1,
        left=0,
        top=0,
        right=1,
        bottom=1,
    )


def _access(repo):
    return dict(
        authorized_space_id=SPACE,
        audience=frozenset(),
        declared_labels=frozenset(),
        load=repo.get_native_pdf_source,
    )


def _child(repo, evidence):
    parent_id = repo.get_head(SPACE).head_revision_id
    parent = repo.get_revision(SPACE, parent_id)
    return PublishKnowledgeRevisionCommand(
        space_id=SPACE,
        parent_revision_id=parent_id,
        expected_parent_revision_id=parent_id,
        graph_payload=parent.graph_payload | {"evidence": evidence},
        operation_ids=["fixture:change"],
        graph_schema=parent.revision.graph_schema,
        domain_contract_ref=parent.revision.domain_contract_ref,
        semantic_profile_ref=parent.revision.semantic_profile_ref,
        created_at=NOW,
    )


def test_pdf_deletes_only_exact_bytes_preserves_equal_uploads_and_replays(pg):
    repo, host, upload, data, revision = _pdf(pg)
    _space(repo, "space:other")
    other_upload = repo.retain_native_pdf_source(
        upload.model_copy(update={"admission_id": "another"}), data
    )
    other_world = repo.retain_native_pdf_source(
        upload.model_copy(update={"space_id": "space:other"}), data
    )
    assert repo.list_public_native_pdf_revisions(SPACE) == sorted(
        [revision, other_upload], key=lambda item: item.source_revision_id
    )
    assert repo.list_public_native_pdf_revisions("space:other") == [other_world]
    before = snapshot(pg)
    head = repo.get_head(SPACE)
    epoch = repo.open_native_source_view(SPACE).epoch
    preview = host.api.preview(request=_intent(host, revision))
    assert snapshot(pg) == before
    assert preview["counts"]["pdf_sources"] == 1
    assert preview["counts"]["pdf_bytes"] == len(data)
    assert preview["counts"]["revisions"] == 0
    assert preview["protected_shared"]["pdf_sources"] == 1
    assert preview["protected_shared"]["pdf_bytes"] == len(data)
    args = host.fence(preview)
    receipt = host.api.confirm(**args, confirmed=True)
    assert receipt["counts"] == preview["counts"]
    assert receipt["protected_shared"] == preview["protected_shared"]
    assert receipt["result_revision_id"] == head.head_revision_id
    assert repo.get_head(SPACE) == head
    assert repo.open_native_source_view(SPACE).epoch == epoch + 1
    assert repo.get_native_pdf_source(SPACE, revision.source_revision_id) is None
    assert repo.list_public_native_pdf_revisions(SPACE) == [other_upload]
    assert repo.list_public_native_pdf_revisions("space:other") == [other_world]
    with pg.database.transaction() as conn:
        rows = conn.execute(
            "SELECT space_id, admission_id, body_bytes "
            "FROM dungeonmind.knowledge_native_pdf_sources"
        ).fetchall()
    assert {(r["space_id"], r["admission_id"], bytes(r["body_bytes"])) for r in rows} == {
        (SPACE, "another", data),
        ("space:other", upload.admission_id, data),
    }
    after = snapshot(pg)
    host.scope.update(mode="recovery", exclusive=False)
    reopened = PostgresDeletionAuthority(pg.database, guard=host.guard)
    assert reopened.receipt(**args) == reopened.confirm(**args, confirmed=True) == receipt
    with pytest.raises(PersistenceIntegrityError):
        repo.retain_native_pdf_source(upload, data)
    assert snapshot(pg) == after


def test_pdf_failure_after_byte_erasure_rolls_back_then_retries(pg, monkeypatch):
    from dungeonmind.infrastructure.postgres import vnext_deletion

    repo, host, _, _, revision = _pdf(pg)
    args = host.fence(host.api.preview(request=_intent(host, revision)))
    before = snapshot(pg)
    delete_pdf = vnext_deletion.delete_pdf

    def interrupt(conn, request):
        delete_pdf(conn, request)
        raise RuntimeError("interrupted after PDF deletion")

    with monkeypatch.context() as fault:
        fault.setattr(vnext_deletion, "delete_pdf", interrupt)
        with pytest.raises(RuntimeError, match="interrupted after PDF deletion"):
            host.api.confirm(**args, confirmed=True)
    assert snapshot(pg) == before
    assert host.api.receipt(**args) is None
    receipt = host.api.confirm(**args, confirmed=True)
    assert host.api.receipt(**args) == receipt
    assert repo.get_native_pdf_source(SPACE, revision.source_revision_id) is None


@pytest.mark.parametrize("case", ["missing", "foreign", "withdrawn", "private", "digest"])
def test_pdf_requires_the_exact_visible_upload(pg, case):
    repo, host, _, _, revision = _pdf(pg, private=case == "private")
    if case == "foreign":
        _space(repo, "space:other")
        host.scope["space_id"] = "space:other"
    elif case == "withdrawn":
        repo.withdraw_native_source(
            space_id=SPACE,
            source_artifact_id=revision.source_artifact_id,
            source_revision_id=revision.source_revision_id,
        )
    request = _intent(host, revision)
    if case == "missing":
        request["target_id"] = "srev:" + "0" * 64
    elif case == "digest":
        request["content_sha256"] = "0" * 64
    before = snapshot(pg)
    with pytest.raises(DeletionRefused, match="stale_pdf" if case == "digest" else "unavailable"):
        host.api.preview(request=request)
    assert snapshot(pg) == before


@pytest.mark.parametrize(
    ("field", "blocker"),
    [
        ("dependent_citations", "dependent_citations"),
        ("dependent_publications", "publication_dependency"),
        ("shared_byte_references", "shared_source_bytes"),
    ],
)
def test_pdf_requires_complete_host_inventory_and_rechecks_before_commit(pg, field, blocker):
    _, host, _, _, revision = _pdf(pg)
    intent = _intent(host, revision)
    before = snapshot(pg)
    del host.scope[field]
    with pytest.raises(DeletionRefused, match="dependency_inventory_required"):
        host.api.preview(request=intent)
    host.scope[field] = 0
    args = host.fence(host.api.preview(request=intent))
    host.scope[field] = 2
    with pytest.raises(DeletionRefused) as blocked:
        host.api.preview(request=intent)
    assert blocked.value.details["blockers"][blocker] == 2
    with pytest.raises(DeletionRefused):
        host.api.confirm(**args, confirmed=True)
    assert snapshot(pg) == before


@pytest.mark.parametrize("historical", [True, False])
def test_pdf_region_registration_and_historical_publication_block_erasure(pg, historical):
    repo, host, _, _, revision = _pdf(pg)
    args = host.fence(host.api.preview(request=_intent(host, revision)))
    register_native_pdf_evidence(
        _region(revision),
        **_access(repo),
        repository=repo,
        created_at=NOW,
        expected_parent_revision_id=repo.get_head(SPACE).head_revision_id,
        publication_id="fixture:region",
    )
    if historical:
        repo.publish_revision(_child(repo, []))
    before = snapshot(pg)
    with pytest.raises(DeletionRefused):
        host.api.confirm(**args, confirmed=True)
    with pytest.raises(DeletionRefused) as blocked:
        host.api.preview(request=_intent(host, revision))
    assert blocked.value.details["blockers"]["graph_evidence"] > 0
    assert blocked.value.details["blockers"]["publication_dependency"] > 0
    assert snapshot(pg) == before


def test_pdf_derived_text_origin_blocks_even_without_a_region_in_the_graph(pg):
    repo, host, _, _, revision = _pdf(pg)
    text = _request(space_id=SPACE, parent_revision_id=repo.get_head(SPACE).head_revision_id)
    text.origin = NativeTextSourceOriginV1(
        namespace="dungeonbuddy.pdf-region",
        object_id=text.admission_id,
        revision_id=revision.source_revision_id,
    )
    publish_native_text_source_evidence(
        repository=repo, request=text, domain_contract=_domain(), semantic_profile=_profile()
    )
    before = snapshot(pg)
    with pytest.raises(DeletionRefused) as blocked:
        host.api.preview(request=_intent(host, revision))
    assert blocked.value.details["blockers"]["dependent_citations"] > 0
    assert snapshot(pg) == before
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions SET origin=NULL "
            "WHERE space_id=%s AND admission_id=%s",
            (SPACE, text.admission_id),
        )
    damaged = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="fingerprint drift"):
        host.api.preview(request=_intent(host, revision))
    assert snapshot(pg) == damaged
    assert repo.list_public_native_pdf_revisions(SPACE) == [revision]


def test_pdf_confirmation_rechecks_all_admission_fingerprints(pg):
    repo, host, _, _, revision = _pdf(pg)
    text = _request(space_id=SPACE, parent_revision_id=repo.get_head(SPACE).head_revision_id)
    publish_native_text_source_evidence(
        repository=repo, request=text, domain_contract=_domain(), semantic_profile=_profile()
    )
    args = host.fence(host.api.preview(request=_intent(host, revision)))
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions SET record_fingerprint=%s "
            "WHERE space_id=%s AND admission_id=%s",
            ("0" * 64, SPACE, text.admission_id),
        )
    damaged = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="fingerprint drift"):
        host.api.confirm(**args, confirmed=True)
    assert snapshot(pg) == damaged


def test_pdf_requires_a_digest_and_refuses_drifted_bytes(pg):
    _, host, _, _, revision = _pdf(pg)
    with pytest.raises(ValidationError):
        host.api.preview(request=host.request("pdf_revision", revision.source_revision_id))
    args = host.fence(host.api.preview(request=_intent(host, revision)))
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_pdf_sources "
            "SET body_bytes=set_byte(body_bytes,0,0)"
            " WHERE space_id=%s AND source_revision_id=%s",
            (SPACE, revision.source_revision_id),
        )
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError):
        host.api.confirm(**args, confirmed=True)
    assert snapshot(pg) == before


@pytest.mark.parametrize("ref", ["admission", "origin", "object", "revision", "artifact"])
def test_deleted_pdf_blocks_late_text_admissions_and_citations(pg, ref):
    repo, host, upload, _, revision = _pdf(pg)
    text = _request(space_id=SPACE, parent_revision_id=repo.get_head(SPACE).head_revision_id)
    if ref == "admission":
        text.admission_id = upload.admission_id
    elif ref in {"revision", "artifact"}:
        text.foreign_refs = [
            revision.source_revision_id if ref == "revision" else revision.source_artifact_id
        ]
    else:
        text.origin = NativeTextSourceOriginV1(
            namespace="dungeonbuddy.pdf-region",
            object_id=revision.source_artifact_id if ref == "object" else text.admission_id,
            revision_id=revision.source_revision_id if ref == "origin" else "fixture:other",
        )
    args = host.fence(host.api.preview(request=_intent(host, revision)))
    host.api.confirm(**args, confirmed=True)
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError):
        publish_native_text_source_evidence(
            repository=repo, request=text, domain_contract=_domain(), semantic_profile=_profile()
        )
    assert snapshot(pg) == before


@pytest.mark.parametrize("locator_only", [False, True])
def test_deleted_pdf_cannot_be_referenced_by_delayed_publication(pg, locator_only):
    repo, host, _, _, revision = _pdf(pg)
    evidence = bind_native_pdf_evidence(_region(revision), **_access(repo))
    pending = _child(repo, [evidence.model_dump(mode="json")])
    if locator_only:
        pending.graph_payload["evidence"][0].update(
            source_revision_id=None,
            source_artifact_id="fixture:other",
            source_locator=f"srev:{'a' * 64} then {revision.source_revision_id}",
        )
    args = host.fence(host.api.preview(request=_intent(host, revision)))
    host.api.confirm(**args, confirmed=True)
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError):
        repo.publish_publication(pending, "fixture:late")
    assert snapshot(pg) == before


@pytest.mark.parametrize("malformation", ["missing_id", "opaque", "unexpected"])
def test_pdf_requires_decodable_unpublished_history(pg, malformation):
    repo, host, _, _, revision = _pdf(pg)
    evidence = bind_native_pdf_evidence(_region(revision), **_access(repo)).model_dump(mode="json")
    del evidence["evidence_ref_id"]
    older = _child(repo, [evidence])
    if malformation == "opaque":
        older.graph_payload["evidence"] = {"records": [evidence]}
    elif malformation == "unexpected":
        older.graph_payload["unrecognized"] = older.graph_payload.pop("evidence")
    repo.publish_revision(older)
    child = _child(repo, [])
    child.graph_payload.pop("unrecognized", None)
    repo.publish_revision(child)
    before = snapshot(pg)
    with pytest.raises(DeletionRefused, match="unsupported_dependency"):
        host.api.preview(request=_intent(host, revision))
    assert snapshot(pg) == before


@pytest.mark.parametrize("retired", [False, True])
def test_pdf_rechecks_history_digest_before_commit(pg, retired):
    repo, host, _, _, revision = _pdf(pg)
    older = _child(repo, [])
    older.graph_payload["entities"] = [{"entity_id": "entity:fixture"}]
    rid = repo.publish_revision(older).revision.revision_id
    if retired:
        preview = host.api.preview(request=host.request("entity", "entity:fixture"))
        host.api.confirm(**host.fence(preview), confirmed=True)
    else:
        repo.publish_revision(_child(repo, []))
    args = host.fence(host.api.preview(request=_intent(host, revision)))
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_revisions SET graph_payload='{}' "
            "WHERE space_id=%s AND revision_id=%s",
            (SPACE, rid),
        )
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError):
        host.api.preview(request=_intent(host, revision))
    with pytest.raises(PersistenceIntegrityError):
        host.api.confirm(**args, confirmed=True)
    assert snapshot(pg) == before


def test_count_both_graph_citation_kinds_host_and_publications(pg):
    from tests.unit.test_vnext_governed_materialization import _literal

    repo, host, _, _, revision = _pdf(pg)
    evidence, _ = register_native_pdf_evidence(
        _region(revision),
        **_access(repo),
        repository=repo,
        created_at=NOW,
        expected_parent_revision_id=repo.get_head(SPACE).head_revision_id,
        publication_id="fixture:region",
    )
    child = _child(repo, [evidence.model_dump(mode="json")])
    key = evidence.evidence_ref_id
    child.graph_payload.update(
        entities=[{"entity_id": "entity:owner"}],
        assertions=[
            _literal("claim:1", "entity:owner", "citation", evidence_id=key).model_dump(mode="json")
        ],
        aliases=[
            dict(
                alias_id="alias:1",
                entity_id="entity:owner",
                alias_text="Owner",
                evidence_ref_ids=[key],
                standing="established",
            )
        ],
    )
    repo.publish_publication(child, "fixture:claim")
    host.scope.update(dependent_citations=1, dependent_publications=1)
    before = snapshot(pg)
    with pytest.raises(DeletionRefused) as blocked:
        host.api.preview(request=_intent(host, revision))
    assert blocked.value.details["blockers"] == {
        "dependent_citations": 3,
        "dependent_revisions": 2,
        "graph_evidence": 1,
        "publication_dependency": 3,
    }
    assert snapshot(pg) == before
