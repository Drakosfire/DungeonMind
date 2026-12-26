"""Source status and document history use verified receipts across conversion."""

import re
from dataclasses import replace

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.native_source_access import open_admitted_native_text
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_source_receipts import (
    SourceOriginPage,
    read_origin_receipts,
    read_source_receipt,
)
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_source_catalog import _active
from tests.integration.test_postgres_record_source_view import mixed
from tests.unit.test_vnext_native_source_admission import _domain

__all__ = ["isolated", "mixed"]
pytestmark = pytest.mark.integration


def test_recover_receipts_without_snapshot_or_access_grant(mixed, monkeypatch):
    db, space, _, receipts = mixed
    old, first, second = receipts
    key = first.publication_receipt.publication_id
    sql = []
    execute = Connection.execute

    def trace(conn, statement, *args, **kwargs):
        sql.append(str(statement))
        return execute(conn, statement, *args, **kwargs)

    def read(identifier):
        return read_source_receipt(
            db,
            space_id=space,
            admission_id=identifier,
            authorize=lambda _, selected, operation: (selected, operation) == (space, identifier),
        )

    monkeypatch.setattr(Connection, "execute", trace)
    assert read(old.admission_id) == old
    assert read(key) == first
    assert read(second.publication_receipt.publication_id) == second
    assert read("missing") is None
    with pytest.raises(PermissionError):
        read_source_receipt(db, space_id=space, admission_id=key, authorize=lambda *_: 1)
    assert not any(re.search(r"\bgraph_payload\b(?! IS NOT NULL)|jsonb_agg", q, re.I) for q in sql)
    repo = PostgresNativeSourceEvidenceRepository(db)

    def open_body():
        context = _active(
            repo,
            space_id=space,
            revision_id=first.publication_receipt.published_revision_id,
            domain_contract=_domain(),
        )
        return open_admitted_native_text(context, first.bindings[0].evidence_ref_id)

    assert open_body().status == "available"
    epoch = repo.withdraw_native_source(
        space_id=space,
        source_artifact_id=first.source_artifact_id,
        source_revision_id=first.source_revision_id,
    )
    assert read(key) == first
    view = repo.open_native_source_view(space)
    assert view.epoch == epoch
    denied = open_body()
    assert denied.status == "unavailable" and denied.body_text is None


def test_bounded_origin_pages(mixed, monkeypatch):
    db, space, _, (_, first, second) = mixed
    page = SourceOriginPage(space, "lab", "map", second.source_authority_epoch)
    execute = Connection.execute

    def metadata(conn, statement, *args, **kwargs):
        assert "body_bytes" not in str(statement)
        assert "knowledge_record_versions" not in str(statement)
        return execute(conn, statement, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", metadata)

    def read(**changes):
        pin = replace(page, **changes)
        return read_origin_receipts(db, page=pin, authorize=lambda _, selected: selected == pin)

    assert read() == (first, second)
    assert read(limit=1) == (first,)
    assert read(through_epoch=first.source_authority_epoch) == (first,)
    assert read(after_epoch=first.source_authority_epoch) == (second,)
    assert read(namespace="elsewhere") == ()
    assert read(object_id="other") == ()
    with pytest.raises(ValueError):
        read(limit=101)
    with pytest.raises(PermissionError):
        read_origin_receipts(db, page=page, authorize=lambda *_: False)


def test_damaged_record_source_is_not_a_miss(mixed):
    db, space, _, (_, first, _) = mixed
    key = first.publication_receipt.publication_id
    with db.transaction() as conn:
        conn.execute(
            """UPDATE dungeonmind.knowledge_native_source_admissions SET body_bytes='bad'
               WHERE space_id=%s AND admission_id=%s""",
            (space, key),
        )
    with pytest.raises(PersistenceIntegrityError):
        read_source_receipt(db, space_id=space, admission_id=key, authorize=lambda *_: True)


def test_origin_spans_both_writers_without_changing_snapshot_api(isolated):
    from dungeonmind.application.vnext.native_source_admission import (
        publish_native_text_source_evidence,
    )
    from tests.integration.record_conversion import convert_fixture
    from tests.integration.test_postgres_record_append import _snapshot_seed
    from tests.integration.test_postgres_record_source import _operation

    db, parent, pins = _snapshot_seed(isolated)
    space = parent.space_id
    repo = PostgresNativeSourceEvidenceRepository(db)
    older = _operation(parent, pins, key="source:older")
    legacy = publish_native_text_source_evidence(repository=repo, request=older.request, **pins)
    current = repo.get_revision(space, legacy.published_revision_id).revision
    convert_fixture(db, current)
    newer = _operation(current, pins, key="source:newer", body="A second map")
    intent = newer.prepare(db)
    newer.dispatch(db, intent)
    saved = newer.read(db, intent)
    assert saved is not None
    page = SourceOriginPage(space, "lab", "map", saved.source_authority_epoch)
    assert read_origin_receipts(db, page=page, authorize=lambda *_: True) == (legacy, saved)
    with pytest.raises(PersistenceIntegrityError):
        repo.get_native_source_admission_receipt(space, newer.request.admission_id)
