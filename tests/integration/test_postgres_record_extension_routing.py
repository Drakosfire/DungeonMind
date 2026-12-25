"""Original extension requests keep their exact meaning across conversion."""

from dataclasses import replace
from hashlib import sha256

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_extension import RecordExtensionCommand
from dungeonmind.infrastructure.postgres.record_extension_routing import (
    resolve_record_extension_if_active,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import _snapshot_seed, isolated
from tests.integration.test_postgres_record_extension_view import _command, _setup
from tests.integration.test_postgres_record_source import _counts
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_native_source_evidence_extension import extension

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


def _resolve(db, command, authorize=None):
    def allow(conn, req):
        return req == command.request

    return resolve_record_extension_if_active(
        db,
        request=command.request,
        project=command.project,
        source_projection=command.source_projection,
        authorize=authorize or allow,
    )


@pytest.mark.parametrize("kind", ["converted", "record"])
def test_admission_id_resolves_authorized_seed_and_replays(isolated, kind):
    db, repo, _, root, _, command = _setup(isolated, kind)
    initial = _counts(db)
    access = [True]
    routed = _resolve(db, command, lambda conn, req: access[0])
    assert isinstance(routed, RecordExtensionCommand)
    assert routed.evidence_ref_id == root.bindings[0].evidence_ref_id
    intent = routed.prepare(db)
    assert _counts(db) == initial
    access[0] = False
    with pytest.raises(PermissionError):
        routed.dispatch(db, intent)
    access[0] = True
    routed.dispatch(db, intent)
    sent = routed.read(db, intent)
    again = _resolve(db, command)
    assert again.prepare(db) == intent
    again.dispatch(db, intent)
    assert again.read(db, intent) == sent
    assert _counts(db)["events"] == initial["events"] + 1
    wrong = command.request.model_copy(update={"original_admission_id": "other"})
    with pytest.raises(PersistenceIntegrityError):
        _resolve(db, replace(command, request=wrong))
    repo.withdraw_native_source(
        space_id=command.request.space_id,
        source_artifact_id=root.source_artifact_id,
        source_revision_id=root.source_revision_id,
    )
    with pytest.raises(PermissionError):
        _resolve(db, command)


def test_only_snapshot_storage_delegates(isolated):
    db, genesis, pins = _snapshot_seed(isolated)
    repo = PostgresNativeSourceEvidenceRepository(db)
    text = "Map — harbor"
    root = publish_native_text_source_evidence(
        repository=repo,
        request=_request(
            space_id=genesis.space_id, parent_revision_id=genesis.revision_id, body=text
        ),
        **pins,
    )
    parent = repo.get_revision(genesis.space_id, root.published_revision_id).revision
    command = _command(parent, pins, root, root.source_authority_epoch, text.encode())
    with pytest.raises(PermissionError):
        _resolve(db, command, lambda *_: 1)
    assert _resolve(db, command) is None
    convert_fixture(db, parent)
    assert isinstance(_resolve(db, command), RecordExtensionCommand)


def test_recover_preconversion_request_after_new_record_child(isolated, monkeypatch):
    db, repo, _, root, legacy, command = _setup(isolated, "converted")
    intent = command.prepare(db)
    command.dispatch(db, intent)
    prior = extension(repo, root, start=0, end=3)
    prior.expected_parent_revision_id = legacy.publication_receipt.expected_parent_revision_id
    prior.expected_source_authority_epoch = legacy.source_authority_epoch - 1
    prior.expected_body_sha256 = command.request.expected_body_sha256
    prior.spans[0].expected_slice_sha256 = sha256(b"Map").hexdigest()
    original = replace(command, request=prior)
    before = _counts(db)
    execute = Connection.execute

    def guard(conn, query, *args, **kwargs):
        sql = " ".join(str(query).lower().split())
        assert "graph_payload" not in sql.replace("graph_payload_sha256", "").replace(
            "graph_payload is not null", ""
        )
        return execute(conn, query, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", guard)
        assert _resolve(db, original) == legacy
    assert _counts(db) == before
    different = prior.model_copy(deep=True)
    different.spans[0].client_ref = "substitute"
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        _resolve(db, replace(original, request=different))

    def hidden(space, rows):
        return [r[0].model_copy(update={"status": "retracted"}) for r in rows]

    with pytest.raises(PermissionError):
        _resolve(db, replace(original, source_projection=hidden))
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        assert (
            conn.execute(
                """UPDATE dungeonmind.knowledge_native_source_extensions SET record_fingerprint=%s
               WHERE space_id=%s AND extension_id=%s""",
                ("f" * 64, prior.space_id, prior.extension_id),
            ).rowcount
            == 1
        )
    with pytest.raises(PersistenceIntegrityError):
        _resolve(db, original)
    assert _counts(db) == before
