"""Record revision identities are independent of storage positions and snapshot IDs."""

from datetime import timedelta

import pytest
from pydantic import ValidationError

from dungeonmind.application.vnext import native_source_admission as admission
from dungeonmind.application.vnext.errors import NativeTextSourceAdmissionIntegrityError
from dungeonmind.application.vnext.record_revision import RecordRevision, change_digest
from dungeonmind.contracts.vnext.knowledge import MigrationOriginRef
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.unit.test_vnext_native_source_admission import NOW, _initialized, _request


def _fixture():
    repo, domain, profile, genesis = _initialized()
    stored = repo.get_revision(genesis.space_id, genesis.published_revision_id)
    return stored.revision, dict(domain_contract=domain, semantic_profile=profile)


def test_snapshot_parent_and_dependent_record_child_need_no_graph(monkeypatch):
    parent, pins = _fixture()
    request = _request(parent_revision_id=parent.revision_id)
    monkeypatch.setattr(admission, "decode_native_graph_payload", lambda *a, **k: pytest.fail())
    plan, first = admission.plan_source_record_revision(parent=parent, request=request, **pins)
    assert first.revision_id == "rev:db2d4b39668de4a5e3bedf75b9fda0a0"
    assert first == RecordRevision.model_validate_json(first.model_dump_json())
    assert first.parent_revision_id == parent.revision_id
    item = plan.parts.evidence[0]
    opened = {
        ("evidence", item.evidence_ref_id): (None, canonical_sha256(item.model_dump(mode="json")))
    }
    first.verify_change(expected_id=first.revision_id, opened=opened, closed={})
    next_request = _request(parent_revision_id=first.revision_id, admission_id="admit:next")
    _, second = admission.plan_source_record_revision(parent=first, request=next_request, **pins)
    assert second.parent_revision_id == first.revision_id
    assert second.revision_id != first.revision_id
    with pytest.raises(NativeTextSourceAdmissionIntegrityError) as error:
        admission.plan_source_record_revision(parent=second, request=next_request, **pins)
    assert error.value.reason == "parent_revision_mismatch"


def test_identity_commits_to_source_intent_and_inherited_header():
    parent, pins = _fixture()

    def plan(request):
        return admission.plan_source_record_revision(parent=parent, request=request, **pins)[1]

    request = _request(parent_revision_id=parent.revision_id)
    first = plan(request)
    assert plan(request) == first
    changed = plan(_request(parent_revision_id=parent.revision_id, body="another source"))
    assert changed.command_sha256 != first.command_sha256
    assert changed.revision_id != first.revision_id
    for field, value in (
        ("space_id", "other"),
        ("parent_revision_id", "other"),
        ("graph_schema", "other"),
        (
            "domain_contract_ref",
            first.domain_contract_ref.model_copy(update={"domain_revision": "2"}),
        ),
        (
            "semantic_profile_ref",
            first.semantic_profile_ref.model_copy(update={"profile_revision": "2"}),
        ),
        (
            "migration_origin_ref",
            MigrationOriginRef(
                source_system="test",
                source_root_id="old",
                source_revision_id="first",
                source_payload_sha256="1" * 64,
                migration_manifest_sha256="2" * 64,
            ),
        ),
        ("command_sha256", "0" * 64),
        ("change_sha256", "0" * 64),
        ("created_at", NOW + timedelta(days=1)),
        ("opened", 2),
        ("closed", 1),
    ):
        variant = first.model_copy(update={field: value})
        assert variant.revision_id != first.revision_id
        with pytest.raises(PersistenceIntegrityError, match="identity"):
            variant.verify_change(expected_id=first.revision_id, opened={}, closed={})
    left = first.model_copy(update={"operation_ids": ("a", "b")})
    right = first.model_copy(update={"operation_ids": ("b", "a")})
    assert left.revision_id != right.revision_id
    for values in (
        dict(operation_ids=["a", "a"]),
        dict(operation_ids=[]),
        dict(created_at=NOW.replace(tzinfo=None)),
        dict(schema_version="dm_knowledge_revision_v1"),
        dict(graph_payload_sha256="0" * 64),
        dict(opened=True),
    ):
        with pytest.raises(ValidationError):
            RecordRevision.model_validate({**first.model_dump(), **values})


def test_change_identity_covers_both_endpoints_kind_order_override_and_exact_number():
    a, b = ("entities", "a"), ("aliases", "a")
    integer, floating = canonical_sha256(1), canonical_sha256(1.0)
    before = {a: (None, integer)}
    after = {a: (None, floating), b: (0, integer)}
    expected = change_digest(opened=after, closed=before)
    assert expected == change_digest(opened=dict(reversed(after.items())), closed=before)
    assert expected != change_digest(opened=before, closed=after)
    assert expected != change_digest(opened=after, closed={})
    assert expected != change_digest(opened=after, closed={a: (None, floating)})
    assert expected != change_digest(opened=after, closed={a: (0, integer)})
    assert expected != change_digest(opened=after, closed={b: (None, integer)})
