"""Use an original source without a replacement admission or a snapshot writer."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

import pytest
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext import publish_native_text_source_evidence
from dungeonmind.application.vnext.converted_passage import (
    ConvertedExtensionIntent,
    ConvertedPassageIntent,
)
from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_add import RecordAddCommand
from dungeonmind.infrastructure.postgres.record_admission import (
    RecordAdmissionSelection,
    RecordAdmissionUse,
)
from dungeonmind.infrastructure.postgres.record_converted_passage import (
    ConvertedExtensionSelection,
    read_converted_passage,
)
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_preparation import _read
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors, _meta
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_native_source_evidence_extension import extension, publish
from tests.unit.test_vnext_prospective_publication import (
    _accepted,
    _assertion,
    _contribution,
    _entity,
    _publication,
)

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture(params=["original", "extension"])
def original(isolated, request):
    return _converted(isolated, extended=request.param == "extension")


def _converted(isolated, *, extended):
    db = isolated
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(db)
    parent = repo.publish_revision(genesis_command())
    domain, profile = _lab_descriptors()
    request = _request(space_id=SPACE, parent_revision_id=parent.revision.revision_id)
    receipt = publish_native_text_source_evidence(
        repository=repo, request=request, domain_contract=domain, semantic_profile=profile
    )
    extra = publish(repo, domain, profile, extension(repo, receipt)) if extended else None
    revision_id = repo.get_head(SPACE).head_revision_id
    old = repo.get_revision(SPACE, revision_id)
    convert_fixture(db, old.revision)
    key = (extra or receipt).bindings[0].evidence_ref_id

    def make(operation, revision):
        pin = RecordAdmissionSelection(
            SPACE,
            revision,
            repo.open_native_source_view(SPACE).epoch,
            receipt.admission_id,
            key,
            receipt.source_artifact_id,
            receipt.source_revision_id,
            request.expected_body_sha256,
        )
        if extra:
            pin = ConvertedExtensionSelection(**asdict(pin), extension_id=extra.extension_id)
        source = RecordAdmissionUse(pin, lambda _, selected: selected == pin)
        checked = read_converted_passage(db, selection=pin, authorize=source.authorize)
        assert checked.receipt == receipt and checked.extension == extra
        if extra:
            assert isinstance(checked.intent, ConvertedExtensionIntent)
            assert checked.intent.publication_id == receipt.admission_id
            assert checked.intent.extension_id == extra.extension_id
            assert checked.intent.extension_sha256 == canonical_sha256(
                extra.model_dump(mode="json")
            )
        items = [
            _entity(),
            _assertion(
                item_id="title",
                client_op_id="title",
                predicate="lab:title",
                value=LiteralValue(value=operation),
            ).model_copy(update={"metadata": _meta(key)}),
        ]
        return RecordAddCommand(
            contribution=_contribution(items),
            dispositions=tuple(_accepted(*(i.item_id for i in items))),
            publication=replace(_publication(revision), operation_ids=(operation,)),
            publication_id=operation,
            domain_contract=domain,
            semantic_profile=profile,
            source=source,
            source_intent=checked.intent,
            authorize=lambda *_: True,
        )

    return db, repo, receipt, make


def test_original_source_survives_first_write_and_descendant(original, monkeypatch):
    db, repo, receipt, make = original
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    parent = repo.get_head(SPACE).head_revision_id
    competing = make("rival", parent)
    stale = competing.prepare(db)
    saved = []
    for key in ("one", "two"):
        command = make(key, parent)
        evidence = command.source.selection.evidence_ref_id
        checked = _read(db, command, evidence_ref_ids={evidence})
        assert checked.parent.revision_id == parent
        assert checked.source_intent == command.source_intent
        with pytest.raises(PermissionError):
            _read(db, command, evidence_ref_ids={"other"})
        pin = command.prepare(db)
        assert command.read(db, pin) is None
        with ThreadPoolExecutor(max_workers=2) as workers:
            tasks = [workers.submit(command.dispatch, db, pin) for _ in range(2)]
            for task in tasks:
                task.result()
        result = command.read(db, pin)
        assert result.published_revision_id == pin.expected_published_revision_id
        saved.append((command, pin, result))
        parent = result.published_revision_id
    with pytest.raises(KnowledgeStaleParentRevisionError):
        competing.dispatch(db, stale)
    for command, pin, result in saved:
        command.dispatch(db, pin)
        assert command.read(db, pin) == result
    assert repo.get_head(SPACE).head_revision_id == parent
    assert repo.get_native_source_admission_receipt(SPACE, receipt.admission_id) == receipt
    with db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM dungeonmind.knowledge_native_source_admissions "
                "WHERE space_id=%s",
                (SPACE,),
            ).fetchone()["n"]
            == 1
        )


def test_no_substitution_or_unreviewed_dispatch(original):
    db, repo, _, make = original
    parent = repo.get_head(SPACE).head_revision_id
    command = make("test", parent)
    intent = command.prepare(db)
    for changes in (
        dict(admission_sha256="b" * 64),
        dict(parent_envelope_sha256="a" * 64),
        dict(evidence_sha256="c" * 64),
        dict(publication_id="other"),
        dict(source_epoch=True),
        dict(parent_revision_id="other"),
    ):
        altered = replace(command, source_intent=replace(command.source_intent, **changes))
        with pytest.raises(PersistenceIntegrityError):
            altered.dispatch(db, intent)
    with pytest.raises(PersistenceIntegrityError):
        replace(command, expected_parent_header_sha256="f" * 64).dispatch(db, intent)
    with pytest.raises(PermissionError):
        replace(command, source=replace(command.source, authorize=lambda *_: 1)).dispatch(
            db, intent
        )
    assert repo.get_head(SPACE).head_revision_id == parent


@pytest.mark.parametrize("sent", [True, False])
def test_withdrawal_blocks_use_but_permits_authorized_history(original, sent):
    db, repo, receipt, make = original
    command = make("test", repo.get_head(SPACE).head_revision_id)
    intent = command.prepare(db)
    recovery = replace(command, source=replace(command.source, authorize_recovery=lambda *_: True))
    with pytest.raises(PermissionError):
        recovery.read_withdrawn_commit(db, source_receipt=receipt)
    if sent:
        command.dispatch(db, intent)
        saved = command.read(db, intent)
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(PermissionError):
        command.read_withdrawn_commit(db, source_receipt=receipt)
    with pytest.raises(PermissionError):
        recovery.dispatch(db, intent)
    with pytest.raises(PermissionError):
        recovery.read(db, intent)
    altered = receipt.model_copy(update={"source_revision_id": "another"})
    with pytest.raises(PersistenceIntegrityError):
        recovery.read_withdrawn_commit(db, source_receipt=altered)
    outcome = recovery.read_withdrawn_commit(db, source_receipt=receipt)
    if sent:
        assert outcome.publication == intent and outcome.result == saved
    else:
        assert outcome is None


def test_extension_requires_the_exact_receipt_and_event(isolated):
    db, repo, root, make = _converted(isolated, extended=True)
    parent = repo.get_head(SPACE).head_revision_id
    command = make("test", parent)
    source = command.source
    selected = source.selection
    without_id = asdict(selected)
    del without_id["extension_id"]
    for wrong in (
        RecordAdmissionSelection(**without_id),
        replace(selected, revision_id=root.published_revision_id),
        replace(selected, extension_id="another"),
        replace(selected, admission_id="another"),
        replace(selected, evidence_ref_id=root.bindings[0].evidence_ref_id),
    ):
        with pytest.raises(PersistenceIntegrityError):
            read_converted_passage(db, selection=wrong, authorize=lambda *_: True)

    intent = command.prepare(db)
    proof = command.source_intent
    base = asdict(proof)
    del base["extension_id"], base["extension_sha256"]
    for altered in (
        ConvertedPassageIntent(**base),
        replace(proof, extension_id="another"),
        replace(proof, extension_sha256="f" * 64),
    ):
        with pytest.raises(PersistenceIntegrityError):
            replace(command, source_intent=altered).dispatch(db, intent)
    assert repo.get_head(SPACE).head_revision_id == parent


@pytest.mark.parametrize("change", ["span", "root", "intent"])
def test_extension_rechecked_at_publication(isolated, change):
    db, repo, _, make = _converted(isolated, extended=True)
    parent = repo.get_head(SPACE).head_revision_id
    command = make("test", parent)
    intent = command.prepare(db)
    selected = command.source.selection
    row = repo.get_native_source_evidence_extension_receipt(SPACE, selected.extension_id)
    payload = row.model_dump(mode="json")
    if change == "span":
        payload["proofs"][0]["slice_sha256"] = "0" * 64
    elif change == "root":
        payload["original_admission_sha256"] = "0" * 64
    else:
        payload["intent_sha256"] = "0" * 64
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        result = conn.execute(
            """UPDATE dungeonmind.knowledge_native_source_extensions
               SET receipt_payload=%s, record_fingerprint=%s
               WHERE space_id=%s AND extension_id=%s""",
            (Jsonb(payload), canonical_sha256(payload), SPACE, selected.extension_id),
        )
        assert result.rowcount == 1
    if change != "intent":
        with pytest.raises(PersistenceIntegrityError):
            read_converted_passage(db, selection=selected, authorize=lambda *_: True)
    with pytest.raises(PersistenceIntegrityError):
        command.dispatch(db, intent)
    assert repo.get_head(SPACE).head_revision_id == parent


def test_only_continuous_identical_converted_passages_survive_position_rewrites():
    from dungeonmind.infrastructure.postgres.record_converted_passage import _continuous_evidence

    def row(start, end, text="original", key="a"):
        return dict(record_id=key, start_at=start, end_at=end, body={"text": text})

    first, middle, last = row(1, 3), row(3, 4), row(4, None)
    other = row(1, 6, key="b")
    assert _continuous_evidence([first, middle, last, other], 1, 5) == [last, other]
    assert _continuous_evidence([first], 1, 2) == [first]
    for invalid in (
        [first, last],
        [first, row(3, 4, "changed"), last],
        [middle, last],
        [first, middle],
        [first, row(2, 4), last],
        [first, middle, last, row(1, 5, key="b")],
    ):
        with pytest.raises(PersistenceIntegrityError):
            _continuous_evidence(invalid, 1, 5)
