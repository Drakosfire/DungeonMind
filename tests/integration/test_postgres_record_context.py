"""Explicit full reads of record children through existing native application calls."""

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from dungeonmind.application.vnext import builder, native_source_access
from dungeonmind.application.vnext.authority import revision_from_command
from dungeonmind.application.vnext.errors import KnowledgeReadContextIntegrityError
from dungeonmind.application.vnext.materialization import decode_native_graph_payload
from dungeonmind.application.vnext.native_source_access import (
    NativeGraphOverviewCache,
    NativeParsedRevisionCache,
    open_admitted_native_text,
    open_native_graph_overview_context,
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.vnext_knowledge import VerifiedKnowledgeRevisionCache
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import _snapshot_seed, isolated
from tests.integration.test_postgres_record_export import _export, _publish
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("cache_enabled", [False, True])
def test_converted_read_uses_verified_rows_and_reopens_source_authority(
    isolated, monkeypatch, cache_enabled,
):
    db, parent, pins = _snapshot_seed(isolated)
    repo = PostgresNativeSourceEvidenceRepository(
        db, verification_cache=(
            VerifiedKnowledgeRevisionCache(max_bytes=1_000_000) if cache_enabled else None
        ),
    )
    receipt = publish_native_text_source_evidence(
        repository=repo,
        request=_request(space_id=parent.space_id, parent_revision_id=parent.revision_id),
        **pins,
    )
    rid = receipt.published_revision_id
    evidence = receipt.bindings[0].evidence_ref_id
    args = dict(repository=repo, space_id=parent.space_id, domain_contract=pins["domain_contract"])
    original = open_native_text_source_access_context(**args, revision_id=rid)
    saved = repo.get_revision(parent.space_id, rid)
    assert saved is not None
    assert open_admitted_native_text(original, evidence).status == "available"
    convert_fixture(db, saved.revision)

    def no_artifact(*args, **kwargs):
        pytest.fail("converted revision read a snapshot artifact")

    monkeypatch.setattr(repo, "get_native_read_artifact", no_artifact)
    parsed_cache = NativeParsedRevisionCache()

    def full():
        return open_native_text_source_access_context(
            **args, revision_id=rid, prefer_verified_source_rows=True, parsed_cache=parsed_cache,
        )

    converted = full()
    head = open_native_graph_overview_context(**args, revision_id=None)
    assert converted.parsed == original.parsed
    assert head.parsed.identity == original.parsed.identity
    assert head.parsed.evidence_by_id == original.parsed.evidence_by_id
    assert open_admitted_native_text(converted, evidence).status == "available"
    repo.withdraw_native_source(
        space_id=parent.space_id,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    withdrawn = full()
    assert withdrawn.parsed is converted.parsed
    assert withdrawn.source_view.epoch > converted.source_view.epoch
    assert open_admitted_native_text(withdrawn, evidence).status == "unavailable"


@pytest.mark.parametrize("prefer_rows", [True, False])
def test_full_and_overview_keep_record_pin_and_export_hash(admitted, prefer_rows, monkeypatch):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    saved = _publish(db, make("person", source))
    rid = saved.published_revision_id
    cache = VerifiedKnowledgeRevisionCache(max_bytes=1_000_000)
    repo = PostgresNativeSourceEvidenceRepository(db, verification_cache=cache)
    domain, _ = _lab_descriptors()
    args = dict(repository=repo, space_id=SPACE, domain_contract=domain)
    payload = _export(db, rid)
    graph = json.loads(payload)
    oracle = builder.build_parsed_knowledge_revision(
        revision_from_command(genesis_command(payload=graph)),
        decoded_content=decode_native_graph_payload(graph),
    )
    full_cache = NativeParsedRevisionCache()
    overview_cache = NativeGraphOverviewCache()

    def full(pin=rid):
        return open_native_text_source_access_context(
            **args,
            revision_id=pin,
            parsed_cache=full_cache,
            prefer_verified_source_rows=prefer_rows,
        )

    def overview(pin=None):
        return open_native_graph_overview_context(
            **args, revision_id=pin, parsed_cache=overview_cache
        )

    def no_snapshot(*args, **kwargs):
        pytest.fail("read a snapshot artifact for a record child")

    def no_second_decode(*args, **kwargs):
        pytest.fail("decoded a record-backed graph after PostgreSQL already validated its models")

    def no_second_validation(*args, **kwargs):
        pytest.fail("overview revalidated records after Graph decoding checked their references")

    monkeypatch.setattr(repo, "get_native_read_artifact", no_snapshot)
    monkeypatch.setattr(native_source_access, "decode_native_graph_payload", no_second_decode)
    child = full()
    assert child.parsed.aliases_by_id == oracle.aliases_by_id
    with monkeypatch.context() as guard:
        guard.setattr(builder, "_frozen_dense_index", no_snapshot)
        guard.setattr(builder, "_validated_records", no_second_validation)
        current = overview()
    assert current.parsed.identity == child.parsed.identity
    for view in (child, current):
        assert view.revision_id == view.parsed.revision_id == rid
        assert view.parsed.identity.parent_revision_id == source
        assert view.parsed.identity.graph_payload_sha256 == sha256(payload).hexdigest()
        assert view.parsed.entities_by_id == oracle.entities_by_id
        assert view.parsed.assertions_by_id == oracle.assertions_by_id
        assert view.parsed.evidence_by_id == oracle.evidence_by_id
    evidence = receipt.bindings[0].evidence_ref_id
    assert open_admitted_native_text(current, evidence).status == "available"
    repo.withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    for view, old in ((overview(rid), current), (full(), child)):
        assert view.parsed is old.parsed
        assert view.source_view.epoch > old.source_view.epoch
        assert open_admitted_native_text(view, evidence).status == "unavailable"
    assert full(source).revision_id == source
    assert overview(source).revision_id == source
    assert overview().revision_id == rid
    for pin in ("missing", " "):
        with pytest.raises(KnowledgeReadContextIntegrityError):
            full(pin)


@pytest.mark.parametrize("keep_models", [False, True])
def test_record_context_rejects_payload_mismatch(admitted, monkeypatch, keep_models):
    db, receipt, _ = admitted
    rid = receipt.publication_receipt.published_revision_id
    repo = PostgresNativeSourceEvidenceRepository(db)
    domain, _ = _lab_descriptors()
    args = dict(repository=repo, space_id=SPACE, revision_id=rid, domain_contract=domain)
    expected = open_native_graph_overview_context(**args).parsed
    selected = repo._read_record_graph(SPACE, rid)
    if not keep_models:
        selected = replace(selected, _load_parsed_rows=None)
    monkeypatch.setattr(repo, "_read_record_graph", lambda *_: selected)
    assert open_native_graph_overview_context(**args).parsed == expected

    selected = replace(selected, _payload_json=json.dumps({
        "entities": [], "assertions": [], "aliases": [], "evidence": [],
    }))
    with pytest.raises(PersistenceIntegrityError, match="record graph export"):
        open_native_graph_overview_context(**args)


def test_context_rechecks_transitions_before_reusing_either_cache(admitted):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    saved = _publish(db, make("person", source))
    ids = {item.client_op_id: item.durable_id for item in saved.results}
    rid = saved.published_revision_id
    repo = PostgresNativeSourceEvidenceRepository(db)
    domain, _ = _lab_descriptors()
    args = dict(repository=repo, space_id=SPACE, revision_id=rid, domain_contract=domain)
    cache = NativeParsedRevisionCache()
    summary = NativeGraphOverviewCache()
    assert open_native_text_source_access_context(**args, parsed_cache=cache).revision_id == rid
    assert open_native_graph_overview_context(**args, parsed_cache=summary).revision_id == rid
    with db.transaction() as conn:
        assert conn.info.dbname.startswith("append_")
        assert (
            conn.execute(
                "DELETE FROM dungeonmind.knowledge_record_versions "
                "WHERE space_id=%s AND kind='assertions' AND record_id=%s",
                (SPACE, ids["Guide"]),
            ).rowcount
            == 1
        )
    with pytest.raises(PersistenceIntegrityError):
        open_native_text_source_access_context(**args, parsed_cache=cache)
    with pytest.raises(PersistenceIntegrityError):
        open_native_graph_overview_context(**args, parsed_cache=summary)


def test_wrapped_reader_controls_pin_and_reopen_cannot_substitute_a_newer_head(admitted):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    repo = PostgresNativeSourceEvidenceRepository(db)
    domain, _ = _lab_descriptors()

    class Reader:
        allow = False
        substitute = False

        def __getattr__(self, name):
            return getattr(repo, name)

        def get_revision(self, space, rid):
            if not self.allow:
                raise PermissionError("pin denied")
            return repo.get_revision(space, rid)

        def _read_record_graph(self, space, rid):
            assert self.allow and rid == source
            if not self.substitute:
                self.new_head = _publish(db, make("person", rid)).published_revision_id
            return repo._read_record_graph(space, self.new_head if self.substitute else rid)

    reader = Reader()
    args = dict(repository=reader, space_id=SPACE, domain_contract=domain)
    with pytest.raises(PermissionError, match="pin denied"):
        open_native_text_source_access_context(**args, revision_id=source)
    reader.allow = True
    view = open_native_graph_overview_context(**args, revision_id=None)
    assert view.revision_id == source and reader.new_head != source
    reader.substitute = True
    with pytest.raises(KnowledgeReadContextIntegrityError, match="identity mismatch"):
        open_native_text_source_access_context(**args, revision_id=source)
