"""Exercise guest copy proof and replay using the real PostgreSQL record writer."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from dungeonmind.application.vnext.errors import KnowledgePublicationIdempotencyConflictError
from dungeonmind.application.vnext.native_source_access import (
    list_admitted_native_text_sources,
    open_admitted_native_text,
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.world_copy import NativeWorldCopyError, copy_native_world
from dungeonmind.contracts.vnext.native_source import NativeTextSourceOriginV1
from dungeonmind.contracts.vnext.prospective import DurableEntityRef, ProspectiveEntityRefValue
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_append,
    record_export,
    record_import,
    vnext_sources,
)
from dungeonmind.infrastructure.postgres import record_world_copy as adapter
from dungeonmind.infrastructure.postgres.record_copy_link import (
    CopiedRecordAppendSelection,
    CopiedRecordLink,
    CopiedRecordLinkSelection,
    CopiedRecordNode,
    CopiedRecordNodeSelection,
    read_copied_record_link,
    read_current_copied_record_appends,
    read_current_copied_record_node,
)
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.conftest import record_schema
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated, seed
from tests.integration.test_postgres_record_source import _operation
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_native_source_admission import NOW, _request

__all__ = ["admitted", "isolated", "seed"]
pytestmark = pytest.mark.integration


@pytest.fixture
def record_seed(seed):
    with record_schema(seed[0]):
        yield seed


@pytest.fixture
def record_admitted(admitted):
    with record_schema(admitted[0]):
        yield admitted


@pytest.mark.parametrize("admitted", ["native_only"], indirect=True)
def test_record_copy_preserves_entities_and_remaps_evidence(record_admitted, monkeypatch):
    db, receipt, make = record_admitted
    repo = PostgresNativeSourceEvidenceRepository(db)
    parent = receipt.publication_receipt.published_revision_id
    command = make("copy-template-person", parent)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    pin = command.read(db, intent).published_revision_id
    source = json.loads(repo._read_record_graph(intent.space_id, pin)._payload_json)
    params = dict(
        operation_id="guest:copy-full",
        source_space_id=intent.space_id,
        source_revision_id=pin,
        created_at=NOW,
        domain_contract=command.domain_contract,
        semantic_profile=command.semantic_profile,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: adapter.copy_record_native_world(db, **params), range(2))
    assert first == second
    assert first.space_id != params["source_space_id"]
    result = json.loads(repo._read_record_graph(first.space_id, first.revision_id)._payload_json)
    assert result["entities"] == source["entities"]
    original_refs = {item["evidence_ref_id"] for item in source["evidence"]}
    copied_refs = {item["evidence_ref_id"] for item in result["evidence"]}
    assert len(copied_refs) == len(original_refs) and copied_refs.isdisjoint(original_refs)
    for old, new in zip(source["assertions"], result["assertions"], strict=True):
        assert old["assertion_id"] == new["assertion_id"]
        assert set(new["metadata"]["evidence_ref_ids"]) <= copied_refs
    context = open_native_text_source_access_context(
        repository=repo, space_id=first.space_id, revision_id=first.revision_id,
        domain_contract=command.domain_contract,
    )
    assert all(open_admitted_native_text(context, ref).status == "available" for ref in copied_refs)
    assert adapter.read_native_copy_completion(
        db, space_id=first.space_id, expected_revision_id=first.revision_id,
    )
    assert not adapter.read_native_copy_completion(
        db, space_id=first.space_id, expected_revision_id=pin,
    )
    saved = dict(copy_space_id=first.space_id, copy_revision_id=first.revision_id, **params)
    allocation = repo.get_space_provisioning_receipt(f"native-world-copy:{params['operation_id']}")
    assert allocation is not None
    selection = adapter.SavedRecordWorldCopy(
        params["operation_id"], params["source_space_id"], params["source_revision_id"],
        first.space_id, first.revision_id, NOW,
    )

    def resolve_genesis(revision):
        assert revision.space_id == first.space_id
        assert revision.revision_id == allocation.publication_receipt.published_revision_id
        return params["domain_contract"], params["semantic_profile"]

    def forbid_rows(*_args, **_kwargs):
        pytest.fail("saved copy reopening read the original copy rows")

    with monkeypatch.context() as scoped:
        counts = []
        read_allocation = adapter._read_space_provisioning_receipt
        read_head = adapter._registered_header

        def observe_allocation(conn, allocation_id):
            counts.append(("allocation", conn))
            return read_allocation(conn, allocation_id)

        def observe_head(conn, space_id, expected):
            counts.append(("head", conn))
            return read_head(conn, space_id, expected)

        scoped.setattr(adapter, "_read_space_provisioning_receipt", observe_allocation)
        scoped.setattr(adapter, "_registered_header", observe_head)
        scoped.setattr(adapter, "_verify_transition", forbid_rows)
        assert adapter.reopen_bound_record_native_world(
            db, selection=selection, resolve_descriptors=resolve_genesis,
        ) == adapter.OpenedRecordWorldCopy(
            first, (params["domain_contract"], params["semantic_profile"]),
        )
        assert [kind for kind, _ in counts] == ["allocation", "head"]
        assert counts[0][1] is counts[1][1]
        assert adapter.reopen_bound_record_native_world(
            db, selection=replace(selection, copy_revision_id=pin),
            resolve_descriptors=resolve_genesis,
        ) is None
        with pytest.raises(PersistenceIntegrityError, match="allocation"):
            adapter.reopen_bound_record_native_world(
                db, selection=replace(selection, copy_space_id=params["source_space_id"]),
                resolve_descriptors=resolve_genesis,
            )
        with pytest.raises(PersistenceIntegrityError, match="completion binding"):
            adapter.reopen_bound_record_native_world(
                db, selection=replace(selection, created_at=NOW + timedelta(seconds=1)),
                resolve_descriptors=resolve_genesis,
            )

    with monkeypatch.context() as scoped:
        scoped.setattr(adapter, "_verify_transition", forbid_rows)
        assert adapter.reopen_record_native_world(db, **saved) == first
        assert adapter.reopen_record_native_world(
            db, **{**saved, "copy_revision_id": pin},
        ) is None
        with pytest.raises(PersistenceIntegrityError, match="allocation"):
            adapter.reopen_record_native_world(
                db, **{**saved, "copy_space_id": params["source_space_id"]},
            )
        with pytest.raises(PersistenceIntegrityError, match="completion binding"):
            adapter.reopen_record_native_world(
                db, **{**saved, "created_at": NOW + timedelta(seconds=1)},
            )
        with db.transaction() as conn:
            stored = conn.execute(
                """SELECT record_fingerprint FROM dungeonmind.knowledge_publication_receipts
                   WHERE space_id=%s AND publication_id='native-copy-complete'""",
                (first.space_id,),
            ).fetchone()
            conn.execute(
                """UPDATE dungeonmind.knowledge_publication_receipts
                   SET record_fingerprint=repeat('0',64)
                   WHERE space_id=%s AND publication_id='native-copy-complete'""",
                (first.space_id,),
            )
        with pytest.raises(PersistenceIntegrityError, match="receipt drift"):
            adapter.reopen_record_native_world(db, **saved)
        with pytest.raises(PersistenceIntegrityError, match="receipt drift"):
            adapter.reopen_bound_record_native_world(
                db, selection=selection, resolve_descriptors=resolve_genesis,
            )
        with db.transaction() as conn:
            conn.execute(
                """UPDATE dungeonmind.knowledge_publication_receipts
                   SET record_fingerprint=%s
                   WHERE space_id=%s AND publication_id='native-copy-complete'""",
                (stored["record_fingerprint"], first.space_id),
            )
    assert repo.get_head(params["source_space_id"]).head_revision_id == pin
    with db.transaction() as conn:
        assert conn.execute(
            """SELECT bool_and(record_backed AND graph_payload IS NULL) AS all_records
               FROM dungeonmind.knowledge_revisions WHERE space_id=%s""", (first.space_id,),
        ).fetchone()["all_records"]
        assert not conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_native_read_artifacts WHERE space_id=%s""",
            (first.space_id,),
        ).fetchone()

    host = Host(SimpleNamespace(database=db), first.space_id)
    request = host.request("entity", result["entities"][0]["entity_id"])
    args = host.fence(host.api.preview(request=request))
    assert host.api.confirm(**args, confirmed=True) == host.api.receipt(**args)
    assert adapter.read_native_copy_completion(
        db, space_id=first.space_id, expected_revision_id=first.revision_id,
    )
    # The completion remains recoverable through its full historical audit
    # after deletion retires rows that the initial copy opened.
    assert adapter.reopen_record_native_world(db, **saved) is None
    whole = host.fence(host.api.preview(request=host.request()))
    assert host.api.confirm(**whole, confirmed=True) == host.api.receipt(**whole)
    assert repo.get_head(first.space_id) is None
    assert repo.get_head(params["source_space_id"]).head_revision_id == pin


@pytest.mark.parametrize("admitted", ["native_only"], indirect=True)
def test_read_copied_directed_link_at_retained_revision(record_admitted, monkeypatch):
    db, receipt, make = record_admitted
    parent = receipt.publication_receipt.published_revision_id

    def create_endpoint(key, revision_id):
        person = make(key, revision_id)
        prepared = person.prepare(db)
        person.dispatch(db, prepared)
        saved = person.read(db, prepared)
        entity_id = next(
            item.durable_id for item in saved.results if item.client_op_id == "entity-op"
        )
        return entity_id, saved.published_revision_id

    source, parent = create_endpoint("copy-person", parent)
    target, parent = create_endpoint("copy-target", parent)
    link = make("copy-link", parent, source)
    edge = link.contribution.items[0].model_copy(update={
        "value": ProspectiveEntityRefValue(entity=DurableEntityRef(entity_id=target)),
    })
    link = replace(link, contribution=link.contribution.model_copy(update={"items": [edge]}))
    prepared_link = link.prepare(db)
    link.dispatch(db, prepared_link)
    copy = adapter.copy_record_native_world(
        db,
        operation_id="guest:scoped-link",
        source_space_id=prepared_link.space_id,
        source_revision_id=prepared_link.expected_published_revision_id,
        created_at=NOW,
        domain_contract=link.domain_contract,
        semantic_profile=link.semantic_profile,
    )
    repo = PostgresNativeSourceEvidenceRepository(db)
    graph = json.loads(repo._read_record_graph(copy.space_id, copy.revision_id)._payload_json)
    names = {
        row["subject_entity_id"]: row["value"]["value"] for row in graph["assertions"]
        if row["predicate"] == "lab:title"
    }
    assert names.keys() == {source, target}
    pin = CopiedRecordLinkSelection(
        "guest:scoped-link", copy.space_id, copy.revision_id, source, target, "lab:title",
    )
    node_pin = CopiedRecordNodeSelection(
        pin.allocation_id, pin.space_id, pin.revision_id, target, pin.name_predicate,
    )
    expected = CopiedRecordLink(True, names[source], names[target], frozenset({"lab:reports_to"}))

    def forbid_export(*_args, **_kwargs):
        pytest.fail("copied link read materialized a full Graph")

    monkeypatch.setattr(record_export, "_full_record_read", forbid_export)
    monkeypatch.setattr(record_import, "_export_import", forbid_export)

    def read(selection):
        return read_copied_record_link(db, selection=selection, authorize=lambda *_: True)

    assert read(pin) == expected
    assert read(replace(pin, source_id=pin.target_id, target_id=pin.source_id)) == CopiedRecordLink(
        True, names[target], names[source], frozenset(),
    )
    assert read(replace(pin, target_id="ent:missing")) == CopiedRecordLink(
        True, names[source], None, frozenset(),
    )
    with pytest.raises(PermissionError, match="access denied"):
        read_copied_record_link(db, selection=pin, authorize=lambda *_: False)
    with pytest.raises(PermissionError, match="allocation differs"):
        read(replace(pin, space_id=prepared_link.space_id))

    def read_node(selection):
        return read_current_copied_record_node(db, selection=selection, authorize=lambda *_: True)

    node = read_node(node_pin)
    assert node is not None and node.names == names
    assert [claim.model_dump(mode="json") for claim in node.claims] == [
        claim for claim in graph["assertions"]
        if claim["subject_entity_id"] == target or claim["value"].get("entity_id") == target
    ]
    assert read_node(replace(node_pin, node_id="ent:missing")) == CopiedRecordNode({}, ())
    with pytest.raises(PermissionError, match="access denied"):
        read_current_copied_record_node(db, selection=node_pin, authorize=lambda *_: False)
    with pytest.raises(PermissionError, match="allocation differs"):
        read_node(replace(node_pin, space_id=prepared_link.space_id))

    request = _request(space_id=copy.space_id, parent_revision_id=copy.revision_id)
    another = RecordSourceCommand(
        request, link.domain_contract, link.semantic_profile, lambda *_: True,
    )
    intent = another.prepare(db)
    another.dispatch(db, intent)
    assert read(pin) == replace(expected, current=False)
    assert read(replace(pin, revision_id=intent.expected_published_revision_id)) == expected
    assert read_node(node_pin) is None
    assert read_node(replace(node_pin, revision_id=intent.expected_published_revision_id)) == node


def test_current_copy_appends_prove_both_intents_without_export(record_seed, monkeypatch):
    db, parent, pins = record_seed
    copy = adapter.copy_record_native_world(
        db, operation_id="guest:scoped-appends", source_space_id=parent.space_id,
        source_revision_id=parent.revision_id, created_at=NOW, **pins,
    )

    def forbid_export(*_args, **_kwargs):
        pytest.fail("copied append read materialized a full Graph")

    monkeypatch.setattr(record_export, "_full_record_read", forbid_export)
    monkeypatch.setattr(record_import, "_export_import", forbid_export)

    def command(key, revision_id):
        return RecordSourceCommand(
            _request(space_id=copy.space_id, admission_id=key, parent_revision_id=revision_id),
            pins["domain_contract"], pins["semantic_profile"], lambda *_: True,
        )

    source = command("guest:edit-source", copy.revision_id)
    source_intent = source.prepare(db)
    source.dispatch(db, source_intent)
    # Another World can legitimately use the next global event ID.
    elsewhere = _operation(parent, pins)
    elsewhere.dispatch(db, elsewhere.prepare(db))
    edit = command("guest:edit-change", source_intent.expected_published_revision_id)
    edit_intent = edit.prepare(db)
    pin = CopiedRecordAppendSelection(
        "guest:scoped-appends", copy.space_id, copy.revision_id, source_intent, edit_intent,
    )

    def read(selection):
        return read_current_copied_record_appends(
            db, selection=selection, authorize=lambda *_: True,
        )

    assert read(pin) is None
    edit.dispatch(db, edit_intent)
    pair = read(pin)
    assert pair is not None
    for step, intent in zip(pair, (source_intent, edit_intent), strict=True):
        assert step.revision.revision_id == intent.expected_published_revision_id
        assert not step.closed
        assert step.current and step.current.keys() == step.opened.keys()
        assert all(kind == "evidence" and row["evidence_ref_id"] == key
                   for (kind, key), row in step.current.items())
    assert read(replace(pin, base_revision_id=source_intent.expected_published_revision_id)) is None
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        read(replace(pin, change=replace(edit_intent, command_sha256="0" * 64)))
    with pytest.raises(PermissionError, match="access denied"):
        read_current_copied_record_appends(db, selection=pin, authorize=lambda *_: False)
    with pytest.raises(PermissionError, match="allocation differs"):
        read(replace(pin, allocation_id="guest:other-copy"))

    another = command("guest:another-edit", edit_intent.expected_published_revision_id)
    another.dispatch(db, another.prepare(db))
    assert read(pin) is None


def test_record_copy_recovers_a_partial_source_and_rejects_another_pin(record_seed, monkeypatch):
    db, parent, pins = record_seed
    source = _operation(parent, pins)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    pin = source.read(db, intent).publication_receipt.published_revision_id
    params = dict(
        operation_id="guest:copy-interrupted",
        source_space_id=parent.space_id,
        source_revision_id=pin,
        created_at=NOW,
        **pins,
    )

    def fail_after_source(*_args):
        raise RuntimeError("lost source reply")

    with monkeypatch.context() as scoped:
        scoped.setattr(adapter.RecordSourceCommand, "read", fail_after_source)
        with pytest.raises(RuntimeError, match="lost source reply"):
            adapter.copy_record_native_world(db, **params)

    repo = PostgresNativeSourceEvidenceRepository(db)
    reserved = repo.get_space_provisioning_receipt("native-world-copy:" + params["operation_id"])
    assert not adapter.read_native_copy_completion(
        db, space_id=reserved.space_id,
        expected_revision_id=reserved.publication_receipt.published_revision_id,
    )
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        adapter.copy_record_native_world(db, **{**params, "source_revision_id": parent.revision_id})

    result = adapter.copy_record_native_world(db, **params)
    assert result.space_id == reserved.space_id
    assert result == adapter.copy_record_native_world(db, **params)


@pytest.mark.parametrize("admitted", ["native_only"], indirect=True)
def test_fresh_copy_reuses_the_verified_append_transition(record_admitted, monkeypatch):
    db, receipt, make = record_admitted
    parent = receipt.publication_receipt.published_revision_id
    command = make("copy-proof-person", parent)
    intent = command.prepare(db)
    command.dispatch(db, intent)
    pin = command.read(db, intent).published_revision_id
    params = dict(
        operation_id="guest:copy-proof-once",
        source_space_id=intent.space_id,
        source_revision_id=pin,
        created_at=NOW,
        domain_contract=command.domain_contract,
        semantic_profile=command.semantic_profile,
    )
    original_endpoints = record_append._endpoints
    graph_reads = []

    def count_graph_reads(conn, space, step, opening, closing, **kwargs):
        opened, closed = original_endpoints(conn, space, step, opening, closing, **kwargs)
        if any(kind == "entities" for kind, _ in opened):
            graph_reads.append((space, bool(conn.read_only)))
        return opened, closed

    monkeypatch.setattr(record_append, "_endpoints", count_graph_reads)
    result = adapter.copy_record_native_world(db, **params)
    assert [read_only for space, read_only in graph_reads if space == result.space_id] == [False]

    graph_reads.clear()
    assert adapter.copy_record_native_world(db, **params) == result
    assert [read_only for space, read_only in graph_reads if space == result.space_id] == [True]


def test_fresh_record_copy_checks_source_before_allocating(record_seed):
    db, parent, pins = record_seed
    repo = PostgresNativeSourceEvidenceRepository(db)
    source = _operation(parent, pins)
    intent = source.prepare(db)
    source.dispatch(db, intent)
    pin = source.read(db, intent).publication_receipt.published_revision_id
    params = dict(
        operation_id="guest:copy-source-check",
        source_space_id=parent.space_id,
        source_revision_id=pin,
        created_at=NOW,
        **pins,
    )
    source_graph = repo._read_record_graph(parent.space_id, pin)
    source_bytes = source_graph._payload_json.encode("utf-8")

    def reject_source(source, payload_size):
        assert source.revision_id == pin
        assert payload_size == len(source_bytes)
        raise ValueError("source exceeds capacity")

    with pytest.raises(ValueError, match="source exceeds capacity"):
        adapter.copy_record_native_world(db, check_source=reject_source, **params)
    allocation_id = "native-world-copy:" + params["operation_id"]
    assert repo.get_space_provisioning_receipt(allocation_id) is None

    result = adapter.copy_record_native_world(db, **params)
    assert adapter.copy_record_native_world(db, check_source=reject_source, **params) == result


def test_record_copy_reads_each_source_body_once_for_all_spans(record_seed, monkeypatch):
    db, parent, pins = record_seed
    previous = parent.revision_id
    receipts = []
    for key, body in [("source:coast", "Map — coast"), ("source:woods", "Map — woods")]:
        source = _operation(parent, pins, key=key, body=body)
        if key == "source:woods":
            source.request.origin = None
        source.request.expected_parent_revision_id = previous
        intent = source.prepare(db)
        source.dispatch(db, intent)
        receipt = source.read(db, intent)
        receipts.append(receipt)
        previous = receipt.publication_receipt.published_revision_id

    repo = PostgresNativeSourceEvidenceRepository(db)
    params = dict(
        source_space_id=parent.space_id, source_revision_id=previous, created_at=NOW, **pins,
    )
    source_reads = []
    metadata_reads = []
    source_decodes = 0
    source_payload = repo._read_record_graph(parent.space_id, previous)._payload_json
    verify = vnext_sources._verify_native_record
    read_metadata = vnext_sources._PostgresNativeTextSourceView.get_native_metadata_snapshot
    load_json = json.loads

    def count_source_body(row, span_rows, space_id, admission_id, *, include_body):
        if include_body and space_id == parent.space_id:
            source_reads.append(row["source_revision_id"])
        return verify(row, span_rows, space_id, admission_id, include_body=include_body)

    def count_metadata(self, **kwargs):
        if self._space_id == parent.space_id:
            metadata_reads.append(kwargs)
        return read_metadata(self, **kwargs)

    def count_source_decode(payload, *args, **kwargs):
        nonlocal source_decodes
        if isinstance(payload, str) and payload == source_payload:
            source_decodes += 1
        return load_json(payload, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(vnext_sources, "_verify_native_record", count_source_body)
        scoped.setattr(
            vnext_sources._PostgresNativeTextSourceView,
            "get_native_metadata_snapshot",
            count_metadata,
        )
        scoped.setattr(json, "loads", count_source_decode)
        copied = adapter.copy_record_native_world(db, operation_id="guest:source-groups", **params)
    assert sorted(source_reads) == sorted(receipt.source_revision_id for receipt in receipts)
    assert not metadata_reads
    assert source_decodes == 1

    copy_context = open_native_text_source_access_context(
        repository=repo, space_id=copied.space_id, revision_id=copied.revision_id,
        domain_contract=pins["domain_contract"],
    )
    copied_catalog = list_admitted_native_text_sources(copy_context)
    copied_origins = [source.origin for source in copied_catalog.sources]
    assert len(copied_origins) == 2
    assert receipts[0].origin in copied_origins
    assert NativeTextSourceOriginV1(
        namespace="dungeonmind.native-copy", object_id=receipts[1].source_artifact_id,
        revision_id=receipts[1].source_revision_id,
    ) in copied_origins

    def opened_spans(space_id, revision_id):
        context = open_native_text_source_access_context(
            repository=repo, space_id=space_id, revision_id=revision_id,
            domain_contract=pins["domain_contract"],
        )
        spans = []
        for ref in context.parsed.evidence_by_id:
            opened = open_admitted_native_text(context, ref)
            assert opened.status == "available"
            spans.append((opened.body_text, opened.span_start_byte, opened.span_end_byte))
        return sorted(spans)

    expected_spans = opened_spans(parent.space_id, previous)
    assert opened_spans(copied.space_id, copied.revision_id) == expected_spans
    repo.withdraw_native_source(
        space_id=parent.space_id, source_artifact_id=receipts[0].source_artifact_id,
        source_revision_id=receipts[0].source_revision_id,
    )
    with pytest.raises(NativeWorldCopyError, match="source evidence is unavailable"):
        adapter.copy_record_native_world(db, operation_id="guest:withdrawn-source-group", **params)
    replay = adapter.copy_record_native_world(db, operation_id="guest:source-groups", **params)
    assert replay == copied


def test_empty_copy_has_a_completion_and_can_recover_after_lost_reply(record_seed, monkeypatch):
    db, parent, pins = record_seed
    params = dict(
        operation_id="guest:copy-empty",
        source_space_id=parent.space_id,
        source_revision_id=parent.revision_id,
        created_at=NOW,
        **pins,
    )
    repo = PostgresNativeSourceEvidenceRepository(db)

    original_read = adapter._read_copy_completion

    def lose_response(conn, space_id, **kwargs):
        result = original_read(conn, space_id, **kwargs)
        if kwargs.get("expected_revision_id") is not None:
            assert result == kwargs["expected_revision_id"]
            raise RuntimeError("lost final reply")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(adapter, "_read_copy_completion", lose_response)
        with pytest.raises(RuntimeError, match="lost final reply"):
            adapter.copy_record_native_world(db, **params)
    result = adapter.copy_record_native_world(db, **params)
    assert repo.get_head(result.space_id).head_revision_id == result.revision_id
    assert adapter.read_native_copy_completion(
        db, space_id=result.space_id, expected_revision_id=result.revision_id,
    )
    with pytest.raises(PersistenceIntegrityError, match="binding"):
        adapter.copy_record_native_world(
            db, **{**params, "created_at": NOW + timedelta(seconds=1)}
        )


def test_reopening_legacy_copy_uses_its_saved_receipt_without_publishing(seed, monkeypatch):
    db, parent, pins = seed
    repo = PostgresNativeSourceEvidenceRepository(db)
    params = dict(
        operation_id="guest:legacy-destination",
        source_space_id=parent.space_id,
        source_revision_id=parent.revision_id,
        created_at=NOW,
        **pins,
    )
    result = copy_native_world(repository=repo, **params)
    events = repo.head_events(result.space_id)
    selection = CopiedRecordLinkSelection(
        params["operation_id"], result.space_id, result.revision_id,
        "ent:alice", "ent:other", "lab:title",
    )
    assert read_copied_record_link(db, selection=selection, authorize=lambda *_: True) is None
    node_selection = CopiedRecordNodeSelection(
        selection.allocation_id, selection.space_id, selection.revision_id,
        selection.source_id, selection.name_predicate,
    )
    assert read_current_copied_record_node(
        db, selection=node_selection, authorize=lambda *_: True,
    ) is None
    assert adapter.read_native_copy_completion(
        db, space_id=result.space_id, expected_revision_id=result.revision_id,
    )
    assert adapter.reopen_record_native_world(
        db, copy_space_id=result.space_id, copy_revision_id=result.revision_id, **params,
    ) is None

    def unexpected_write(*_args, **_kwargs):
        pytest.fail("reopening a saved guest must not publish")

    monkeypatch.setattr(adapter, "_publish_copy_stage", unexpected_write)
    assert adapter.copy_record_native_world(db, **params) == result
    assert repo.head_events(result.space_id) == events
