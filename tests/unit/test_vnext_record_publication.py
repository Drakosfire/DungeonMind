"""The independently prepared transition, stored receipt and returned rows must agree."""

import pytest
from pydantic import ValidationError

from dungeonmind.application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from dungeonmind.application.vnext.native_source_admission import plan_source_record_revision
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.contracts.vnext.publication import (
    KnowledgePublicationReceipt,
    KnowledgePublicationReceiptV2,
)
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_record_revision import _fixture


def _plan():
    parent, pins = _fixture()
    request = _request(parent_revision_id=parent.revision_id)
    append, revision = plan_source_record_revision(parent=parent, request=request, **pins)
    intent = RecordPublicationIntent.from_plan(request.admission_id, revision)
    return intent, revision, append.parts.evidence[0]


def _receipt(intent, revision):
    return KnowledgePublicationReceiptV2(
        schema_version="dm_knowledge_publication_receipt_v2",
        space_id=revision.space_id,
        publication_id=intent.publication_id,
        command_sha256=revision.command_sha256,
        expected_parent_revision_id=revision.parent_revision_id,
        published_revision_id=revision.revision_id,
        header_sha256=canonical_sha256(revision.model_dump(mode="json")),
        change_sha256=revision.change_sha256,
        status="published",
    )


def _unexpected(*args):
    pytest.fail("unverified header triggered endpoint lookup")


def test_record_receipt_requires_explicit_format_and_cannot_be_a_snapshot_receipt():
    intent, revision, evidence = _plan()
    data = _receipt(intent, revision).model_dump()
    with pytest.raises(ValidationError):
        KnowledgePublicationReceipt.model_validate(data)
    for key in data:
        with pytest.raises(ValidationError):
            KnowledgePublicationReceiptV2.model_validate(
                {k: v for k, v in data.items() if k != key}
            )
    for bad in (
        dict(graph_payload_sha256="a" * 64),
        dict(status="pending"),
        dict(publication_id=" "),
        dict(expected_parent_revision_id=None),
        dict(change_sha256="bad"),
        dict(schema_version="dm_knowledge_publication_receipt_v1"),
    ):
        with pytest.raises(ValidationError):
            KnowledgePublicationReceiptV2.model_validate(data | bad)

    def read_change(opening, closing):
        assert (opening, closing) == (1, 0)
        digest = canonical_sha256(evidence.model_dump(mode="json"))
        return {("evidence", evidence.evidence_ref_id): (None, digest)}, {}

    intent.verify(
        receipt=KnowledgePublicationReceiptV2.model_validate(data),
        revision=revision,
        read_change=read_change,
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("space_id", "other"),
        ("publication_id", "other"),
        ("command_sha256", "a" * 64),
        ("expected_parent_revision_id", "other"),
        ("published_revision_id", "other"),
        ("header_sha256", "a" * 64),
        ("change_sha256", "a" * 64),
        ("status", "pending"),
        ("schema_version", "unknown"),
    ],
)
def test_receipt_drift_is_an_integrity_error_before_endpoint_read(field, value):
    intent, revision, _ = _plan()
    receipt = _receipt(intent, revision).model_copy(update={field: value})
    with pytest.raises(PersistenceIntegrityError):
        intent.verify(receipt=receipt, revision=revision, read_change=_unexpected)


def test_matching_forged_header_and_receipt_cannot_override_original_counts():
    intent, revision, _ = _plan()
    revision.opened = 10**12
    with pytest.raises(PersistenceIntegrityError, match="prepared intent"):
        intent.verify(
            receipt=_receipt(intent, revision), revision=revision, read_change=_unexpected
        )


def test_reused_publication_with_different_command_is_a_conflict():
    intent, _, _ = _plan()
    parent, pins = _fixture()
    request = _request(parent_revision_id=parent.revision_id, body="Different text.")
    _, other = plan_source_record_revision(parent=parent, request=request, **pins)
    with pytest.raises(KnowledgePublicationIdempotencyConflictError) as error:
        intent.verify(receipt=_receipt(intent, other), revision=other, read_change=_unexpected)
    assert error.value.publication_id == request.admission_id
    assert error.value.space_id == request.space_id
