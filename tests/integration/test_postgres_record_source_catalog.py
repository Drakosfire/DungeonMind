"""The corpus follows retained evidence membership and current source authority."""

import re
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg import Connection

from dungeonmind.application.vnext import initialize_empty_knowledge_space
from dungeonmind.application.vnext.errors import KnowledgeReadContextIntegrityError
from dungeonmind.application.vnext.native_source_access import (
    list_admitted_native_text_sources as catalog,
)
from dungeonmind.application.vnext.native_source_access import (
    open_admitted_native_text as read,
)
from dungeonmind.application.vnext.native_source_access import (
    open_native_text_source_access_context,
    refresh_native_text_source_access_scope,
)
from dungeonmind.application.vnext.native_source_access import (
    refresh_native_text_source_access_context as refresh,
)
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_source_catalog import (
    open_record_evidence_scope_if_active,
)
from dungeonmind.infrastructure.postgres.record_source_catalog import (
    open_record_source_catalog_if_active as open_catalog,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import _snapshot_seed, isolated, seed
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_deletion_confirm import _fence
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _audience_creation
from tests.integration.test_postgres_record_source import _operation
from tests.integration.test_postgres_record_source_view import mixed
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors
from tests.unit.test_vnext_native_source_admission import _domain

__all__ = ["admitted", "isolated", "mixed", "seed"]
pytestmark = pytest.mark.integration


def _pin(space, revision, domain) -> dict[str, Any]:
    return dict(space_id=space, revision_id=revision, domain_contract=domain)


def _allow(conn, space, revision):
    assert conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
    return True


def _active(repo, **pin):
    context = open_catalog(repo, authorize=_allow, **pin)
    assert context is not None
    return context


@pytest.mark.parametrize("index", [0, 1, 2])
def test_only_evidence_for_the_exact_pin_including_unreferenced_sources(mixed, monkeypatch, index):
    db, space, _, receipts = mixed
    repo = PostgresNativeSourceEvidenceRepository(db)
    rid = receipts[index].publication_receipt.published_revision_id
    pin = _pin(space, rid, _domain())
    expected = open_native_text_source_access_context(repository=repo, **pin)
    original = Connection.execute
    checked = []

    def trace(conn, query, *args, **kwargs):
        sql = " ".join(str(query).split())
        assert not re.search(r"\bgraph_payload\b(?! IS NOT NULL)|jsonb_agg|body_bytes", sql, re.I)
        if "knowledge_record_versions" in sql:
            assert "kind='evidence'" in sql
            checked.append(sql)
        return original(conn, query, *args, **kwargs)

    def authorize(conn, selected, revision):
        return (selected, revision) == (space, rid) and _allow(conn, selected, revision)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", trace)
        actual = open_catalog(repo, authorize=authorize, **pin)
        assert actual is not None
        listing = catalog(actual)
    assert checked and listing.complete and len(listing.sources) == index + 1
    assert listing == catalog(expected)
    assert actual.parsed.evidence_by_id == expected.parsed.evidence_by_id
    for i, receipt in enumerate(receipts):
        ref = receipt.bindings[0].evidence_ref_id
        result = read(actual, ref)
        assert result == read(expected, ref)
        assert result.status == ("available" if i <= index else "unavailable")


def test_authorization_precedes_fallback_and_missing_revision(isolated):
    db, parent, pins = _snapshot_seed(isolated)
    repo = PostgresNativeSourceEvidenceRepository(db)
    pin = _pin(parent.space_id, parent.revision_id, pins["domain_contract"])
    for rid in (parent.revision_id, "missing"):
        with pytest.raises(PermissionError):
            open_catalog(repo, authorize=lambda *_: False, **{**pin, "revision_id": rid})
    assert open_catalog(repo, authorize=_allow, **pin) is None
    convert_fixture(db, parent)
    assert catalog(_active(repo, **pin)).sources == ()
    with pytest.raises(KnowledgeReadContextIntegrityError):
        open_catalog(repo, authorize=_allow, **{**pin, "revision_id": "missing"})


def test_selected_evidence_reads_only_requested_intervals(mixed, monkeypatch):
    db, space, _, receipts = mixed
    repo = PostgresNativeSourceEvidenceRepository(db)
    kept, omitted, future = (receipt.bindings[0].evidence_ref_id for receipt in receipts)
    pin = _pin(space, receipts[1].publication_receipt.published_revision_id, _domain())
    expected = open_native_text_source_access_context(repository=repo, **pin)
    original = Connection.execute
    selections = []

    def trace(conn, query, params=None, **kwargs):
        sql = " ".join(str(query).split())
        if "knowledge_record_versions" in sql:
            assert "kind='evidence'" in sql and "record_id=ANY(%s::text[])" in sql
            assert params is not None
            selections.append(params[-1])
        return original(conn, query, params, **kwargs)

    monkeypatch.setattr(Connection, "execute", trace)
    assert read(expected, omitted).status == "available"
    with open_record_evidence_scope_if_active(
        repo, authorize=_allow, evidence_ref_ids=[kept, future, kept], **pin,
    ) as selected:
        assert selected is not None and tuple(selected.parsed.evidence_by_id) == (kept,)
        assert read(selected, kept) == read(expected, kept)
        assert read(selected, omitted).status == "unavailable"
        assert read(selected, future).status == "unavailable"
    with open_record_evidence_scope_if_active(
        repo, authorize=_allow, evidence_ref_ids=[], **pin,
    ) as empty:
        assert empty is not None and not empty.parsed.evidence_by_id
        assert read(empty, kept).status == "unavailable"
    assert selections == [[kept, future, kept], []]


def test_revalidating_membership_decodes_only_the_selected_evidence(mixed, monkeypatch):
    from dungeonmind.infrastructure.postgres import record_source_catalog

    db, space, _, (source, unrelated, future) = mixed
    repo = PostgresNativeSourceEvidenceRepository(db)
    pin = _pin(space, unrelated.publication_receipt.published_revision_id, _domain())
    full = _active(repo, **pin)
    first, second = (binding.evidence_ref_id for binding in source.bindings)
    unrelated_ref = unrelated.bindings[0].evidence_ref_id
    assert set(full.parsed.evidence_by_id) == {
        first, second, *(binding.evidence_ref_id for binding in unrelated.bindings),
    }
    original = record_source_catalog._parse_evidence
    decoded = []

    def trace(evidence):
        decoded.append(evidence.evidence_ref_id)
        return original(evidence)

    monkeypatch.setattr(record_source_catalog, "_parse_evidence", trace)
    allowed = True

    def authorize(conn, selected, revision):
        return allowed and _allow(conn, selected, revision)

    single = open_catalog(repo, authorize=authorize, evidence_ref_ids=(first,), **pin)
    assert single is not None
    assert decoded == [first]
    assert read(single, first) == read(full, first)
    assert read(single, second).status == "unavailable"
    assert refresh(repository=repo, context=single).parsed is single.parsed

    decoded.clear()
    pair = open_catalog(
        repo, authorize=authorize,
        source_revision=(source.source_artifact_id, source.source_revision_id),
        **pin,
    )
    assert pair is not None
    assert set(decoded) == {first, second} and len(decoded) == 2
    assert catalog(pair).sources == tuple(
        item for item in catalog(full).sources
        if item.source_artifact.source_artifact_id == source.source_artifact_id
    )
    assert read(pair, unrelated_ref).status == "unavailable"

    decoded.clear()
    by_revision = open_catalog(
        repo, authorize=authorize, source_revision=(None, source.source_revision_id), **pin,
    )
    assert by_revision is not None
    assert set(decoded) == {first, second} and len(decoded) == 2
    assert catalog(by_revision) == catalog(pair)

    decoded.clear()
    absent = open_catalog(
        repo, authorize=authorize,
        source_revision=(future.source_artifact_id, future.source_revision_id),
        **pin,
    )
    assert absent is not None and not absent.parsed.evidence_by_id
    assert decoded == []
    allowed = False
    with pytest.raises(PermissionError, match="access denied"):
        refresh(repository=repo, context=pair)


def test_source_snapshot_is_stable_during_concurrent_withdrawal(mixed, monkeypatch):
    db, space, _, receipts = mixed
    repo = PostgresNativeSourceEvidenceRepository(db)
    kept, withdrawn, latest = receipts
    ids = [receipt.bindings[0].evidence_ref_id for receipt in (kept, withdrawn)]
    pin = _pin(space, latest.publication_receipt.published_revision_id, _domain())
    original = repo._open_native_source_view

    def withdraw_then_open(*args, **kwargs):
        repo.withdraw_native_source(
            space_id=space, source_artifact_id=withdrawn.source_artifact_id,
            source_revision_id=withdrawn.source_revision_id,
        )
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "_open_native_source_view", withdraw_then_open)
        with open_record_evidence_scope_if_active(
            repo, authorize=_allow, evidence_ref_ids=ids, **pin,
        ) as previous:
            assert previous is not None
            assert [read(previous, ref).status for ref in ids] == ["available", "available"]
    with open_record_evidence_scope_if_active(
        repo, authorize=_allow, evidence_ref_ids=ids, **pin,
    ) as current:
        assert current is not None and current.source_view.epoch > previous.source_view.epoch
        assert [read(current, ref).status for ref in ids] == ["available", "unavailable"]


def test_withdrawal_during_open_and_refresh_of_retained_membership(mixed, monkeypatch):
    db, space, _, receipts = mixed
    repo = PostgresNativeSourceEvidenceRepository(db)
    last = receipts[-1]
    pin = _pin(space, last.publication_receipt.published_revision_id, _domain())
    previous = _active(repo, **pin)
    ref = last.bindings[0].evidence_ref_id
    assert read(previous, ref).status == "available"
    original = repo.open_native_source_view

    def withdraw(*args, **kwargs):
        repo.withdraw_native_source(
            space_id=space, source_artifact_id=last.source_artifact_id,
            source_revision_id=last.source_revision_id,
        )
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "open_native_source_view", withdraw)
        with pytest.raises(PermissionError, match="authority changed"):
            open_catalog(repo, authorize=_allow, **pin)
    current = refresh(repository=repo, context=previous)
    assert current.parsed is previous.parsed
    assert read(current, ref).status == "unavailable"
    assert catalog(current) == catalog(_active(repo, **pin))
    assert len(catalog(current).sources) == 2


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("change", ["other_world", "selected_withdrawal", "unattributed"])
def test_refresh_proves_source_epoch_changes_after_open(seed, monkeypatch, scoped, change):
    db, parent, pins = seed
    repo = PostgresNativeSourceEvidenceRepository(db)
    writer = PostgresNativeSourceEvidenceRepository(db)

    def publish(target):
        command = _operation(target, pins)
        intent = command.prepare(db)
        command.dispatch(db, intent)
        receipt = command.read(db, intent)
        assert receipt is not None
        return receipt

    source = publish(parent)
    revision_id = source.publication_receipt.published_revision_id
    previous = _active(repo, **_pin(parent.space_id, revision_id, _domain()))
    ref = source.bindings[0].evidence_ref_id
    expected = read(previous, ref)
    assert expected.status == "available"

    if change == "other_world":
        neighbor = initialize_empty_knowledge_space(
            repository=writer, space_id="world:source-refresh-neighbor",
            initialization_id="source-refresh:neighbor", created_at=parent.created_at, **pins,
        )
        stored = writer.get_revision(neighbor.space_id, neighbor.published_revision_id)
        assert stored is not None
        neighbor_revision = stored.revision
        convert_fixture(db, neighbor_revision)
    original_open = repo._open_native_source_view

    def open_then_change(*args, **kwargs):
        view = original_open(*args, **kwargs)
        if change == "other_world":
            publish(neighbor_revision)
        elif change == "selected_withdrawal":
            writer.withdraw_native_source(
                space_id=parent.space_id, source_artifact_id=source.source_artifact_id,
                source_revision_id=source.source_revision_id,
            )
        else:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE dungeonmind.knowledge_native_source_authority "
                    "SET epoch=epoch+1 WHERE singleton_id=1"
                )
        return view

    def selected_scope():
        if scoped:
            return refresh_native_text_source_access_scope(repository=repo, context=previous)
        return nullcontext(refresh(repository=repo, context=previous))

    with monkeypatch.context() as patch:
        patch.setattr(repo, "_open_native_source_view", open_then_change)
        if change == "other_world":
            with selected_scope() as selected:
                assert selected.source_view.epoch == previous.source_view.epoch
                assert read(selected, ref) == expected
        else:
            with pytest.raises(PermissionError, match="authority changed"), selected_scope():
                pytest.fail("Unproved source scope refreshed")

    if change == "selected_withdrawal":
        assert read(refresh(repository=repo, context=previous), ref).status == "unavailable"


def test_retired_pin_never_delegates(admitted):
    db, _, _ = admitted
    _, person, ids = _person(admitted)
    repo = PostgresNativeSourceEvidenceRepository(db)
    pin = _pin(SPACE, person, _lab_descriptors()[0])
    previous = _active(repo, **pin)
    assert catalog(previous).sources
    host = Host(SimpleNamespace(database=db))
    host.api.confirm(**_fence(host, "assertion", ids["Scout"]), confirmed=True)
    with pytest.raises(KnowledgeReadContextIntegrityError, match="retained graph"):
        open_catalog(repo, authorize=_allow, **pin)
    with pytest.raises(KnowledgeReadContextIntegrityError, match="retained graph"):
        refresh(repository=repo, context=previous)
    with (
        pytest.raises(KnowledgeReadContextIntegrityError, match="retained graph"),
        refresh_native_text_source_access_scope(repository=repo, context=previous),
    ):
        pytest.fail("retired catalog refreshed")


def test_refresh_rechecks_the_original_grant_and_repository(mixed):
    db, space, _, receipts = mixed
    repo = PostgresNativeSourceEvidenceRepository(db)
    pin = _pin(space, receipts[-1].publication_receipt.published_revision_id, _domain())
    allowed = True
    previous = open_catalog(repo, authorize=lambda *_: allowed, **pin)
    assert previous is not None
    with refresh_native_text_source_access_scope(repository=repo, context=previous) as current:
        assert current.parsed is previous.parsed
    with pytest.raises(PermissionError, match="repository changed"):
        refresh(repository=PostgresNativeSourceEvidenceRepository(db), context=previous)
    allowed = False
    with pytest.raises(PermissionError, match="access denied"):
        refresh(repository=repo, context=previous)


def test_source_visibility_still_controls_catalog_and_body(isolated):
    saved = _publish(isolated, _audience_creation(isolated, True))
    assert saved is not None
    repo = PostgresNativeSourceEvidenceRepository(isolated)
    pin = _pin(SPACE, saved.published_revision_id, _lab_descriptors()[0])
    visible = _active(repo, audience_labels=["lab:hidden"], **pin)
    hidden = _active(repo, **pin)
    assert catalog(visible).sources and not catalog(hidden).sources
    for ref in catalog(visible).sources[0].evidence_ref_ids:
        assert read(visible, ref).status == "available"
        assert read(hidden, ref).status == "unavailable"
