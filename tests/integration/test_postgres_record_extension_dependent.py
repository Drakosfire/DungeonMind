"""A later edit cites one selected record extension without readmitting its source."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from dungeonmind.application.vnext import publish_native_text_source_evidence
from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_add import RecordAddCommand
from dungeonmind.infrastructure.postgres.record_append import _header
from dungeonmind.infrastructure.postgres.record_extension_passage import RecordExtensionUse
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_extension_passage import _lookup
from tests.integration.test_postgres_record_extension_view import _command
from tests.integration.test_postgres_record_preparation import _read
from tests.integration.test_postgres_record_source import _counts, _operation
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors, _meta
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_prospective_publication import (
    _accepted,
    _assertion,
    _contribution,
    _entity,
    _publication,
)

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


def _ready(isolated, kind):
    db = isolated
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(db)
    genesis = repo.publish_revision(genesis_command()).revision
    domain, profile = _lab_descriptors()
    pins = dict(domain_contract=domain, semantic_profile=profile)
    text = "Map — harbor"
    if kind == "converted":
        root = publish_native_text_source_evidence(
            repository=repo,
            request=_request(space_id=SPACE, parent_revision_id=genesis.revision_id, body=text),
            **pins,
        )
        convert_fixture(db, repo.get_revision(SPACE, root.published_revision_id).revision)
    else:
        convert_fixture(db, genesis)
        admission = _operation(genesis, pins, body=text)
        prepared = admission.prepare(db)
        admission.dispatch(db, prepared)
        root = admission.read(db, prepared)

    with db.transaction() as conn:
        parent, _ = _header(conn, SPACE, root.publication_receipt.published_revision_id)
    writer = _command(parent, pins, root, root.source_authority_epoch, text.encode())
    return db, repo, root, writer, pins


@pytest.fixture(params=["converted", "record"])
def selected(isolated, request):
    db, repo, root, writer, pins = _ready(isolated, request.param)
    intent = writer.prepare(db)
    writer.dispatch(db, intent)
    added = writer.read(db, intent)
    lookup = _lookup(added)
    use = RecordExtensionUse(lookup, lambda _, pin: pin == lookup)
    items = [
        _entity(),
        _assertion(
            item_id="title",
            client_op_id="title",
            predicate="lab:title",
            value=LiteralValue(value="harbor"),
        ).model_copy(update={"metadata": _meta(lookup.evidence_ref_id)}),
    ]
    command = RecordAddCommand(
        contribution=_contribution(items),
        dispositions=tuple(_accepted(*(i.item_id for i in items))),
        publication=replace(_publication(lookup.revision_id), operation_ids=("later",)),
        publication_id="later",
        source=use,
        source_intent=intent,
        expected_parent_header_sha256=intent.header_sha256,
        authorize=lambda *_: True,
        **pins,
    )
    return db, repo, root, command


def test_prepare_commit_replay_and_stale_edit(selected, monkeypatch):
    db, _, root, command = selected
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    key = command.source.selection.evidence_ref_id
    prepared = _read(db, command, evidence_ref_ids={key})
    assert prepared.source_intent == command.source_intent
    assert [e.evidence_ref_id for e in prepared.dependencies.evidence] == [key]
    with pytest.raises(PermissionError):
        _read(db, command, evidence_ref_ids={root.bindings[0].evidence_ref_id})
    rival = replace(
        command,
        publication_id="rival",
        publication=replace(command.publication, operation_ids=("rival",)),
    )
    stale = rival.prepare(db)
    before = _counts(db)
    intent = command.prepare(db)
    assert command.read(db, intent) is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: command.dispatch(db, intent), range(2))) == [None, None]
    result = command.read(db, intent)
    assert result.published_revision_id == intent.expected_published_revision_id
    with pytest.raises(KnowledgeStaleParentRevisionError):
        rival.dispatch(db, stale)
    command.dispatch(db, intent)
    assert command.read(db, intent) == result
    after = _counts(db)
    assert after["events"] == before["events"] + 1
    assert all(after[k] == before[k] for k in ("terms", "spans", "admissions", "epoch"))


def test_exact_source_parent_and_current_authority(selected):
    db, repo, root, command = selected
    intent = command.prepare(db)
    for changed in (
        replace(command, expected_parent_header_sha256=None),
        replace(command, expected_parent_header_sha256="a" * 64),
        replace(command, source_intent=replace(command.source_intent, command_sha256="f" * 64)),
        replace(
            command,
            source_intent=replace(
                command.source_intent, publication_id=root.publication_receipt.publication_id
            ),
        ),
    ):
        with pytest.raises(PersistenceIntegrityError):
            changed.dispatch(db, intent)
    with pytest.raises(PermissionError):
        replace(command, source=replace(command.source, authorize=lambda *_: 1)).dispatch(
            db, intent
        )
    assert repo.get_head(SPACE).head_revision_id == command.source.selection.revision_id
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        conn.execute("UPDATE dungeonmind.knowledge_native_source_authority SET epoch=epoch+1")
    with pytest.raises(PermissionError):
        command.dispatch(db, intent)


@pytest.mark.parametrize("sent", [True, False])
def test_authorized_recovery_after_withdrawal(selected, sent):
    db, repo, root, command = selected
    intent = command.prepare(db)
    recovery = replace(command, source=replace(command.source, authorize_recovery=lambda *_: True))
    with pytest.raises(PermissionError):
        recovery.read_withdrawn_commit(db, source_receipt=root)
    if sent:
        command.dispatch(db, intent)
        saved = command.read(db, intent)
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=root.source_artifact_id,
        source_revision_id=root.source_revision_id,
    )
    with pytest.raises(PermissionError):
        command.read_withdrawn_commit(db, source_receipt=root)
    with pytest.raises(PermissionError):
        recovery.dispatch(db, intent)
    with pytest.raises(PermissionError):
        recovery.read(db, intent)
    altered = root.model_copy(update={"source_revision_id": "other"})
    with pytest.raises(PersistenceIntegrityError):
        recovery.read_withdrawn_commit(db, source_receipt=altered)
    outcome = recovery.read_withdrawn_commit(db, source_receipt=root)
    if sent:
        assert outcome.publication == intent and outcome.result == saved
    else:
        assert outcome is None
    early = replace(command.source.selection, source_epoch=root.source_authority_epoch)
    with pytest.raises(PersistenceIntegrityError):
        replace(recovery, source=replace(recovery.source, selection=early)).read_withdrawn_commit(
            db, source_receipt=root
        )
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        assert (
            conn.execute(
                """UPDATE dungeonmind.knowledge_native_source_extensions SET record_fingerprint=%s
               WHERE space_id=%s AND extension_id=%s""",
                ("f" * 64, SPACE, command.source.selection.extension_id),
            ).rowcount
            == 1
        )
    with pytest.raises(PersistenceIntegrityError):
        recovery.read_withdrawn_commit(db, source_receipt=root)
