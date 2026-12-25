"""Source views resolve existing record extension rows without changing snapshot APIs."""

from hashlib import sha256

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.contracts.vnext.native_source import NativeSourceEvidenceExtensionV1
from dungeonmind.contracts.vnext.projection import ProjectionRequest
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_append import _header
from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
from dungeonmind.infrastructure.postgres.record_extension import RecordExtensionCommand
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import _snapshot_seed, isolated
from tests.integration.test_postgres_record_source import _operation
from tests.unit.test_vnext_native_source_admission import NOW, _request
from tests.unit.test_vnext_native_source_evidence_extension import extension, publish

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


def _command(parent, pins, root, epoch, body):
    request = NativeSourceEvidenceExtensionV1(
        space_id=parent.space_id,
        extension_id="extension:harbor",
        original_admission_id=root.publication_receipt.publication_id,
        source_artifact_id=root.source_artifact_id,
        source_revision_id=root.source_revision_id,
        expected_parent_revision_id=parent.revision_id,
        expected_body_sha256=sha256(body).hexdigest(),
        expected_source_authority_epoch=epoch,
        created_at=NOW,
        spans=[
            dict(
                client_ref="place",
                evidence_role="support",
                start_byte=8,
                end_byte=len(body),
                expected_slice_sha256=sha256(body[8:]).hexdigest(),
            )
        ],
    )
    seed = root.bindings[0].evidence_ref_id
    return RecordExtensionCommand(
        request=request,
        evidence_ref_id=seed,
        authorize=lambda conn, req, key: req.space_id == parent.space_id and key == seed,
        project=lambda head: RecordAssertionProjection(
            ProjectionRequest(
                space_id=head.space_id,
                revision_id=head.revision_id,
                scope_selector={"include_unscoped": True},
                standing_selector=["established"],
            ),
            **pins,
            domain_policy=AlwaysAdmitPolicy(pins["domain_contract"].admission_policy_id),
        ),
        source_projection=lambda _, rows: [row[0] for row in rows],
    )


def _setup(isolated, kind):
    db, genesis, pins = _snapshot_seed(isolated)
    repo = PostgresNativeSourceEvidenceRepository(db)
    space = genesis.space_id
    text = "Map — harbor"
    legacy = None
    if kind == "converted":
        root = publish_native_text_source_evidence(
            repository=repo,
            request=_request(space_id=space, parent_revision_id=genesis.revision_id, body=text),
            **pins,
        )
        prior = extension(repo, root, start=0, end=3)
        prior.expected_body_sha256 = sha256(text.encode()).hexdigest()
        prior.spans[0].expected_slice_sha256 = sha256(b"Map").hexdigest()
        legacy = publish(repo, pins["domain_contract"], pins["semantic_profile"], prior)
        saved = repo.get_revision(space, legacy.publication_receipt.published_revision_id)
        convert_fixture(db, saved.revision)
    else:
        convert_fixture(db, genesis)
        source = _operation(genesis, pins, body=text)
        prepared = source.prepare(db)
        source.dispatch(db, prepared)
        root = source.read(db, prepared)
    rid = repo.get_head(space).head_revision_id
    with db.transaction() as conn:
        parent, _ = _header(conn, space, rid)
    before = repo.open_native_source_view(space)
    return db, repo, before, root, legacy, _command(parent, pins, root, before.epoch, text.encode())


@pytest.fixture(params=["converted", "record"])
def extended(isolated, request):
    db, repo, before, root, legacy, command = _setup(isolated, request.param)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    proof = command.read(db, intent)
    assert proof is not None
    return db, repo, before, root, legacy, proof


def test_view_resolves_original_and_added_spans(extended, monkeypatch):
    _, repo, before, root, legacy, proof = extended
    space = proof.space_id
    pair = (root.source_artifact_id, root.source_revision_id)
    key = (*pair, proof.bindings[0].span_id)
    other = (*pair, (legacy or root).bindings[0].span_id)
    assert before.get_native_text_sources((key,)) == (None,)
    view = repo.open_native_source_view(space)
    single = view.get_native_text_source(
        source_artifact_id=pair[0], source_revision_id=pair[1], span_id=key[-1]
    )
    assert single.span_proof == proof.proofs[0]
    assert single.authority_epoch == before.epoch + 1
    execute = Connection.execute

    def inspect(conn, query, *args, **kwargs):
        assert "knowledge_revisions" not in str(query)
        assert "knowledge_record_versions" not in str(query)
        return execute(conn, query, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", inspect)
        first, second, repeated = view.get_native_text_sources((key, other, key))
    assert first == single == repeated
    assert second.span_proof.span_id == other[-1]
    with pytest.raises(PersistenceIntegrityError):
        repo.get_native_source_evidence_extension_receipt(space, proof.extension_id)
    repo.withdraw_native_source(
        space_id=space, source_artifact_id=pair[0], source_revision_id=pair[1]
    )
    assert view.get_native_text_sources((key,)) == (single,)
    (after,) = repo.open_native_source_view(space).get_native_text_sources((key,))
    assert after.source_artifact.status == "retracted"


@pytest.mark.parametrize("damage", ["fingerprint", "epoch", "publication"])
def test_view_rejects_inconsistent_companion(extended, damage):
    db, repo, _, root, _, proof = extended
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        if damage == "publication":
            result = conn.execute(
                """UPDATE dungeonmind.knowledge_publication_receipts SET record_fingerprint=%s
                   WHERE space_id=%s AND publication_id=%s""",
                ("f" * 64, proof.space_id, proof.extension_id),
            )
        elif damage == "epoch":
            result = conn.execute(
                """UPDATE dungeonmind.knowledge_native_source_extensions
                   SET source_authority_epoch=source_authority_epoch-1
                   WHERE space_id=%s AND extension_id=%s""",
                (proof.space_id, proof.extension_id),
            )
        else:
            result = conn.execute(
                """UPDATE dungeonmind.knowledge_native_source_extensions SET record_fingerprint=%s
                   WHERE space_id=%s AND extension_id=%s""",
                ("0" * 64, proof.space_id, proof.extension_id),
            )
        assert result.rowcount == 1
    key = (root.source_artifact_id, root.source_revision_id, proof.bindings[0].span_id)
    with pytest.raises(PersistenceIntegrityError):
        repo.open_native_source_view(proof.space_id).get_native_text_sources((key,))
