"""Context support grants share source bytes, never evidence authority."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest
from pydantic import ValidationError

from dungeonmind.application.vnext import get_native_source_publication_support
from dungeonmind.application.vnext.errors import (
    KnowledgePublicationIdempotencyConflictError,
    KnowledgeStaleParentRevisionError,
    NativeTextSourceAdmissionIntegrityError,
)
from dungeonmind.application.vnext.native_source_access import (
    NativeParsedRevisionCache,
    open_admitted_native_evidence_spans,
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.native_source_extension import (
    recover_native_source_evidence_extension,
)
from dungeonmind.contracts.vnext.native_source import NativeContextSupportGrantV1
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.integration.test_postgres_vnext_native_source_evidence_extension import (
    repository,
    snapshot,
)
from tests.unit.test_vnext_native_source_evidence_extension import (
    LabelsAnyVisibility,
    _request,
    access,
    extension,
    publish,
    publish_native_text_source_evidence,
    setup_source,
)

pytestmark = pytest.mark.integration
GM = ("role:gm",)
TEXT = "A" * 66
Error = NativeTextSourceAdmissionIntegrityError


def prepare(repo, text=TEXT, start=0, end=66, *, duplicate=False, public=False):
    domain, profile, _, first = setup_source(repo, private=True)
    source = _request(
        space_id=first.space_id,
        admission_id="admit:context",
        parent_revision_id=first.published_revision_id,
        visibility=None if public else LabelsAnyVisibility(labels=list(GM)),
        body=text,
    )
    span = source.spans[0]
    span.evidence_role = "context"
    span.start_byte, span.end_byte = start, end
    span.expected_slice_sha256 = sha256(text.encode()[start:end]).hexdigest()
    if duplicate:
        source.spans.append(span.model_copy(update={"client_ref": "another"}))
    root = publish_native_text_source_evidence(
        repository=repo, request=source, domain_contract=domain, semantic_profile=profile
    )
    base = extension(repo, root, start=start, end=end)
    base.expected_body_sha256 = source.expected_body_sha256
    base.spans[0].expected_slice_sha256 = span.expected_slice_sha256
    grant = NativeContextSupportGrantV1(
        **base.model_dump(),
        grant_version="dm_native_context_support_grant_v1",
        context_evidence_ref_id=root.bindings[0].evidence_ref_id,
    )
    return domain, profile, first, root, base, grant


def exercise(repo, text=TEXT, start=0, end=66):
    domain, profile, first, root, base, grant = prepare(repo, text, start, end)
    with pytest.raises(Error) as refused:
        publish(repo, domain, profile, base, audience=GM)
    assert refused.value.reason == "extension_interval_already_registered"
    with pytest.raises(Error):
        publish(repo, domain, profile, grant)
    receipt = publish(repo, domain, profile, grant, audience=GM)
    assert receipt == publish(repo, domain, profile, grant, audience=GM)
    with pytest.raises(Error):
        publish(repo, domain, profile, grant)
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        publish(
            repo,
            domain,
            profile,
            grant.model_copy(
                update={"spans": [grant.spans[0].model_copy(update={"client_ref": "changed"})]}
            ),
            audience=GM,
        )
    original, added = root.bindings[0], receipt.bindings[0]
    assert original.span_id != added.span_id
    assert original.evidence_ref_id != added.evidence_ref_id
    assert repo.get_native_source_admission_receipt(root.space_id, root.admission_id) == root
    lookup = dict(
        repository=repo, space_id=root.space_id, source_revision_id=root.source_revision_id
    )
    assert get_native_source_publication_support(**lookup, span_id=original.span_id) is None
    assert get_native_source_publication_support(**lookup, span_id=added.span_id) is not None
    ctx = dict(
        repository=repo,
        space_id=root.space_id,
        domain_contract=domain,
        revision_id=receipt.publication_receipt.published_revision_id,
    )
    refs = (first.bindings[0].evidence_ref_id, added.evidence_ref_id)
    reader = open_native_text_source_access_context(**ctx, audience_labels=GM)
    hidden = open_native_text_source_access_context(**ctx)
    assert open_admitted_native_evidence_spans(hidden, refs).passages == (None, None)
    result = open_admitted_native_evidence_spans(reader, refs)
    whole = end - start == len(text.encode())
    if whole:
        assert not result.complete and result.passages[1] is None
        # Separate, explicitly authorized whole-source read. Never a fallback
        # from a bounded reservation or a grant to exceed a passage budget.
        exact = access(repo, domain, root, added.evidence_ref_id, audience=GM)
        assert exact.body_text == text and exact.span_sha256 == grant.expected_body_sha256
        assert access(repo, domain, root, added.evidence_ref_id).status == "unavailable"
    else:
        assert result.complete and result.passages[1].text == text.encode()[start:end].decode()
    reserved = []

    def reserve(artifact, revision, proof, size):
        reserved.append(proof.evidence_ref_id)
        return len(reserved) == 1

    partial = open_admitted_native_evidence_spans(reader, refs, reserve_transfer=reserve)
    assert not partial.complete and partial.passages == (result.passages[0], None)
    assert reserved == list(refs[:1] if whole else refs)
    repeat = grant.model_copy(
        update={
            "extension_id": "extension:repeat",
            "expected_parent_revision_id": ctx["revision_id"],
            "expected_source_authority_epoch": receipt.source_authority_epoch,
        }
    )
    with pytest.raises(Error) as duplicate:
        publish(repo, domain, profile, repeat, audience=GM)
    assert duplicate.value.reason == "extension_interval_already_registered"
    return domain, profile, root, grant, receipt


@pytest.mark.parametrize("start,end", [(0, 66), (2, 12)])
def test_exact_grant(pg, start, end):
    domain, profile, root, grant, receipt = exercise(repository(pg), TEXT, start, end)
    repo = repository(pg)
    assert publish(repo, domain, profile, grant, audience=GM) == receipt
    with pg.database.transaction() as conn:
        row = conn.execute(
            "SELECT count(*) AS n FROM dungeonmind.knowledge_native_source_admissions "
            "WHERE space_id=%s AND admission_id=%s",
            (root.space_id, root.admission_id),
        ).fetchone()
        assert row["n"] == 1
    head = repo.get_head(root.space_id)
    args = dict(
        repository=repo,
        space_id=root.space_id,
        domain_contract=domain,
        revision_id=head.head_revision_id,
        audience_labels=GM,
        parsed_cache=NativeParsedRevisionCache(),
    )
    cached = open_native_text_source_access_context(**args)
    repo.withdraw_native_source(
        space_id=root.space_id,
        source_artifact_id=root.source_artifact_id,
        source_revision_id=root.source_revision_id,
    )
    assert repo.get_head(root.space_id) == head
    reopened = open_native_text_source_access_context(**args)
    assert reopened.parsed is cached.parsed
    assert open_admitted_native_evidence_spans(
        reopened, (receipt.bindings[0].evidence_ref_id,)
    ).passages == (None,)
    with pytest.raises(Error):
        publish(repo, domain, profile, grant, audience=GM)
    assert (
        access(repo, domain, root, receipt.bindings[0].evidence_ref_id, audience=GM).status
        == "unavailable"
    )
    assert (
        recover_native_source_evidence_extension(
            repository=repo, request=grant, domain_contract=domain, semantic_profile=profile
        )
        == receipt
    )


def test_invalid_grants(pg):
    repo = repository(pg)
    domain, profile, first, root, _, grant = prepare(repo, start=2, end=12)
    before = snapshot(pg)
    for changes in [
        {"context_evidence_ref_id": first.bindings[0].evidence_ref_id},
        {"source_revision_id": first.source_revision_id},
        {"space_id": "another"},
        {"expected_source_authority_epoch": 999},
        {"expected_body_sha256": "0" * 64},
        {"spans": [grant.spans[0].model_copy(update={"expected_slice_sha256": "0" * 64})]},
        {"spans": [grant.spans[0].model_copy(update={"start_byte": 3})]},
    ]:
        with pytest.raises(Error):
            publish(repo, domain, profile, grant.model_copy(update=changes), audience=GM)
    for changes in [
        {"grant_version": "future"},
        {"spans": []},
        {"spans": [grant.spans[0].model_copy(update={"evidence_role": "context"})]},
    ]:
        with pytest.raises(ValidationError):
            publish(repo, domain, profile, grant.model_copy(update=changes), audience=GM)
    assert snapshot(pg) == before
    for i, (a, b) in enumerate([(0, 1), (3, 14)]):
        other = extension(repo, root, operation=f"other:{i}", start=a, end=b)
        other.expected_body_sha256 = grant.expected_body_sha256
        other.spans[0].expected_slice_sha256 = sha256(TEXT.encode()[a:b]).hexdigest()
        publish(repo, domain, profile, other, audience=GM)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        publish(repo, domain, profile, grant, audience=GM)


def test_ambiguous_origin(pg):
    repo = repository(pg)
    domain, profile, _, _, _, grant = prepare(repo, duplicate=True)
    with pytest.raises(Error):
        publish(repo, domain, profile, grant, audience=GM)


def test_grant_race_and_damage(pg):
    domain, profile, _, root, _, grant = prepare(repository(pg))

    def submit(_):
        return publish(repository(pg), domain, profile, grant, audience=GM)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(submit, range(2))
    assert first == second
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions "
            "SET body_bytes=set_byte(body_bytes,0,66) WHERE space_id=%s AND admission_id=%s",
            (root.space_id, root.admission_id),
        )
    with pytest.raises(PersistenceIntegrityError, match="fingerprint drift"):
        submit(None)


def test_memory_grant():
    from dungeonmind.infrastructure.memory.vnext_sources import (
        InMemoryNativeSourceEvidenceRepository,
    )

    repo = InMemoryNativeSourceEvidenceRepository()
    domain, profile, _, root, base, grant = prepare(repo, start=1, end=10)
    with pytest.raises(Error):
        publish(repo, domain, profile, base, audience=GM)
    receipt = publish(repo, domain, profile, grant, audience=GM)
    assert publish(repo, domain, profile, grant, audience=GM) == receipt
    ref = receipt.bindings[0].evidence_ref_id
    assert access(repo, domain, root, ref, audience=GM).status == "available"
    assert access(repo, domain, root, ref).status == "unavailable"


def test_policy_retraction_fences_grant_and_replay(pg):
    from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository

    repo = repository(pg)
    domain, profile, _, _, _, grant = prepare(repo, start=1, end=10)

    def retract(space, entries):
        return [a.model_copy(update={"status": "retracted"}) for a, _, _ in entries]

    denied = PostgresNativeSourceEvidenceRepository(pg.database, source_read_projection=retract)
    for replay in (False, True):
        if replay:
            publish(repo, domain, profile, grant, audience=GM)
        before = snapshot(pg)
        with pytest.raises(Error):
            publish(denied, domain, profile, grant, audience=GM)
        assert snapshot(pg) == before


def test_granted_support_consumer_policy_and_replay(pg):
    from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
    from tests.unit.test_vnext_native_source_publication import publish as consume
    from tests.unit.test_vnext_native_source_publication import request_for

    repo = repository(pg)
    domain, profile, _, root, _, grant = prepare(repo, start=1, end=10, public=True)
    receipt = publish(repo, domain, profile, grant)
    ref = get_native_source_publication_support(
        repository=repo,
        space_id=root.space_id,
        source_revision_id=root.source_revision_id,
        span_id=receipt.bindings[0].span_id,
    )
    request = request_for(
        repo, domain, profile, root, mode="existing_support", support=[ref.model_dump(mode="json")]
    )

    def retract(space, entries):
        return [a.model_copy(update={"status": "retracted"}) for a, _, _ in entries]

    denied = PostgresNativeSourceEvidenceRepository(pg.database, source_read_projection=retract)
    for replay in (False, True):
        if replay:
            result = consume(repo, domain, profile, request)
            assert result == consume(repo, domain, profile, request)
            assert not result.proofs
        before = snapshot(pg)
        with pytest.raises(Error):
            consume(denied, domain, profile, request)
        assert snapshot(pg) == before


def test_mixed_claim_with_one_hidden_source(pg):
    from dungeonmind.application.vnext.admission import assess_assertion_evidence
    from dungeonmind.contracts.vnext.domain import INDEPENDENT_EVIDENCE_GROUPS
    from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
    from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository

    repo = repository(pg)
    domain, profile, first, root, _, grant = prepare(repo, start=1, end=10)
    receipt = publish(repo, domain, profile, grant, audience=GM)
    refs = [first.bindings[0].evidence_ref_id, receipt.bindings[0].evidence_ref_id]
    parent = repo.get_revision(root.space_id, receipt.publication_receipt.published_revision_id)
    payload = parent.graph_payload
    payload["entities"] = [{"schema_version": "dm_entity_v1", "entity_id": "entity:test"}]
    payload["assertions"] = [
        dict(
            schema_version="dm_assertion_v1",
            assertion_id=key,
            subject_entity_id="entity:test",
            predicate="test:name",
            value=dict(kind="literal", value="Synthetic"),
            metadata=dict(
                scope=[],
                visibility=dict(kind="public"),
                epistemic_basis="asserted",
                claim_mode="test:source",
                standing="established",
                evidence_ref_ids=refs,
                temporal_scope=dict(kind="unknown"),
                domain_metadata=extra,
            ),
        )
        for key, extra in [
            ("joint", []),
            (
                "either",
                [{"schema": INDEPENDENT_EVIDENCE_GROUPS, "payload": [[ref] for ref in refs]}],
            ),
        ]
    ]
    rev = parent.revision
    child = repo.publish_revision(
        PublishKnowledgeRevisionCommand(
            space_id=root.space_id,
            parent_revision_id=rev.revision_id,
            expected_parent_revision_id=rev.revision_id,
            operation_ids=["op:mixed"],
            graph_schema=rev.graph_schema,
            graph_payload=payload,
            domain_contract_ref=rev.domain_contract_ref,
            semantic_profile_ref=rev.semantic_profile_ref,
            migration_origin_ref=rev.migration_origin_ref,
            created_at=grant.created_at,
        )
    )

    def hide_one(space, entries):
        return [
            a.model_copy(update={"status": "retracted"})
            if a.source_artifact_id == root.source_artifact_id
            else a
            for a, _, _ in entries
        ]

    for hidden in (False, True):
        reader = PostgresNativeSourceEvidenceRepository(
            pg.database, source_read_projection=hide_one if hidden else None
        )
        ctx = open_native_text_source_access_context(
            repository=reader,
            space_id=root.space_id,
            revision_id=child.revision.revision_id,
            domain_contract=domain,
            audience_labels=GM,
        )
        provenance = ctx.source_view.get_provenance_snapshot(
            artifact_ids=[first.source_artifact_id, root.source_artifact_id],
            revision_ids=[first.source_revision_id, root.source_revision_id],
        )

        def assess(key, ctx=ctx, provenance=provenance):
            return assess_assertion_evidence(
                ctx.parsed.get_assertion(key),
                parsed=ctx.parsed,
                provenance=provenance,
                audience=frozenset(GM),
                declared_labels=frozenset(GM),
                domain_contract=domain,
                memo={},
            )

        assert (assess("joint")[0] is not None) == hidden
        assert assess("either") == (None, tuple(sorted(refs[:1] if hidden else refs)))


def test_retired_intermediate_and_purged_origin(pg):
    from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
    from tests.integration.test_postgres_vnext_deletion import Host

    repo = repository(pg)
    domain, profile, _, root, _, grant = prepare(repo, start=1, end=10)
    parent = repo.get_revision(root.space_id, root.published_revision_id)
    rev = parent.revision
    payload = parent.graph_payload
    payload["entities"] = [{"schema_version": "dm_entity_v1", "entity_id": "ent:remove"}]
    mid = repo.publish_revision(
        PublishKnowledgeRevisionCommand(
            space_id=root.space_id,
            parent_revision_id=rev.revision_id,
            expected_parent_revision_id=rev.revision_id,
            operation_ids=["op:intermediate"],
            graph_schema=rev.graph_schema,
            graph_payload=payload,
            domain_contract_ref=rev.domain_contract_ref,
            semantic_profile_ref=rev.semantic_profile_ref,
            migration_origin_ref=rev.migration_origin_ref,
            created_at=grant.created_at,
        )
    )
    host = Host(pg, root.space_id)
    preview = host.api.preview(request=host.request("entity", "ent:remove"))
    host.api.confirm(**host.fence(preview), confirmed=True)
    assert repo.get_revision(root.space_id, mid.revision.revision_id) is None
    grant.expected_parent_revision_id = repo.get_head(root.space_id).head_revision_id
    grant.expected_source_authority_epoch = repo.open_native_source_view(root.space_id).epoch
    receipt = publish(repo, domain, profile, grant, audience=GM)
    assert publish(repo, domain, profile, grant, audience=GM) == receipt
    preview = host.api.preview(request=host.request())
    host.api.confirm(**host.fence(preview), confirmed=True)
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="deleted space identity"):
        publish(repo, domain, profile, grant, audience=GM)
    assert snapshot(pg) == before


@pytest.mark.parametrize("changed", ["context", "support"])
def test_replay_requires_current_roles(pg, changed):
    from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand

    repo = repository(pg)
    domain, profile, _, _, _, grant = prepare(repo, start=1, end=10)
    receipt = publish(repo, domain, profile, grant, audience=GM)
    parent = repo.get_revision(grant.space_id, receipt.publication_receipt.published_revision_id)
    ref = (
        grant.context_evidence_ref_id
        if changed == "context"
        else receipt.bindings[0].evidence_ref_id
    )
    payload = parent.graph_payload
    (record,) = [e for e in payload["evidence"] if e["evidence_ref_id"] == ref]
    record["evidence_role"] = "contradiction"
    rev = parent.revision
    repo.publish_revision(
        PublishKnowledgeRevisionCommand(
            space_id=grant.space_id,
            parent_revision_id=rev.revision_id,
            expected_parent_revision_id=rev.revision_id,
            operation_ids=["op:changed-role"],
            graph_schema=rev.graph_schema,
            graph_payload=payload,
            domain_contract_ref=rev.domain_contract_ref,
            semantic_profile_ref=rev.semantic_profile_ref,
            migration_origin_ref=rev.migration_origin_ref,
            created_at=grant.created_at,
        )
    )
    before = snapshot(pg)
    with pytest.raises(Error) as refused:
        publish(repo, domain, profile, grant, audience=GM)
    assert refused.value.reason == (
        "context_grant_role_mismatch"
        if changed == "context"
        else "context_grant_support_unavailable"
    )
    assert snapshot(pg) == before
