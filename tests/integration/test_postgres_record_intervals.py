"""Mixed old and new passages on a single authorized source."""

from dataclasses import replace
from hashlib import sha256

import pytest
from psycopg import Connection

from dungeonmind.infrastructure.postgres.record_admission import RecordAdmissionSelection
from dungeonmind.infrastructure.postgres.record_intervals import (
    read_record_document_intervals_if_active,
    read_record_intervals_if_active,
)
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension_view import _setup

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("kind", ["converted", "record"])
def test_verified_ranges_never_load_the_graph_or_source_catalog(isolated, kind, monkeypatch):
    db, repo, _, root, prior, command = _setup(isolated, kind)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    added = command.read(db, intent)
    request = command.request
    pin = RecordAdmissionSelection(
        request.space_id,
        intent.expected_published_revision_id,
        added.source_authority_epoch,
        request.original_admission_id,
        root.bindings[0].evidence_ref_id,
        request.source_artifact_id,
        request.source_revision_id,
        request.expected_body_sha256,
    )
    length = len("Map — harbor".encode())
    pairs = ((8, length), (0, 2), (0, 3), (0, length))
    execute = Connection.execute

    def bounded(conn, statement, *args, **kwargs):
        sql = " ".join(str(statement).lower().split())
        assert "jsonb_agg" not in sql and "order by position_override" not in sql
        if "from dungeonmind.knowledge_record_versions" in sql:
            assert "record_id=" in sql or "start_at=" in sql
        return execute(conn, statement, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", bounded)

    def read(selection=pin, intervals=pairs, grant=True):
        return read_record_intervals_if_active(
            db,
            selection=selection,
            intervals=intervals,
            project=command.project,
            source_projection=command.source_projection,
            authorize=lambda _, selected, requested: (
                selected == selection and requested == intervals and grant
            ),
        )

    def document(selection=pin, grant=True):
        return read_record_document_intervals_if_active(
            db,
            selection=selection,
            project=command.project,
            source_projection=command.source_projection,
            authorize=lambda _, selected: selected == selection and grant,
        )

    added_span, first, whole = read()
    assert document() == (first, whole, added_span)
    with pytest.raises(PermissionError):
        document(grant=1)
    with pytest.raises(PermissionError):
        document(replace(pin, revision_id=request.expected_parent_revision_id))
    with pytest.raises(PermissionError):
        document(replace(pin, source_epoch=pin.source_epoch - 1))
    assert added_span.evidence_ref_id == added.bindings[0].evidence_ref_id
    assert added_span.slice_sha256 == sha256(b"harbor").hexdigest()
    assert (
        first.evidence_ref_id == (prior.bindings[0] if prior else root.bindings[1]).evidence_ref_id
    )
    assert first.evidence_role == ("support" if prior else "context")
    assert whole.evidence_ref_id == pin.evidence_ref_id
    assert read(intervals=((1, 3),)) == ()
    with pytest.raises(ValueError):
        read(intervals=((1, 2), (1, 2)))
    with pytest.raises(PermissionError):
        read(grant=1)
    with pytest.raises(PermissionError):
        read(replace(pin, revision_id=request.expected_parent_revision_id))
    epoch = repo.withdraw_native_source(
        space_id=pin.space_id,
        source_artifact_id=pin.source_artifact_id,
        source_revision_id=pin.source_revision_id,
    )
    with pytest.raises(PermissionError):
        read(replace(pin, source_epoch=epoch))
    with pytest.raises(PermissionError):
        document(replace(pin, source_epoch=epoch))
