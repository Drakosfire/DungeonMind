"""Source selection precedes the assertion it will support."""

from dataclasses import replace
from functools import partial

import pytest

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.application.vnext.native_source_access import open_admitted_native_text
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
from dungeonmind.infrastructure.postgres.record_passage import open_record_passage_if_active
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_head import root
from tests.integration.test_postgres_record_object import _projection
from tests.integration.test_postgres_record_passage import passage
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "isolated", "passage", "root"]
pytestmark = pytest.mark.integration


def _open(db, rid, key):
    def permit(conn, space, revision, evidence):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return (space, revision, evidence) == (SPACE, rid, key)

    return partial(
        open_record_passage_if_active,
        db,
        space_id=SPACE,
        revision_id=rid,
        evidence_ref_id=key,
        authorize=permit,
        project=lambda head: RecordAssertionProjection(
            _projection(revision_id=head.revision_id),
            *_lab_descriptors(),
            AlwaysAdmitPolicy("lab.always"),
        ),
        source_projection=lambda _, rows: [row[0] for row in rows],
    )


def test_selected_witness_at_reviewed_revision(passage, monkeypatch):
    db, receipt, command, sibling = passage
    pin = command.source.selection
    key = pin.evidence_ref_id
    read = _open(db, pin.revision_id, key)
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    command.dispatch(db, command.prepare(db))
    with read() as selected:
        assert selected.head.revision_id == pin.revision_id
        assert selected.access.parsed.get_evidence(sibling) is None
        assert open_admitted_native_text(selected.access, sibling).status == "unavailable"
        opened = open_admitted_native_text(selected.access, key)
        assert opened.status == "available"
        assert opened.body_sha256 == pin.body_sha256
        assert opened.body_text[opened.span_start_byte : opened.span_end_byte] == "West"
    with pytest.raises(PermissionError), read(evidence_ref_id=sibling):
        pytest.fail("substituted evidence")
    with pytest.raises(PersistenceIntegrityError), _open(db, pin.revision_id, "missing")():
        pytest.fail("unknown evidence")

    def hide(space, rows):
        return [row[0].model_copy(update={"status": "retracted"}) for row in rows]

    with pytest.raises(PermissionError), read(source_projection=hide):
        pytest.fail("hidden witness")
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(PermissionError), read():
        pytest.fail("withdrawn witness")


def test_unrelated_projection_cannot_open_source(passage):
    db, _, command, _ = passage
    pin = command.source.selection
    read = _open(db, pin.revision_id, pin.evidence_ref_id)
    project = read.keywords["project"]
    with pytest.raises(PersistenceIntegrityError, match="projection mismatch"), read(
        project=lambda head: project(replace(head, revision_id="other"))
    ):
        pytest.fail("wrong scope")


def test_snapshot_delegates_only_after_authorization(isolated, root):
    read = _open(isolated, root.revision_id, "absent")
    with pytest.raises(PermissionError), read(authorize=lambda *_: 1):
        pytest.fail("implicit approval")
    with read() as selected:
        assert selected is None
