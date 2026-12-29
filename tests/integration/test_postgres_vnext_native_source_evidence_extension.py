from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg import Connection, sql

from dungeonmind.application.vnext.errors import (
    KnowledgePublicationOutcomeUnknownError,
    KnowledgeStaleParentRevisionError,
    NativeTextSourceAccessIntegrityError,
    NativeTextSourceAdmissionIntegrityError,
)
from dungeonmind.application.vnext.native_source_access import (
    open_admitted_native_evidence_spans,
    open_admitted_native_span,
    open_native_text_source_access_context,
    search_admitted_native_spans,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from tests.unit.test_vnext_native_source_evidence_extension import (
    access,
    exercise_access_and_conflict,
    exercise_duplicates,
    exercise_governed_extension,
    exercise_refusal,
    exercise_success,
    extension,
    governed_extension,
    publish,
    setup_source,
)

pytestmark = pytest.mark.integration


def repository(pg):
    return PostgresNativeSourceEvidenceRepository(pg.database)


def snapshot(pg):
    with pg.database.transaction() as conn:
        names = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='dungeonmind' ORDER BY tablename"
        ).fetchall()
        return {
            n["tablename"]: sorted(
                str(r["payload"])
                for r in conn.execute(
                    sql.SQL("SELECT to_jsonb(t)::text AS payload FROM dungeonmind.{} t").format(
                        sql.Identifier(n["tablename"])
                    )
                )
            )
            for n in names
        }


def test_postgres_extension_readers_replay_and_repository_reopen(pg):
    repo = repository(pg)
    domain, profile, root, req, receipt = exercise_success(repo)
    reopened = repository(pg)
    assert publish(reopened, domain, profile, req) == receipt
    assert access(reopened, domain, root, receipt.bindings[0].evidence_ref_id).status == "available"
    context = open_native_text_source_access_context(
        repository=reopened, space_id=root.space_id,
        revision_id=receipt.publication_receipt.published_revision_id, domain_contract=domain,
    )
    result = search_admitted_native_spans(
        context, (receipt.bindings[0].evidence_ref_id,), ("quiet",),
    )
    assert result.complete and len(result.matches) == 1
    passage = open_admitted_native_span(context, result.matches[0].pin)
    assert passage is not None and passage.text == "quiet "


def test_postgres_passage_reservation_refuses_before_byte_transfer(pg, monkeypatch):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    first = publish(repo, domain, profile, extension(repo, root))
    second = publish(
        repo, domain, profile, extension(repo, root, operation="extension:second", start=9, end=12),
    )
    refs = (first.bindings[0].evidence_ref_id, second.bindings[0].evidence_ref_id)
    context = open_native_text_source_access_context(
        repository=repo, space_id=root.space_id,
        revision_id=second.publication_receipt.published_revision_id, domain_contract=domain,
    )
    view_type = type(context.source_view)
    read_bytes = view_type._read_span_bytes
    transferred = []

    def observe(self, conn, selected, **kwargs):
        transferred.extend(record.proof.evidence_ref_id for _, record in selected)
        return read_bytes(self, conn, selected, **kwargs)

    monkeypatch.setattr(view_type, "_read_span_bytes", observe)
    reserved = []

    def reserve(artifact, revision, proof, body_size):
        assert (artifact.source_artifact_id, revision.source_revision_id) == (
            root.source_artifact_id, root.source_revision_id,
        )
        assert body_size > proof.end_byte
        reserved.append(proof.evidence_ref_id)
        return len(reserved) == 1

    allowed = open_admitted_native_evidence_spans(context, refs[:1], reserve_transfer=reserve)
    partial = open_admitted_native_evidence_spans(context, refs[1:], reserve_transfer=reserve)
    assert allowed.complete and allowed.passages[0].text == "quiet "
    assert not partial.complete and partial.passages == (None,)
    assert reserved == list(refs) and transferred == list(refs[:1])

    # A distinct result slot remains visible after the refusal. A historical
    # reopen uses its exact citation proof independently of this read budget.
    reserved.clear()
    partial = open_admitted_native_evidence_spans(context, refs, reserve_transfer=reserve)
    assert partial.passages == (allowed.passages[0], None)
    assert not partial.complete and transferred == [refs[0], refs[0]]
    whole = open_admitted_native_evidence_spans(context, refs)
    assert whole.complete and whole.passages[1] is not None
    assert reserved == list(refs)

    reserved.clear()
    partial = open_admitted_native_evidence_spans(
        context, refs, reserve_transfer=lambda *args: not reserve(*args),
    )
    assert not partial.complete and partial.passages == (None, whole.passages[1])
    assert transferred[-3:] == [refs[0], refs[1], refs[1]] and reserved == list(refs)

    def fail_transfer(*_args, **_kwargs):
        raise RuntimeError("injected byte transfer failure")

    reserved.clear()
    with monkeypatch.context() as fail:
        fail.setattr(view_type, "_read_span_bytes", fail_transfer)
        with pytest.raises(RuntimeError, match="injected byte transfer failure"):
            open_admitted_native_evidence_spans(context, refs[:1], reserve_transfer=reserve)
    retry = open_admitted_native_evidence_spans(context, refs[:1], reserve_transfer=reserve)
    assert not retry.complete and retry.passages == (None,)
    assert reserved == [refs[0], refs[0]]
    assert transferred[-3:] == [refs[0], refs[1], refs[1]]


def test_postgres_reuses_contained_bytes_under_current_exact_passage_checks(pg, monkeypatch):
    from dungeonmind.infrastructure.postgres import vnext_sources

    repo = repository(pg)
    domain, profile, _, root = setup_source(repo, private=True)
    audience = ("role:gm",)
    wide = publish(
        repo, domain, profile, extension(repo, root, operation="extension:wide", start=2, end=12),
        audience=audience,
    )
    first = publish(repo, domain, profile, extension(repo, root), audience=audience)
    second = publish(
        repo, domain, profile, extension(repo, root, operation="extension:second", start=9, end=12),
        audience=audience,
    )
    refs = (first.bindings[0].evidence_ref_id, second.bindings[0].evidence_ref_id)
    arguments = dict(
        repository=repo, space_id=root.space_id,
        revision_id=second.publication_receipt.published_revision_id, domain_contract=domain,
    )
    context = open_native_text_source_access_context(**arguments, audience_labels=audience)
    reference = open_admitted_native_evidence_spans(context, refs)
    original, = open_admitted_native_evidence_spans(
        context, (wide.bindings[0].evidence_ref_id,),
    ).passages
    assert reference.complete and original is not None

    widths = []
    execute = Connection.execute

    def observe(connection, query, *args, **kwargs):
        statement = query if isinstance(query, str) else query.as_string(connection)
        if "AS pins(artifact_id, revision_id, start_byte, width, position)" in statement:
            widths.append(args[0][3])
        return execute(connection, query, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", observe)
    reuse_checks, reservations = [], []

    def reuse(artifact, revision, proof, body_size):
        assert artifact.source_artifact_id == original.pin.source_artifact_id
        assert revision.source_revision_id == original.pin.source_revision_id
        assert revision.content_sha256 == original.pin.content_sha256
        assert body_size == original.source_body_size
        reuse_checks.append(proof.evidence_ref_id)
        if proof.evidence_ref_id == refs[0]:
            return original.text.encode("utf-8")[
                proof.start_byte - original.pin.start_byte:proof.end_byte - original.pin.start_byte
            ]
        return None

    def reserve(_artifact, _revision, proof, _body_size):
        reservations.append(proof.evidence_ref_id)
        return True

    result = open_admitted_native_evidence_spans(
        context, refs, reserve_transfer=reserve, reuse_transfer=reuse,
    )
    assert result == reference
    assert widths == [[0, 3]]
    assert reuse_checks == list(refs)
    assert reservations == [refs[1]]

    with monkeypatch.context() as limited:
        limited.setattr(vnext_sources, "MAX_NATIVE_TEXT_PASSAGE_BATCH_BYTES", 8)
        one = open_admitted_native_evidence_spans(
            context, refs, reserve_transfer=reserve, reuse_transfer=reuse,
        )
    assert one.passages == (reference.passages[0], None) and not one.complete
    assert widths[-1] == [0] and reservations == [refs[1]]

    denied = open_native_text_source_access_context(**arguments, audience_labels=frozenset())
    reuse_checks.clear()
    refused = open_admitted_native_evidence_spans(denied, refs, reuse_transfer=reuse)
    assert refused.passages == (None, None)
    assert not reuse_checks

    with pytest.raises(NativeTextSourceAccessIntegrityError) as forged:
        open_admitted_native_evidence_spans(
            context, refs[:1], reuse_transfer=lambda *args: b"X" * 6,
        )
    assert forged.value.reason == "bounded source span differs from committed bytes"

    # Mutate only a byte outside the reused span. Source integrity still runs
    # even when every result slot has zero bytes to transfer.
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions "
            "SET body_bytes = set_byte(body_bytes, 0, mod(get_byte(body_bytes, 0) + 1, 256)) "
            "WHERE space_id = %s AND admission_id = %s",
            (root.space_id, root.admission_id),
        )
    with pytest.raises(NativeTextSourceAccessIntegrityError) as drift:
        open_admitted_native_evidence_spans(context, refs[:1], reuse_transfer=reuse)
    assert drift.value.reason == "native passage batch integrity failed"
    assert widths[-1] == [0]


def test_postgres_extension_reads_historical_links_without_graph_bodies(pg, monkeypatch):
    from dungeonmind.application.vnext.native_source_extension import (
        recover_native_source_evidence_extension,
    )

    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    middle = publish(repo, domain, profile, extension(repo, root))
    parent = publish(
        repo, domain, profile,
        extension(repo, root, operation="extension:parent", start=9, end=12),
    )
    request = extension(repo, root, operation="extension:target", start=16, end=20)
    middle_id = middle.publication_receipt.published_revision_id
    parent_id = parent.publication_receipt.published_revision_id
    execute = Connection.execute
    revision_reads = []

    def count(connection, query, params=None, **kwargs):
        statement = query if isinstance(query, str) else query.as_string(connection)
        if (
            "knowledge_revisions" in statement
            and statement.lstrip().startswith("SELECT")
            and params in ((root.space_id, middle_id), (root.space_id, parent_id))
        ):
            columns = statement.split("FROM", 1)[0].replace(",", " ").split()
            revision_reads.append((params[1], "graph_payload" in columns))
        return execute(connection, query, params, **kwargs)

    with monkeypatch.context() as trace:
        trace.setattr(Connection, "execute", count)
        receipt = publish(repo, domain, profile, request)
    assert [full for rev, full in revision_reads if rev == middle_id] == [False]
    assert (parent_id, True) in revision_reads
    evidence = access(repo, domain, root, receipt.bindings[0].evidence_ref_id)
    assert evidence.status == "available"
    assert evidence.span_sha256 == request.spans[0].expected_slice_sha256

    def recover():
        return recover_native_source_evidence_extension(
            repository=repo, request=request, domain_contract=domain, semantic_profile=profile
        )

    assert publish(repo, domain, profile, request) == recover() == receipt
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_revisions SET graph_payload = '{}'::jsonb "
            "WHERE space_id=%s AND revision_id=%s",
            (root.space_id, middle_id),
        )
    with pytest.raises(PersistenceIntegrityError, match="record_fingerprint drift"):
        recover()
    with pytest.raises(PersistenceIntegrityError, match="record_fingerprint drift"):
        publish(repo, domain, profile, request)

    next_request = extension(repo, root, operation="extension:next", start=21, end=24)
    next_receipt = publish(repo, domain, profile, next_request)
    next_evidence = access(repo, domain, root, next_receipt.bindings[0].evidence_ref_id)
    assert next_evidence.span_sha256 == next_request.spans[0].expected_slice_sha256


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("parent_column", "publication parent Graph header drift"),
        ("parent_envelope", "publication parent Graph header drift"),
        ("malformed_header", "failed to reconstruct KnowledgeRevision"),
    ],
)
def test_postgres_extension_refuses_historical_link_drift(pg, change, message):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    middle = publish(repo, domain, profile, extension(repo, root))
    publish(
        repo, domain, profile,
        extension(repo, root, operation="extension:parent", start=9, end=12),
    )
    request = extension(repo, root, operation="extension:target", start=16, end=20)
    assignment = {
        "parent_column": sql.SQL("parent_revision_id = revision_id"),
        "parent_envelope": sql.SQL(
            "parent_revision_id = revision_id, "
            "revision_payload = jsonb_set(revision_payload, '{parent_revision_id}', "
            "to_jsonb(revision_id))"
        ),
        "malformed_header": sql.SQL("revision_payload = '{}'::jsonb"),
    }[change]
    with pg.database.transaction() as conn:
        conn.execute(
            sql.SQL("UPDATE dungeonmind.knowledge_revisions SET {} "
                    "WHERE space_id=%s AND revision_id=%s").format(assignment),
            (root.space_id, middle.publication_receipt.published_revision_id),
        )
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match=message):
        publish(repo, domain, profile, request)
    assert snapshot(pg) == before


def test_postgres_batch_reads_only_matching_extension_and_preserves_epoch(pg, monkeypatch):
    from dungeonmind.infrastructure.postgres import vnext_sources

    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    old = repo.open_native_source_view(root.space_id)
    needed = publish(repo, domain, profile, extension(repo, root))
    unrelated = extension(repo, root, operation="extension:unrelated", start=16, end=20)
    publish(repo, domain, profile, unrelated)
    current = repo.open_native_source_view(root.space_id)
    pair = root.source_artifact_id, root.source_revision_id
    wanted = (*pair, needed.bindings[0].span_id)
    base = (*pair, root.bindings[0].span_id)
    checked = []
    verify = vnext_sources._verify_extension_row

    def observe(conn, space_id, row, **kwargs):
        checked.append(row["extension_id"])
        return verify(conn, space_id, row, **kwargs)

    monkeypatch.setattr(vnext_sources, "_verify_extension_row", observe)
    assert old.get_native_text_sources((wanted,)) == (None,)
    result = current.get_native_text_sources((wanted, base, wanted))
    assert [item.span_proof.span_id for item in result] == [wanted[2], base[2], wanted[2]]
    assert checked == [needed.extension_id]
    assert result[0].authority_epoch == needed.source_authority_epoch

    repo.withdraw_native_source(
        space_id=root.space_id, source_artifact_id=pair[0], source_revision_id=pair[1],
    )
    assert current.get_native_text_sources((wanted,)) == (result[0],)
    fresh = repo.open_native_source_view(root.space_id)
    assert fresh.get_native_text_sources((wanted,))[0].source_artifact.status == "retracted"


def test_exact_source_open_batches_extensions_and_reuses_its_verified_root(pg, monkeypatch):
    from dungeonmind.infrastructure.postgres import vnext_sources

    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    old = repo.open_native_source_view(root.space_id)
    wanted = publish(repo, domain, profile, extension(repo, root))
    extra = publish(repo, domain, profile, extension(
        repo, root, operation="extension:unrelated", start=16, end=20,
    ))
    view = repo.open_native_source_view(root.space_id)
    pair = root.source_artifact_id, root.source_revision_id
    key = (*pair, wanted.bindings[0].span_id)
    args = dict(source_artifact_id=key[0], source_revision_id=key[1], span_id=key[2])
    assert old.get_native_text_source(**args) is None
    expected, = view.get_native_text_sources((key,))
    assert expected is not None
    queries = []
    execute = Connection.execute

    def count(connection, query, *args, **kwargs):
        queries.append(query if isinstance(query, str) else query.as_string(connection))
        return execute(connection, query, *args, **kwargs)

    def refuse_reread(*args, **kwargs):
        pytest.fail("exact source open re-read its verified original admission")

    with monkeypatch.context() as trace:
        trace.setattr(Connection, "execute", count)
        trace.setattr(vnext_sources, "_read_native_record", refuse_reread)
        assert view.get_native_text_source(**args) == expected
    assert sum("knowledge_native_source_extensions" in query for query in queries) == 1
    assert sum("knowledge_publication_receipts" in query for query in queries) == 1

    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_publication_receipts SET record_fingerprint = %s "
            "WHERE space_id = %s AND publication_id = %s",
            ("0" * 64, root.space_id, extra.extension_id),
        )
    with pytest.raises(PersistenceIntegrityError, match="publication receipt fingerprint drift"):
        view.get_native_text_source(**args)


@pytest.mark.parametrize(
    "change",
    ["body", "source", "root", "slice", "epoch", "parent", "space", "metadata", "utf8", "bounds"],
)
def test_postgres_invalid_request_preserves_publication(pg, change):
    exercise_refusal(repository(pg), change)


def test_postgres_duplicate_and_overlapping_intervals(pg):
    exercise_duplicates(repository(pg))


def test_postgres_current_access_replay_and_forged_root(pg):
    exercise_access_and_conflict(repository(pg))


@pytest.mark.parametrize(
    "hook",
    [
        "_after_revision_insert",
        "_after_receipt_insert",
        "_after_native_source_insert",
        "_after_native_receipt_insert",
    ],
)
def test_postgres_atomic_rollback_at_every_write_stage(pg, hook):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    req = extension(repo, root)
    before = snapshot(pg)

    def fail():
        raise RuntimeError("injected transaction failure")

    setattr(repo, hook, fail)
    with pytest.raises(RuntimeError, match="injected"):
        publish(repo, domain, profile, req)
    assert snapshot(pg) == before


def test_postgres_acknowledgement_loss_recovery_after_reopen(pg):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    req = extension(repo, root)

    def fail():
        raise RuntimeError("lost commit acknowledgement")

    repo._after_native_publication_commit = fail
    with pytest.raises(KnowledgePublicationOutcomeUnknownError):
        publish(repo, domain, profile, req)
    before = snapshot(pg)
    reopened = repository(pg)
    receipt = publish(reopened, domain, profile, req)
    assert receipt == reopened.get_native_source_evidence_extension_receipt(
        root.space_id, req.extension_id
    )
    assert snapshot(pg) == before


def test_postgres_concurrent_same_operation_is_exactly_once(pg):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    req = extension(repo, root)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: publish(repository(pg), domain, profile, req), range(2)))
    assert results[0] == results[1]
    with pg.database.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM dungeonmind.knowledge_native_source_extensions"
            ).fetchone()["n"]
            == 1
        )


def test_postgres_concurrent_parent_epoch_race_is_fail_closed(pg):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    requests = [
        extension(repo, root, operation=f"extension:race:{i}", start=2 + i, end=8 + i)
        for i in range(2)
    ]

    def run(req):
        try:
            return publish(repository(pg), domain, profile, req)
        except (KnowledgeStaleParentRevisionError, NativeTextSourceAdmissionIntegrityError):
            return "refused"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, requests))
    assert sum(r == "refused" for r in results) == 1
    with pg.database.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM dungeonmind.knowledge_native_source_extensions"
            ).fetchone()["n"]
            == 1
        )


@pytest.mark.parametrize("hide_requested_span", [False, True])
def test_postgres_tampered_extension_receipt_cannot_open_or_replay(pg, hide_requested_span):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    req = extension(repo, root)
    receipt = publish(repo, domain, profile, req)
    with pg.database.transaction() as conn:
        replacement = (
            "receipt_payload #- '{proofs,0}'"
            if hide_requested_span
            else """jsonb_set(receipt_payload,'{source_revision_id}', '"forged"')"""
        )
        conn.execute(
            sql.SQL(
                "UPDATE dungeonmind.knowledge_native_source_extensions "
                "SET receipt_payload={} WHERE space_id=%s AND extension_id=%s"
            ).format(sql.SQL(replacement)),
            (root.space_id, req.extension_id),
        )
    with pytest.raises(PersistenceIntegrityError):
        publish(repo, domain, profile, req)
    with pytest.raises(PersistenceIntegrityError):
        access(repo, domain, root, receipt.bindings[0].evidence_ref_id)
    view = repo.open_native_source_view(root.space_id)
    with pytest.raises(PersistenceIntegrityError):
        view.get_native_text_sources((
            (root.source_artifact_id, root.source_revision_id, receipt.bindings[0].span_id),
        ))


def test_populated_extension_authority_refuses_downgrade(pg):
    import subprocess
    import sys
    from pathlib import Path

    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    publish(repo, domain, profile, extension(repo, root))
    before = snapshot(pg)
    result = subprocess.run(
        [sys.executable, "-B", "-m", "alembic", "downgrade", "0017_publication_admission"],
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "cannot downgrade populated native source extensions" in result.stderr
    assert snapshot(pg) == before
    with pg.database.transaction() as conn:
        assert (
            conn.execute("SELECT version_num FROM dungeonmind.alembic_version").fetchone()[
                "version_num"
            ]
            == "0053_direct_record_retirement"
        )


def test_postgres_governed_extension_commits_one_child_and_replays(pg):
    exercise_governed_extension(repository(pg), lambda: repository(pg))


def test_postgres_governed_extension_rolls_back_both_changes(pg):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)
    request = governed_extension(repo, root)
    before = snapshot(pg)

    def fail():
        raise RuntimeError("injected combined publication failure")

    repo._after_native_receipt_insert = fail
    with pytest.raises(RuntimeError, match="injected combined"):
        publish(repo, domain, profile, request)
    assert snapshot(pg) == before


@pytest.mark.parametrize("governed", [False, True])
def test_postgres_metadata_recovery_after_withdrawal(pg, governed):
    from tests.unit.test_vnext_native_source_evidence_extension import exercise_metadata_recovery

    repo = repository(pg)
    request, receipt = exercise_metadata_recovery(repo, governed=governed)
    # The helper asserts head/event conservation; all tables remain unchanged
    # across an additional recovery using original immutable descriptors.
    from dungeonmind.application.vnext.native_source_extension import (
        recover_native_source_evidence_extension,
    )
    from tests.unit.test_vnext_native_source_evidence_extension import _domain, _profile

    domain, profile = _domain(), _profile()
    domain.claim_modes = ["test:source"]
    from dungeonmind.contracts.vnext.domain import SemanticProfilePredicate

    profile.predicates = [
        SemanticProfilePredicate(term="test:name", allowed_value_kinds=["literal"])
    ]
    before = snapshot(pg)
    assert (
        recover_native_source_evidence_extension(
            repository=repository(pg),
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )
        == receipt
    )
    assert snapshot(pg) == before


@pytest.mark.parametrize("corruption", ["missing_root", "missing_ancestor", "wrong_row", "cycle"])
def test_postgres_recovery_verifies_immutable_ancestry(pg, corruption):
    from tests.unit.test_vnext_native_source_evidence_extension import (
        exercise_corrupt_recovery_ancestry,
    )

    exercise_corrupt_recovery_ancestry(repository(pg), corruption)


@pytest.mark.parametrize(
    "variant", ["partition", "gap", "different_role", "split_term", "dead_end"]
)
def test_search_can_prefer_complete_authorized_subdivision(pg, variant):
    repo = repository(pg)
    domain, profile, _, root = setup_source(repo)

    def add(name, start, end, role="support"):
        request = extension(repo, root, operation="extension:" + name, start=start, end=end)
        request.spans[0].evidence_role = role
        return publish(repo, domain, profile, request).bindings[0].evidence_ref_id

    parent = add("parent", 2, 11)
    split = 5 if variant == "split_term" else 8
    left = add("left", 2, split)
    right = add(
        "right",
        split + int(variant == "gap"),
        11,
        "context" if variant == "different_role" else "support",
    )
    context = open_native_text_source_access_context(
        repository=repo,
        space_id=root.space_id,
        revision_id=repo.get_head(root.space_id).head_revision_id,
        domain_contract=domain,
    )

    def hits(refs, **kwargs):
        result = search_admitted_native_spans(context, refs, ("quiet",), **kwargs)
        assert result.complete
        return [match.pin.evidence_ref_id for match in result.matches]

    refs = (parent, left, right)
    original = hits(refs)
    assert parent in original
    assert hits(refs[:2], prefer_partitions=True) == original
    if variant == "dead_end":
        extra = add("short", 2, 4)
        context = open_native_text_source_access_context(
            repository=repo,
            space_id=root.space_id,
            revision_id=repo.get_head(root.space_id).head_revision_id,
            domain_contract=domain,
        )
        refs = (*refs, extra)
    assert hits(refs, prefer_partitions=True) == (
        [left] if variant in ("partition", "dead_end") else original
    )
    if variant == "partition":
        both = search_admitted_native_spans(context, refs, ("quiet", "map"), prefer_partitions=True)
        assert both.matches[0].pin.evidence_ref_id == parent
    assert (
        open_admitted_native_span(
            context,
            search_admitted_native_spans(
                context,
                [parent],
                ("quiet",),
            )
            .matches[0]
            .pin,
        ).text
        == "quiet map"
    )
