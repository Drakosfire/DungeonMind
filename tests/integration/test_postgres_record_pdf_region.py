"""PDF region registration only touches the selected upload and new evidence."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres import record_pdf_region as pdf
from dungeonmind.infrastructure.postgres.record_head import read_record_head_if_active
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_extension import _graph
from tests.integration.test_postgres_record_pdf_inventory import _blocked, _convert_head, _evidence
from tests.integration.test_postgres_record_source import _counts
from tests.integration.test_postgres_vnext_pdf_deletion import _pdf, _region
from tests.unit.test_vnext_cas_publication import NOW, SPACE

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


def _head(db):
    return read_record_head_if_active(
        db, space_id=SPACE, expected_revision_id=None, authorize=lambda *_: True
    )


def _args(db, revision):
    head, region = _head(db), _region(revision)
    return dict(
        head=head,
        region=region,
        created_at=NOW,
        authorize=lambda _, pin, selection: pin == head and selection == region,
    )


def test_concurrent_retry_reuse_and_erasure_guard(copy_db, monkeypatch):
    db = copy_db
    repo, host, _, _, revision = _pdf(SimpleNamespace(database=db))
    expected = _evidence(repo, revision)
    _convert_head(db, repo)
    args = _args(db, revision)
    before = _counts(db)
    with monkeypatch.context() as patch:

        def lost(*args, **kwargs):
            raise RuntimeError("reply lost")

        patch.setattr(pdf, "read_record_append", lost)
        with pytest.raises(RuntimeError, match="reply lost"):
            pdf.register_record_pdf_region(db, **args)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: pdf.register_record_pdf_region(db, **args), range(2))
    assert first == second and first.evidence.model_dump(mode="json") == expected
    assert _head(db).revision_id == first.revision_id
    assert pdf.register_record_pdf_region(db, **_args(db, revision)) == first
    assert _counts(db) == dict(before, events=before["events"] + 1, records=before["records"] + 1)
    assert _graph(db, SPACE, first.revision_id)["evidence"] == [expected]
    assert _blocked(host, revision)["graph_evidence"] == 1
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=revision.source_artifact_id,
        source_revision_id=revision.source_revision_id,
    )
    with pytest.raises(PermissionError):
        pdf.register_record_pdf_region(db, **args)
    assert host.api.preview(request=host.request("world", SPACE))


@pytest.mark.parametrize(
    "fault", ["denied", "private", "changed", "invalid", "withdrawn", "damaged"]
)
def test_unavailable_or_changed_source_cannot_publish(copy_db, fault):
    db = copy_db
    repo, _, _, _, revision = _pdf(SimpleNamespace(database=db), private=fault == "private")
    _convert_head(db, repo)
    args = _args(db, revision)
    if fault == "denied":
        args["authorize"] = lambda *_: False
    elif fault == "changed":
        from dataclasses import replace

        args["head"] = replace(args["head"], source_epoch=args["head"].source_epoch + 1)
        args["authorize"] = lambda *_: True
    elif fault == "invalid":
        args["region"].page = 2
    elif fault == "withdrawn":
        repo.withdraw_native_source(
            space_id=SPACE,
            source_artifact_id=revision.source_artifact_id,
            source_revision_id=revision.source_revision_id,
        )
    elif fault == "damaged":
        with db.transaction() as conn:
            conn.execute(
                "UPDATE dungeonmind.knowledge_native_pdf_sources SET body_bytes=%s "
                "WHERE space_id=%s",
                (b"%PDF-incorrect", SPACE),
            )
    before = _counts(db)
    with pytest.raises((PermissionError, PersistenceIntegrityError, ValueError)):
        pdf.register_record_pdf_region(db, **args)
    assert _counts(db) == before


def test_only_one_registration_and_no_full_graph_read(copy_db, monkeypatch):
    from psycopg import Connection

    db = copy_db
    repo, _, _, _, revision = _pdf(SimpleNamespace(database=db))
    _convert_head(db, repo)
    args = _args(db, revision)
    before = _counts(db)
    execute = Connection.execute

    def bounded(conn, query, *params, **kwargs):
        sql = " ".join(str(query).lower().split())
        columns = sql.replace("graph_payload_sha256", "").replace("graph_payload is not null", "")
        assert "graph_payload" not in columns
        if "from dungeonmind.knowledge_record_versions" in sql:
            assert any(key in sql for key in ("record_id=", "start_at=", "end_at="))
        return execute(conn, query, *params, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", bounded)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda _: pdf.register_record_pdf_region(db, **args), range(2))
        assert first == second
    assert _counts(db) == dict(before, events=before["events"] + 1, records=before["records"] + 1)


def test_revoked_before_dispatch(copy_db):
    db = copy_db
    repo, _, _, _, revision = _pdf(SimpleNamespace(database=db))
    _convert_head(db, repo)
    args = _args(db, revision)
    allowed = iter((True, False))
    args["authorize"] = lambda *_: next(allowed)
    before = _counts(db)
    with pytest.raises(PermissionError):
        pdf.register_record_pdf_region(db, **args)
    assert _counts(db) == before


def test_deleting_earlier_entity_preserves_registration_history(copy_db):
    from tests.integration.test_postgres_record_deletion_confirm import _fence
    from tests.integration.test_postgres_record_export import _export
    from tests.integration.test_postgres_vnext_deletion import Host, _graph
    from tests.integration.test_postgres_vnext_pdf_deletion import _upload

    db = copy_db
    pg = SimpleNamespace(database=db)

    _graph(pg)
    repo = PostgresNativeSourceEvidenceRepository(db)
    _, _, revision = _upload(repo)
    _convert_head(db, repo)
    registration = pdf.register_record_pdf_region(db, **_args(db, revision))
    host = Host(pg)
    fence = _fence(host, "entity", "ent:alice")
    saved = host.api.confirm(**fence, confirmed=True)
    assert _export(db, registration.revision_id) is None
    after = _export(db, saved["result_revision_id"])
    assert (
        after
        and b"ent:alice" not in after
        and registration.evidence.evidence_ref_id.encode() in after
    )
    assert _fence(Host(pg), "entity", "ent:bob")
