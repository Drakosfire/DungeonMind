"""Verify both sides of text admission without a graph or a source catalog scan."""

from hashlib import sha256

import pytest
from pydantic import ValidationError

from dungeonmind.application.vnext.native_source_admission import plan_source_record_revision
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_source import source_companion, verify_record_source
from dungeonmind.contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeSourceAdmissionReceiptV2,
    NativeTextEvidenceSpanRequestV1,
    NativeTextSourceOriginV1,
)
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_record_publication import _receipt
from tests.unit.test_vnext_record_revision import _fixture


def _observed():
    parent, pins = _fixture()
    request = _request(parent_revision_id=parent.revision_id, body="map — route")
    request.origin = NativeTextSourceOriginV1(namespace="example", object_id="map", revision_id="1")
    request.spans.append(
        NativeTextEvidenceSpanRequestV1(
            client_ref="mark",
            evidence_role="context",
            start_byte=4,
            end_byte=7,
            expected_slice_sha256=sha256("—".encode()).hexdigest(),
        )
    )
    append, child = plan_source_record_revision(parent=parent, request=request, **pins)
    intent = RecordPublicationIntent.from_plan(request.admission_id, child)
    receipt = _receipt(intent, child)
    companion, parts = source_companion(request=request, publication=receipt, epoch=3)
    assert parts == append.parts

    def read_change(opening, closing):
        assert (opening, closing) == (2, 0)
        return {
            ("evidence", ev.evidence_ref_id): (None, canonical_sha256(ev.model_dump(mode="json")))
            for ev in append.parts.evidence
        }, {}

    return dict(
        intent=intent,
        request=request,
        publication=receipt,
        revision=child,
        read_change=read_change,
        companion=companion,
        artifact=parts.artifact,
        source_revision=parts.revision,
        origin=request.origin.model_copy(),
        body=parts.body_bytes,
        proofs=parts.span_proofs,
        admission_epoch=3,
        current_epoch=7,
        withdrawn=set(),
    )


def test_source_binding_is_exact_and_withdrawal_does_not_erase_publication():
    observed = _observed()
    receipt = observed["companion"]
    assert verify_record_source(**observed) == receipt
    assert [b.client_ref for b in receipt.bindings] == ["opening", "mark"]
    assert [b.span_id for b in receipt.bindings] == [p.span_id for p in observed["proofs"]]
    observed["withdrawn"].add((receipt.source_artifact_id, "other"))
    assert verify_record_source(**observed) == receipt
    observed["withdrawn"].add((receipt.source_artifact_id, receipt.source_revision_id))
    assert verify_record_source(**observed) is None
    observed["body"] = b"changed"
    with pytest.raises(PersistenceIntegrityError, match="proof"):
        verify_record_source(**observed)


def test_explicit_companion_version_and_unique_binding_keys():
    data = _observed()["companion"].model_dump(mode="json")
    assert NativeSourceAdmissionReceiptV2.model_validate(data).model_dump(mode="json") == data
    with pytest.raises(ValidationError):
        NativeSourceAdmissionReceiptV1.model_validate(data)
    for field in data:
        with pytest.raises(ValidationError):
            NativeSourceAdmissionReceiptV2.model_validate(
                {k: v for k, v in data.items() if k != field}
            )
    for field in ("span_id", "client_ref", "evidence_ref_id"):
        a, b = data["bindings"]
        with pytest.raises(ValidationError, match="unique"):
            NativeSourceAdmissionReceiptV2.model_validate(
                data | {"bindings": [a, b | {field: a[field]}]}
            )
    for epoch in (True, 0, "1"):
        with pytest.raises(ValidationError):
            NativeSourceAdmissionReceiptV2.model_validate(data | {"source_authority_epoch": epoch})


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(origin=None),
        lambda d: d.update(current_epoch=2),
        lambda d: d.update(admission_epoch=4),
        lambda d: d.update(proofs=d["proofs"][:-1]),
        lambda d: d.update(proofs=d["proofs"][::-1]),
        lambda d: d.update(read_change=lambda *counts: ({}, {})),
        lambda d: setattr(d["artifact"], "authority", "reference"),
        lambda d: setattr(d["source_revision"], "content_sha256", "0" * 64),
        lambda d: setattr(d["request"].origin, "revision_id", "new"),
        lambda d: setattr(d["companion"].origin, "namespace", "other"),
        lambda d: setattr(d["companion"].publication_receipt, "header_sha256", "0" * 64),
        lambda d: setattr(d["companion"].bindings[1], "client_ref", "other"),
        lambda d: d["companion"].bindings.reverse(),
        lambda d: setattr(d["proofs"][1], "slice_sha256", "f" * 64),
    ],
)
def test_reject_drift_before_reuse(mutate):
    data = _observed()
    mutate(data)
    with pytest.raises(PersistenceIntegrityError):
        verify_record_source(**data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("space_id", "other"),
        ("publication_id", "other"),
        ("expected_parent_revision_id", "other"),
        ("command_sha256", "1" * 64),
        ("change_sha256", "2" * 64),
    ],
)
def test_cannot_construct_companion_for_unrelated_publication(field, value):
    data = _observed()
    other = data["publication"].model_copy(update={field: value})
    with pytest.raises(PersistenceIntegrityError):
        source_companion(request=data["request"], publication=other, epoch=3)
