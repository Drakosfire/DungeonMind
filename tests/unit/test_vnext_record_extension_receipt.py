"""An extension is independently verifiable without the original client or a graph."""

from dataclasses import replace

import pytest
from pydantic import ValidationError

from dungeonmind.application.vnext.record_extension import plan_record_extension
from dungeonmind.application.vnext.record_extension_receipt import (
    RecordExtensionReceipt,
    verify_record_extension,
)
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.contracts.vnext.native_source import NativeSourceEvidenceExtensionReceiptV1
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.unit.test_vnext_record_extension import _case, _record_case
from tests.unit.test_vnext_record_publication import _receipt


def _observations(record=True):
    args = _record_case() if record else _case()[-1]
    plan = plan_record_extension(**args)
    intent = RecordPublicationIntent.from_plan(plan.request.extension_id, plan.revision)
    publication = _receipt(intent, plan.revision)
    companion = RecordExtensionReceipt(
        schema_version="dm_native_source_evidence_extension_receipt_v2",
        **plan.proof.model_dump(mode="json"),
        publication_receipt=publication.model_copy(deep=True),
    )
    return dict(
        intent=intent,
        revision=plan.revision,
        publication=publication,
        companion=companion,
        root=args["root"],
        body=args["body"],
        evidence=plan.parts.evidence,
        current_epoch=args["source_epoch"] + 5,
        withdrawn=False,
    )


@pytest.mark.parametrize("record", [True, False])
def test_receipt_reopens_and_withdrawal_does_not_erase_proof(record):
    args = _observations(record)
    receipt = args["companion"]
    assert receipt.command_sha256 == args["intent"].command_sha256
    assert RecordExtensionReceipt.model_validate_json(receipt.model_dump_json()) == receipt
    with pytest.raises(ValidationError):
        NativeSourceEvidenceExtensionReceiptV1.model_validate(receipt.model_dump())
    with pytest.raises(PersistenceIntegrityError):
        verify_record_extension(**(args | {"withdrawn": None}))
    assert verify_record_extension(**args) == receipt
    assert verify_record_extension(**(args | {"withdrawn": True})) is None


@pytest.mark.parametrize(
    "field",
    [
        "schema_version",
        "extension_id",
        "source_authority_epoch",
        "body_sha256",
        "intent_sha256",
        "original_admission_sha256",
        "client_ref",
        "proof",
        "duplicate",
        "missing",
    ],
)
def test_invalid_or_unbound_companion(field):
    payload = _observations()["companion"].model_dump(mode="json")
    if field == "client_ref":
        payload["bindings"][0]["client_ref"] = "other"
    elif field == "proof":
        payload["proofs"][0]["slice_sha256"] = "0" * 64
    elif field == "duplicate":
        for name in ("bindings", "proofs"):
            payload[name].append(payload[name][0])
    elif field == "missing":
        del payload["schema_version"]
    elif field == "source_authority_epoch":
        payload[field] += 1
    else:
        payload[field] = "0" * 64
    with pytest.raises(ValidationError):
        RecordExtensionReceipt.model_validate(payload)


@pytest.mark.parametrize("withdrawn", [True, False])
@pytest.mark.parametrize(
    "change",
    [
        "root",
        "bytes",
        "epoch",
        "role",
        "binding",
        "missing",
        "extra",
        "header",
        "intent",
        "receipt",
        "interval",
    ],
)
def test_history_verified_before_withdrawal(change, withdrawn):
    args = _observations()
    args["withdrawn"] = withdrawn
    if change == "root":
        args["root"].source_authority_epoch += 1
    elif change == "bytes":
        args["body"] += b"!"
    elif change == "epoch":
        args["current_epoch"] = args["companion"].source_authority_epoch - 1
    elif change == "role":
        args["evidence"][0].evidence_role = "context"
    elif change == "binding":
        args["evidence"][0].source_span_ref_id = "another"
    elif change == "missing":
        args["evidence"] = ()
    elif change == "extra":
        args["evidence"] *= 2
    elif change == "header":
        args["revision"].operation_ids = ("other",)
    elif change == "intent":
        args["intent"] = replace(args["intent"], header_sha256="0" * 64)
    elif change == "receipt":
        args["publication"].header_sha256 = "0" * 64
    elif change == "interval":
        args["companion"].proofs[0].end_byte += 1
    with pytest.raises(PersistenceIntegrityError):
        verify_record_extension(**args)
