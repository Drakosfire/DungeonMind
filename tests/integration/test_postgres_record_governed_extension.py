"""One selected quote and its governed allocations are one durable transition."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.contracts.vnext.native_source import GovernedNativeSourceEvidenceExtensionV1
from dungeonmind.infrastructure.postgres import record_extension, vnext_knowledge
from dungeonmind.infrastructure.postgres.record_extension_routing import (
    resolve_record_extension_if_active,
)
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension import _graph
from tests.integration.test_postgres_record_extension_dependent import _ready
from tests.integration.test_postgres_record_source import _counts
from tests.unit.test_vnext_governed_materialization import _meta
from tests.unit.test_vnext_prospective_publication import (
    _accepted,
    _assertion,
    _contribution,
    _entity,
)

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


def _resolve(db, writer, request):
    return resolve_record_extension_if_active(
        db,
        request=request,
        authorize=lambda _, req: req == request,
        project=writer.project,
        source_projection=writer.source_projection,
    )


def _governed(writer, evidence_id):
    items = [
        _entity(),
        _assertion(
            item_id="title",
            client_op_id="title",
            predicate="lab:title",
            value=LiteralValue(value="harbor"),
        ).model_copy(update={"metadata": _meta(evidence_id)}),
    ]
    return GovernedNativeSourceEvidenceExtensionV1(
        **writer.request.model_dump(),
        contribution=_contribution(items),
        dispositions=_accepted(*(i.item_id for i in items)),
    )


@pytest.mark.parametrize("kind", ["record", "converted"])
def test_preview_atomic_commit_and_replay(isolated, kind, monkeypatch):
    db, repo, _, writer, _ = _ready(isolated, kind)
    initial = _counts(db)
    space = writer.request.space_id
    parent = writer.request.expected_parent_revision_id
    before = _graph(db, space, parent)

    def fail(*_a, **_k):
        pytest.fail("whole graph path")

    with monkeypatch.context() as patch:
        for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
            patch.setattr(vnext_knowledge, name, fail)
        with pytest.raises(PermissionError):
            writer.preview(db, entity_ids=frozenset(), authorize=lambda *_: False)
        preview = writer.preview(db, entity_ids=frozenset(), authorize=lambda *_: True)
        assert preview.parent.revision_id == parent
        (evidence,) = preview.dependencies.evidence
        request = _governed(writer, evidence.evidence_ref_id)
        command = _resolve(db, writer, request)
        intent = command.prepare(db)
        assert command.read(db, intent) is None and _counts(db) == initial

        def interrupt(*args, **kwargs):
            raise RuntimeError("stop before passage terms")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(record_extension, "store_native_span_terms", interrupt)
            with pytest.raises(RuntimeError, match="stop before"):
                command.dispatch(db, intent)
        assert _counts(db) == initial
        with ThreadPoolExecutor(max_workers=2) as workers:
            assert list(workers.map(lambda _: command.dispatch(db, intent), range(2))) == [
                None,
                None,
            ]
        receipt = command.read(db, intent)
        assert len(receipt.result_bindings) == 2
        assert receipt.bindings[0].evidence_ref_id == evidence.evidence_ref_id
        replay = _resolve(db, writer, request)
        assert replay.prepare(db) == intent
        assert replay.read(db, intent) == receipt
        assert repo.get_head(space).head_revision_id == intent.expected_published_revision_id
    assert _graph(db, space, parent) == before
    after = _graph(db, space, intent.expected_published_revision_id)
    for key in ("entities", "assertions", "evidence"):
        assert len(after[key]) == len(before[key]) + 1
    (identifier,) = (r.durable_id for r in receipt.result_bindings if r.result_kind == "assertion")
    (created,) = (row for row in after["assertions"] if row["assertion_id"] == identifier)
    assert created["metadata"]["evidence_ref_ids"] == [evidence.evidence_ref_id]
    latest = _counts(db)
    assert latest["events"] == initial["events"] + 1
    assert latest["epoch"] == initial["epoch"] + 1
    assert latest["records"] == initial["records"] + 3


@pytest.mark.parametrize("migrated", [False, True])
@pytest.mark.parametrize("committed", [False, True])
def test_historical_and_fresh_governed_extensions(isolated, migrated, committed):
    from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
    from dungeonmind.contracts.vnext.projection import ProjectionRequest, ProjectionRequestV2
    from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
    from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
    from tests.integration.conftest import TRUNCATE_SQL
    from tests.integration.record_conversion import convert_fixture
    from tests.unit.test_vnext_native_source_evidence_extension import (
        governed_extension,
        publish,
        setup_source,
    )

    with isolated.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(isolated)
    domain, profile, _, root = setup_source(repo, migrated=migrated)
    request = governed_extension(repo, root, domain=domain if migrated else None)
    if committed:
        old = publish(repo, domain, profile, request)
    head = repo.get_head(root.space_id).head_revision_id
    revision = repo.get_revision(root.space_id, head).revision
    convert_fixture(isolated, revision)

    def project(pin):
        fields = dict(
            space_id=pin.space_id,
            revision_id=pin.revision_id,
            scope_selector={"include_unscoped": True},
        )
        scope = (
            ProjectionRequestV2(**fields, audience_labels=["role:gm", "role:player"])
            if migrated
            else ProjectionRequest(**fields, standing_selector=["established"])
        )
        return RecordAssertionProjection(
            request=scope,
            domain_contract=domain,
            semantic_profile=profile,
            domain_policy=AlwaysAdmitPolicy(domain.admission_policy_id),
        )

    initial = _counts(isolated)
    result = resolve_record_extension_if_active(
        isolated,
        request=request,
        authorize=lambda _, req: req == request,
        project=project,
        source_projection=lambda _, rows: [row[0] for row in rows],
    )
    if committed:
        assert result == old and _counts(isolated) == initial
    else:
        intent = result.prepare(isolated)
        result.dispatch(isolated, intent)
        saved = result.read(isolated, intent)
        assert saved.result_bindings[0].client_op_id == "combined"
        assert _counts(isolated)["events"] == initial["events"] + 1


def test_governed_change_cannot_substitute_other_evidence(isolated):
    from dungeonmind.application.vnext.errors import GovernedMaterializationIntegrityError

    db, _, root, writer, _ = _ready(isolated, "record")
    before = _counts(db)
    request = _governed(writer, root.bindings[0].evidence_ref_id)
    with pytest.raises(GovernedMaterializationIntegrityError) as failure:
        _resolve(db, writer, request)
    assert failure.value.reason == "record_add_dependency_mismatch"
    assert _counts(db) == before
