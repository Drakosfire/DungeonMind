from __future__ import annotations

from datetime import timedelta
from hashlib import sha256
from io import BytesIO

import pytest

from dungeonmind.application.vnext.initialization import initialize_empty_knowledge_space
from dungeonmind.application.vnext.native_pdf_access import register_native_pdf_evidence
from dungeonmind.application.vnext.native_source_purge import (
    NativePdfSourcePurgeBlockedError,
    NativePdfSourcePurgeIdempotencyConflictError,
    NativePdfSourcePurgeVersionConflictError,
)
from dungeonmind.contracts.vnext import (
    Assertion,
    AssertionMetadata,
    Entity,
    LiteralValue,
    NativePdfSourcePurgeCommandV1,
    PublicVisibility,
    PublishKnowledgeRevisionCommand,
    TimelessTemporalScope,
)
from dungeonmind.contracts.vnext.common import EpistemicBasis, KnowledgeStanding
from dungeonmind.contracts.vnext.pdf_region import NativePdfRegionV1, NativePdfSourceAdmissionV1
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from tests.unit.test_vnext_native_source_admission import NOW, _domain, _profile

pytestmark = pytest.mark.integration

SPACE = "space:pdf-purge"


def _pdf_bytes() -> bytes:
    PdfWriter = pytest.importorskip("pypdf").PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=300)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def _repository(pg):
    return PostgresNativeSourceEvidenceRepository(pg.database)


def _init(repository):
    domain, profile = _domain(), _profile()
    genesis = initialize_empty_knowledge_space(
        repository=repository,
        space_id=SPACE,
        initialization_id="init:pdf-purge",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    return domain, profile, genesis


def _retain(repository, body: bytes, admission: str, minute: int):
    request = NativePdfSourceAdmissionV1(
        space_id=SPACE,
        admission_id=admission,
        created_at=NOW + timedelta(minutes=minute),
        source_classification="test:pdf",
        authority="primary",
        content_sha256=sha256(body).hexdigest(),
        visibility=PublicVisibility(kind="public"),
    )
    revision = repository.retain_native_pdf_source(request, body)
    record = repository.get_native_pdf_source(SPACE, revision.source_revision_id)
    assert record is not None
    return record


def _command(preview, *, purge_id="purge:pdf-1", confirmed_by="user:test"):
    return NativePdfSourcePurgeCommandV1(
        purge_id=purge_id,
        space_id=SPACE,
        source_revision_id=preview.source_revision_id,
        expected_authority_version=preview.authority_version,
        expected_content_sha256=preview.content_sha256,
        confirmed_by=confirmed_by,
    )


def test_pdf_purge_preserves_identical_bytes_in_other_revision_and_replays(pg):
    repository = _repository(pg)
    _init(repository)
    body = _pdf_bytes()
    first = _retain(repository, body, "admit:pdf-1", 1)
    second = _retain(repository, body, "admit:pdf-2", 2)

    preview = repository.preview_native_pdf_source_purge(
        SPACE, first[1].source_revision_id
    )
    assert preview is not None and not preview.blocked
    assert preview.source_bytes == len(body)
    assert preview.shared_revision_count == 1
    assert preview.shared_source_bytes == len(body)
    assert preview.dependent_graph_evidence_count == 0
    assert preview.dependent_citation_count == 0
    assert preview.dependent_publication_count == 0

    command = _command(preview)
    receipt = repository.purge_native_pdf_source(command)
    assert repository.purge_native_pdf_source(command) == receipt
    assert repository.recover_native_pdf_source_purge(SPACE, command.purge_id) == receipt
    assert repository.get_native_pdf_source(SPACE, first[1].source_revision_id) is None

    sibling = repository.get_native_pdf_source(SPACE, second[1].source_revision_id)
    assert sibling is not None
    assert sibling[1].content_sha256 == sha256(body).hexdigest()
    assert sibling[3] == body
    listed = repository.list_public_native_pdf_revisions(SPACE)
    assert [item.source_revision_id for item in listed] == [second[1].source_revision_id]


def test_pdf_purge_same_id_cannot_be_rebound_after_commit(pg):
    repository = _repository(pg)
    _init(repository)
    target = _retain(repository, _pdf_bytes(), "admit:pdf-idempotency", 1)
    preview = repository.preview_native_pdf_source_purge(
        SPACE, target[1].source_revision_id
    )
    assert preview is not None
    repository.purge_native_pdf_source(_command(preview))
    with pytest.raises(NativePdfSourcePurgeIdempotencyConflictError):
        repository.purge_native_pdf_source(
            _command(preview, confirmed_by="user:other")
        )


def test_pdf_purge_rejects_stale_preview_after_source_epoch_changes(pg):
    repository = _repository(pg)
    _init(repository)
    body = _pdf_bytes()
    target = _retain(repository, body, "admit:pdf-stale", 1)
    preview = repository.preview_native_pdf_source_purge(
        SPACE, target[1].source_revision_id
    )
    assert preview is not None
    _retain(repository, body, "admit:pdf-later", 2)

    with pytest.raises(NativePdfSourcePurgeVersionConflictError):
        repository.purge_native_pdf_source(_command(preview))
    assert repository.get_native_pdf_source(SPACE, target[1].source_revision_id)


def test_pdf_evidence_citation_and_publications_block_physical_purge(pg):
    repository = _repository(pg)
    domain, _profile_value, genesis = _init(repository)
    body = _pdf_bytes()
    artifact, revision, pages, _ = _retain(
        repository, body, "admit:pdf-evidence", 1
    )
    region = NativePdfRegionV1(
        source_revision_id=revision.source_revision_id,
        content_sha256=revision.content_sha256,
        page=1,
        left=0,
        top=0,
        right=1,
        bottom=1,
    )
    registered = register_native_pdf_evidence(
        region,
        authorized_space_id=SPACE,
        audience=frozenset(),
        declared_labels=frozenset(),
        load=repository.get_native_pdf_source,
        repository=repository,
        expected_parent_revision_id=genesis.published_revision_id,
        publication_id="register:pdf-evidence",
        created_at=NOW + timedelta(minutes=2),
    )
    assert registered is not None
    evidence, registration = registered
    child = repository.get_revision(SPACE, registration.published_revision_id)
    assert child is not None

    payload = dict(child.graph_payload)
    payload["entities"] = [
        *payload["entities"],
        Entity(entity_id="ent:citation").model_dump(mode="json"),
    ]
    payload["assertions"] = [
        *payload["assertions"],
        Assertion(
            assertion_id="asrt:citation",
            subject_entity_id="ent:citation",
            predicate="test:cites",
            value=LiteralValue(value="PDF-backed claim"),
            metadata=AssertionMetadata(
                visibility=PublicVisibility(kind="public"),
                epistemic_basis=EpistemicBasis.ASSERTED,
                claim_mode="test:fact",
                standing=KnowledgeStanding.ESTABLISHED,
                evidence_ref_ids=[evidence.evidence_ref_id],
                temporal_scope=TimelessTemporalScope(),
            ),
        ).model_dump(mode="json"),
    ]
    command = PublishKnowledgeRevisionCommand(
        space_id=SPACE,
        parent_revision_id=child.revision.revision_id,
        expected_parent_revision_id=child.revision.revision_id,
        operation_ids=["cite:pdf-evidence"],
        graph_schema=child.revision.graph_schema,
        graph_payload=payload,
        domain_contract_ref=child.revision.domain_contract_ref,
        semantic_profile_ref=child.revision.semantic_profile_ref,
        created_at=NOW + timedelta(minutes=3),
    )
    repository.publish_publication(command, "cite:pdf-evidence")

    preview = repository.preview_native_pdf_source_purge(
        SPACE, revision.source_revision_id
    )
    assert preview is not None and preview.blocked
    assert preview.dependent_graph_evidence_count == 1
    assert preview.dependent_citation_count >= 1
    assert preview.dependent_revision_count >= 2
    assert preview.dependent_publication_count >= 2

    with pytest.raises(NativePdfSourcePurgeBlockedError) as error:
        repository.purge_native_pdf_source(_command(preview, purge_id="purge:blocked"))
    assert error.value.preview == preview
    reopened = repository.get_native_pdf_source(SPACE, revision.source_revision_id)
    assert reopened is not None and reopened[3] == body
