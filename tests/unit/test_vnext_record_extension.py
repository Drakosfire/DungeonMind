"""The record plan and existing snapshot publication agree on the added evidence."""

from hashlib import sha256

import pytest

from dungeonmind.application.vnext import native_source_extension as snapshot
from dungeonmind.application.vnext.errors import NativeTextSourceAdmissionIntegrityError
from dungeonmind.application.vnext.record_extension import plan_record_extension
from dungeonmind.contracts.vnext.native_source import NativeSourceEvidenceExtensionV1
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.infrastructure.memory.vnext_sources import InMemoryNativeSourceEvidenceRepository
from tests.unit.test_vnext_native_source_admission import BODY
from tests.unit.test_vnext_native_source_evidence_extension import (
    extension,
    governed_extension,
    publish,
    setup_source,
)
from tests.unit.test_vnext_record_revision import _fixture
from tests.unit.test_vnext_record_source import _observed


def _case(migrated=False):
    repo = InMemoryNativeSourceEvidenceRepository()
    domain, profile, _, root = setup_source(repo, migrated=migrated)
    governed = governed_extension(repo, root, domain=domain if migrated else None)
    request = extension(repo, root)
    return (
        repo,
        governed,
        dict(
            parent=repo.get_revision(root.space_id, request.expected_parent_revision_id).revision,
            request=request,
            root=root,
            body=BODY.encode(),
            source_epoch=request.expected_source_authority_epoch,
            registered_intervals={(0, 1)},
            domain_contract=domain,
            semantic_profile=profile,
        ),
    )


@pytest.mark.parametrize("migrated", [True, False])
def test_plan_matches_snapshot_on_both_schemas(migrated, monkeypatch):
    repo, governed, args = _case(migrated)
    request = args["request"]
    second = extension(repo, args["root"], start=5, end=10).spans[0]
    second.client_ref = "additional"
    request.spans.append(second)
    with pytest.raises(NativeTextSourceAdmissionIntegrityError) as error:
        plan_record_extension(**{**args, "request": governed})
    assert error.value.reason == "extension_requires_evidence_only"
    receipt = publish(repo, args["domain_contract"], args["semantic_profile"], request)
    stored = repo.get_revision(request.space_id, receipt.publication_receipt.published_revision_id)
    expected = snapshot.decode_native_graph_payload(
        stored.graph_payload, graph_schema=stored.revision.graph_schema
    )
    items = {e.evidence_ref_id: e for e in expected.evidence}
    for name in ("encode_native_graph_payload", "decode_native_graph_payload"):
        monkeypatch.setattr(snapshot, name, lambda *_a, **_kw: pytest.fail("whole graph"))
    plan = plan_record_extension(**args)
    assert plan.parts.evidence == tuple(items[b.evidence_ref_id] for b in receipt.bindings)
    assert plan.parts.proofs == tuple(receipt.proofs)
    assert plan.parts.bindings == tuple(receipt.bindings)
    assert plan.proof.original_admission_sha256 == receipt.original_admission_sha256
    assert plan.proof.intent_sha256 == receipt.intent_sha256
    child = plan.revision
    assert child.graph_schema == stored.revision.graph_schema
    assert child.parent_revision_id == args["parent"].revision_id
    assert child.operation_ids == (request.extension_id,)
    child.verify_change(
        expected_id=child.revision_id,
        opened={
            ("evidence", e.evidence_ref_id): (None, canonical_sha256(e.model_dump(mode="json")))
            for e in plan.parts.evidence
        },
        closed={},
    )
    assert plan_record_extension(**args) == plan
    request.spans[0].client_ref = "altered"
    assert plan.request.spans[0].client_ref == "new"
    assert plan_record_extension(**args).revision.revision_id != child.revision_id


def _record_case():
    original = _observed()
    root, body = original["companion"], original["body"]
    parent = original["revision"]
    _, descriptors = _fixture()
    request = NativeSourceEvidenceExtensionV1(
        space_id=parent.space_id,
        extension_id="extend:mark",
        created_at=parent.created_at,
        expected_source_authority_epoch=original["current_epoch"],
        expected_parent_revision_id=parent.revision_id,
        original_admission_id=root.publication_receipt.publication_id,
        source_artifact_id=root.source_artifact_id,
        source_revision_id=root.source_revision_id,
        expected_body_sha256=sha256(body).hexdigest(),
        spans=[
            dict(
                client_ref="new",
                evidence_role="support",
                start_byte=0,
                end_byte=3,
                expected_slice_sha256=sha256(body[:3]).hexdigest(),
            )
        ],
    )
    return dict(
        parent=parent,
        request=request,
        root=root,
        body=body,
        source_epoch=original["current_epoch"],
        registered_intervals=set(),
        **descriptors,
    )


def test_record_root_and_parent():
    args = _record_case()
    root, parent = args["root"], args["parent"]
    plan = plan_record_extension(**args)
    assert plan.revision.parent_revision_id == parent.revision_id
    assert (plan.revision.opened, plan.revision.closed) == (1, 0)
    assert plan.parts.evidence[0].source_revision_id == root.source_revision_id


@pytest.mark.parametrize(
    "change",
    [
        "body",
        "slice",
        "utf8",
        "source",
        "root",
        "epoch",
        "parent",
        "world",
        "duplicate",
        "operation",
        "descriptor",
        "metadata",
    ],
)
def test_invalid_extension(change):
    _, _, args = _case()
    request = args["request"]
    if change == "body":
        args["body"] += b"!"
    elif change == "slice":
        request.spans[0].expected_slice_sha256 = "a" * 64
    elif change == "utf8":
        request.spans[0].start_byte, request.spans[0].end_byte = 13, 14
    elif change == "source":
        request.source_revision_id = "other"
    elif change == "root":
        request.original_admission_id = "other"
    elif change == "epoch":
        args["source_epoch"] += 1
    elif change == "parent":
        request.expected_parent_revision_id = "other"
    elif change == "world":
        request.space_id = "other"
    elif change == "duplicate":
        args["registered_intervals"].add((2, 8))
    elif change == "operation":
        request.extension_id = request.original_admission_id
    elif change == "descriptor":
        args["domain_contract"].domain_id = "other"
    elif change == "metadata":
        from dungeonmind.contracts.vnext.common import DomainMetadataEntry

        request.spans[0].domain_metadata = [
            DomainMetadataEntry(schema_term="unknown:schema", payload={})
        ]
    with pytest.raises(NativeTextSourceAdmissionIntegrityError):
        plan_record_extension(**args)
