from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from time import perf_counter_ns

import pytest

from dungeonmind.application.vnext.errors import (
    KnowledgePublicationOutcomeUnknownError,
    KnowledgeStaleParentRevisionError,
    NativeTextSourceAccessIntegrityError,
)
from dungeonmind.application.vnext.initialization import initialize_empty_knowledge_space
from dungeonmind.application.vnext.native_source_access import (
    NativeTextSourceMembership,
    list_admitted_native_text_sources,
    open_admitted_native_evidence_spans,
    open_admitted_native_span,
    open_admitted_native_text,
    open_admitted_native_text_batch,
    open_native_text_source_access_context,
    rank_native_span_matches,
    refresh_native_text_source_access_context,
    refresh_native_text_source_access_scope,
    search_admitted_native_spans,
)
from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.contracts.vnext.common import LabelsAnyVisibility
from dungeonmind.contracts.vnext.native_source import (
    MAX_NATIVE_SPAN_SEARCH_BYTES,
    MAX_NATIVE_SPAN_SEARCH_CANDIDATES,
    MAX_NATIVE_SPAN_SEARCH_MATCHES,
    MAX_NATIVE_TEXT_PASSAGE_BATCH_SPANS,
    MAX_NATIVE_TEXT_PASSAGE_BYTES,
    NativeTextEvidenceSpanRequestV1,
    NativeTextSpanPin,
)
from dungeonmind.domain.errors import PersistenceIntegrityError, PersistenceUnavailableError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.selective_native_sources import (
    open_selective_native_text_source_access_context,
)
from dungeonmind.infrastructure.postgres.selective_read_projection import (
    publish_selective_read_projection,
)
from dungeonmind.infrastructure.postgres.vnext_knowledge import (
    PostgresKnowledgeRevisionRepository,
)
from dungeonmind.infrastructure.postgres.vnext_operator_sources import (
    PostgresOperatorSourceRepository,
)
from tests.unit.test_vnext_native_source_admission import (
    BODY,
    NOW,
    _assert_exact_origin_admissions,
    _domain,
    _profile,
    _request,
)
from tests.unit.test_vnext_operator_source_binding import _fixture as _operator_fixture

pytestmark = pytest.mark.integration


def _repository(pg) -> PostgresNativeSourceEvidenceRepository:
    return PostgresNativeSourceEvidenceRepository(pg.database)


def _knowledge(repository: PostgresNativeSourceEvidenceRepository):
    return PostgresKnowledgeRevisionRepository(repository._database)


def _init(repository, *, visibility_labels=None):
    domain, profile = _domain(visibility_labels=visibility_labels), _profile()
    receipt = initialize_empty_knowledge_space(
        repository=repository,
        space_id="space:postgres-native-source",
        initialization_id="init:postgres-native-source",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    return domain, profile, receipt


@pytest.mark.parametrize("padding", [128, 262_144])
def test_postgres_reopens_only_exact_authorized_span(pg, monkeypatch, padding, record_property):
    from psycopg import Connection

    repository = _repository(pg)
    label = "test.visibility:gm"
    domain, profile, genesis = _init(repository, visibility_labels=[label])
    selected = "Éphanna opened the gate — twice."
    prefix = "One session earlier.\r\n"
    start = len(prefix.encode("utf-8"))
    raw = selected.encode("utf-8")
    request = _request(
        space_id=genesis.space_id,
        parent_revision_id=genesis.published_revision_id,
        body=prefix + selected + "\r\n" + "x" * padding,
        visibility=LabelsAnyVisibility(kind="labels_any", labels=[label]),
    )
    end = start + len(raw)
    slice_digest = sha256(raw).hexdigest()
    request = request.model_copy(update={
        "spans": [*request.spans, NativeTextEvidenceSpanRequestV1(
            client_ref="selected", evidence_role="support",
            start_byte=start, end_byte=end, expected_slice_sha256=slice_digest,
        )],
    })
    receipt = publish_native_text_source_evidence(
        repository=repository, request=request, domain_contract=domain, semantic_profile=profile,
    )
    context_args = dict(
        repository=repository, space_id=genesis.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    context = open_native_text_source_access_context(**context_args, audience_labels=[label])
    hidden = open_native_text_source_access_context(**context_args)
    full, passage = receipt.bindings
    pin = NativeTextSpanPin(
        evidence_ref_id=passage.evidence_ref_id,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
        content_sha256=request.expected_body_sha256,
        span_id=passage.span_id,
        start_byte=start, end_byte=end, slice_sha256=slice_digest,
    )
    statements = []
    execute = Connection.execute

    def record(connection, query, *args, **kwargs):
        statements.append(query if isinstance(query, str) else query.as_string(connection))
        return execute(connection, query, *args, **kwargs)

    with monkeypatch.context() as capture:
        capture.setattr(Connection, "execute", record)
        assert open_admitted_native_span(hidden, pin) is None
        assert not any("substring(body_bytes" in sql for sql in statements)
        statements.clear()
        assert open_admitted_native_span(context, pin.model_copy(update={
            "end_byte": start + MAX_NATIVE_TEXT_PASSAGE_BYTES + 1,
        })) is None
        assert not statements
        for wrong in (
            {"source_revision_id": "source-revision:foreign"},
            {"content_sha256": "0" * 64},
            {"start_byte": start + 1},
            {"slice_sha256": "0" * 64},
            {"span_id": "span:foreign"},
        ):
            assert open_admitted_native_span(context, pin.model_copy(update=wrong)) is None
        if padding == 128:
            full_pin = pin.model_copy(update={
                "span_id": full.span_id, "evidence_ref_id": full.evidence_ref_id,
                "start_byte": 0, "end_byte": len(request.body_text.encode("utf-8")),
                "slice_sha256": request.expected_body_sha256,
            })
            assert open_admitted_native_span(context, full_pin) is None
        assert not any("substring(body_bytes" in sql for sql in statements)
        statements.clear()
        started = perf_counter_ns()
        reopened = open_admitted_native_span(context, pin)
        first_ms = (perf_counter_ns() - started) / 1_000_000

    assert reopened is not None
    assert reopened.pin == pin and reopened.text == selected
    assert reopened.source_authority_epoch == context.source_view.epoch
    assert sum("NULL AS body_bytes" in sql for sql in statements) == 1
    assert sum("substring(body_bytes" in sql for sql in statements) == 1
    assert not any(
        "a.body_bytes,\n" in sql for sql in statements if "substring(body_bytes" not in sql
    )
    started = perf_counter_ns()
    assert open_admitted_native_span(context, pin) == reopened
    repeat_ms = (perf_counter_ns() - started) / 1_000_000
    record_property("passage_bytes", len(raw))
    record_property("body_bytes", len(request.body_text.encode("utf-8")))
    record_property("passage_sql_statements", len(statements))
    record_property("passage_first_ms", first_ms)
    record_property("passage_repeat_ms", repeat_ms)

    if padding == 128:
        repository.withdraw_native_source(
            space_id=genesis.space_id, source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
        )
        refreshed = refresh_native_text_source_access_context(
            repository=repository, context=context,
        )
        assert open_admitted_native_span(refreshed, pin) is None
    else:
        # Change an unselected byte. The range digest still matches, but the
        # source revision as a whole no longer qualifies for any read.
        with pg.database.transaction() as connection:
            connection.execute(
                """
                UPDATE dungeonmind.knowledge_native_source_admissions
                SET body_bytes = set_byte(body_bytes, 0, 90)
                WHERE space_id = %s AND source_revision_id = %s
                """,
                (genesis.space_id, receipt.source_revision_id),
            )
        with monkeypatch.context() as capture:
            capture.setattr(Connection, "execute", record)
            statements.clear()
            with pytest.raises(NativeTextSourceAccessIntegrityError):
                open_admitted_native_span(context, pin)
        assert not any("substring(body_bytes" in sql for sql in statements)


def test_open_ordered_native_evidence_spans_batches_only_authorized_ranges(
    pg, monkeypatch, record_property,
):
    from psycopg import Connection

    repository = _repository(pg)
    label = "test.visibility:gm"
    domain, profile, genesis = _init(repository, visibility_labels=[label])
    receipt = genesis
    bodies = []
    refs = []
    sources = (("Éphanna opened the gate.\n", "Jev heard it."), ("The party turned east.",))
    for index, fragments in enumerate(sources):
        raw_fragments = tuple(text.encode() for text in fragments)
        raw_body = b"Earlier.\r\n" + b"".join(raw_fragments) + b"x" * 262_144
        bodies.append(raw_body)
        request = _request(
            space_id=genesis.space_id, parent_revision_id=receipt.published_revision_id,
            body=raw_body.decode(),
            visibility=LabelsAnyVisibility(kind="labels_any", labels=[label]),
        )
        spans = list(request.spans)
        start = len(b"Earlier.\r\n")
        for sequence, fragment in enumerate(raw_fragments):
            end = start + len(fragment)
            spans.append(NativeTextEvidenceSpanRequestV1(
                client_ref=f"selected-{sequence}", evidence_role="support",
                start_byte=start, end_byte=end, expected_slice_sha256=sha256(fragment).hexdigest(),
            ))
            start = end
        receipt = publish_native_text_source_evidence(
            repository=repository, domain_contract=domain, semantic_profile=profile,
            request=request.model_copy(update={
                "spans": spans, "admission_id": f"admission:batch-{index}",
            }),
        )
        refs.append(tuple(binding.evidence_ref_id for binding in receipt.bindings))

    context_args = dict(
        repository=repository, space_id=genesis.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    context = open_native_text_source_access_context(**context_args, audience_labels=[label])
    hidden = open_native_text_source_access_context(**context_args)
    full, first, second = refs[0]
    _, other = refs[1]
    ordered = (other, "ev:unavailable", second, full, first)
    compare_ids = (other, second, first)
    execute = Connection.execute
    statements = []

    def record(connection, query, *args, **kwargs):
        statements.append(query if isinstance(query, str) else query.as_string(connection))
        return execute(connection, query, *args, **kwargs)

    with monkeypatch.context() as capture:
        capture.setattr(Connection, "execute", record)
        with pytest.raises(ValueError, match="repeats"):
            open_admitted_native_evidence_spans(context, (first, first))
        with pytest.raises(ValueError, match="span limit"):
            open_admitted_native_evidence_spans(context, [
                f"ev:{i}" for i in range(MAX_NATIVE_TEXT_PASSAGE_BATCH_SPANS + 1)
            ])
        assert not statements
        denied = open_admitted_native_evidence_spans(hidden, ordered)
        assert denied.passages == (None,) * len(ordered)
        assert not any(
            "substring(body_bytes" in sql or "sha256(a.body_bytes)" in sql for sql in statements
        )
        result = open_admitted_native_evidence_spans(context, ordered)
        statements.clear()
        started = perf_counter_ns()
        matched = open_admitted_native_evidence_spans(context, compare_ids)
        batch_ms = (perf_counter_ns() - started) / 1_000_000
        batch_statements = len(statements)
        assert sum("substring(body_bytes" in sql for sql in statements) == 1
        assert sum("sha256(a.body_bytes)" in sql for sql in statements) == 1
        assert all("SELECT DISTINCT artifact_id, revision_id" in sql
                   for sql in statements if "sha256(a.body_bytes)" in sql)
        statements.clear()
        started = perf_counter_ns()
        legacy = open_admitted_native_text_batch(context, compare_ids)
        legacy_ms = (perf_counter_ns() - started) / 1_000_000
        legacy_statements = len(statements)
    assert not result.complete
    picked = tuple(p for p in result.passages if p is not None)
    assert matched.complete and matched.passages == picked
    assert tuple(p.pin.evidence_ref_id for p in picked) == compare_ids
    assert result.passages[1] is result.passages[3] is None
    for passage, opened in zip(picked, legacy, strict=True):
        assert opened.status == "available"
        body = opened.body_text.encode()
        selected = body[opened.span_start_byte:opened.span_end_byte]
        assert passage.source_body_size == len(body)
        assert len(selected) < passage.source_body_size
        assert passage.text == selected.decode()
        assert passage.pin.slice_sha256 == opened.span_sha256
        assert open_admitted_native_span(context, passage.pin) == passage
    record_property("batch_selected_bytes", sum(len(p.text.encode()) for p in picked))
    record_property("legacy_source_bytes", sum(map(len, bodies)))
    record_property("batch_sql_statements", batch_statements)
    record_property("legacy_sql_statements", legacy_statements)
    record_property("batch_first_ms", batch_ms)
    record_property("legacy_batched_first_ms", legacy_ms)

    with pg.database.transaction() as connection:
        connection.execute(
            """
            UPDATE dungeonmind.knowledge_native_source_admissions
            SET body_bytes=set_byte(body_bytes, 0, 90)
            WHERE space_id=%s AND source_revision_id=%s
            """,
            (genesis.space_id, receipt.source_revision_id),
        )
    with pytest.raises(NativeTextSourceAccessIntegrityError):
        open_admitted_native_evidence_spans(context, compare_ids)
    repository.withdraw_native_source(
        space_id=genesis.space_id, source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    fresh = refresh_native_text_source_access_context(repository=repository, context=context)
    reopened = open_admitted_native_evidence_spans(fresh, compare_ids)
    assert reopened.passages == (None, picked[1], picked[2])


def test_span_search_breaks_ties_by_authorized_source_frequency(pg):
    repository = _repository(pg)
    label = "test.visibility:gm"
    domain, profile, genesis = _init(repository, visibility_labels=[label])
    parent = genesis.published_revision_id
    refs = []
    for index, lines in enumerate((
        ("Session 29", "Brin told the group", "Brin met the group"),
        ("Session 1",),
    )):
        body = "\n".join(lines) + "\nUnrelated private context.\n"
        request = _request(
            space_id=genesis.space_id, parent_revision_id=parent, body=body,
            admission_id=f"admit:rank-{index}",
            visibility=LabelsAnyVisibility(kind="labels_any", labels=[label]) if index else None,
        )
        spans = []
        for n, line in enumerate(lines):
            raw = line.encode()
            start = body.encode().index(raw)
            spans.append(NativeTextEvidenceSpanRequestV1(
                client_ref=f"line-{n}", evidence_role="support",
                start_byte=start, end_byte=start + len(raw),
                expected_slice_sha256=sha256(raw).hexdigest(),
            ))
        receipt = publish_native_text_source_evidence(
            repository=repository, domain_contract=domain, semantic_profile=profile,
            request=request.model_copy(update={"spans": spans}),
        )
        parent = receipt.published_revision_id
        refs.extend(binding.evidence_ref_id for binding in receipt.bindings)

    def ranked(labels):
        access = open_native_text_source_access_context(
            repository=repository, space_id=genesis.space_id, revision_id=parent,
            domain_contract=domain, audience_labels=labels,
        )
        result = search_admitted_native_spans(
            access, refs, ("session", "29", "brin", "group"),
        )
        # The original search contract still breaks ties in caller order.
        assert result.matches[0].pin.evidence_ref_id == refs[0]
        ordered = rank_native_span_matches(result.matches)
        assert set(ordered) == set(result.matches)
        return [match.pin.evidence_ref_id for match in ordered]

    # A hidden occurrence cannot affect order. Repeated mentions within a
    # single revision do not make the character less distinctive.
    assert ranked([]) == refs[:3]
    assert ranked([label]) == [refs[1], refs[2], refs[0], refs[3]]


def test_native_span_search_nominates_source_only_witnesses_without_opening_bodies(
    pg, monkeypatch, record_property,
):
    from psycopg import Connection

    repository = _repository(pg)
    label = "test.visibility:gm"
    domain, profile, genesis = _init(repository, visibility_labels=[label])
    stronger = "Éphanna opened the gate marked İ.\r\n"
    weaker = "The gate closed at dawn."
    left = "Earlier scene.\r\n"
    body = left + stronger + weaker + "\r\n" + "x" * 262_144
    request = _request(
        space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id,
        body=body, visibility=LabelsAnyVisibility(kind="labels_any", labels=[label]),
    )
    first = len(left.encode())
    second = first + len(stronger.encode())
    receipt = publish_native_text_source_evidence(
        repository=repository, domain_contract=domain, semantic_profile=profile,
        request=request.model_copy(update={
            "spans": [*request.spans, *[
                NativeTextEvidenceSpanRequestV1(
                    client_ref=name, evidence_role="support",
                    start_byte=start, end_byte=start + len(text.encode()),
                    expected_slice_sha256=sha256(text.encode()).hexdigest(),
                )
                for name, start, text in (
                    ("stronger", first, stronger), ("weaker", second, weaker),
                )
            ]],
        }),
    )
    context_args = dict(
        repository=repository, space_id=genesis.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    context = open_native_text_source_access_context(**context_args, audience_labels=[label])
    hidden = open_native_text_source_access_context(**context_args)
    full, strong, weak = receipt.bindings
    requested = (full.evidence_ref_id, weak.evidence_ref_id, strong.evidence_ref_id)
    terms = ("ÉPHANNA", "gate")
    statements = []
    execute = Connection.execute

    def record(connection, query, *args, **kwargs):
        statements.append(query if isinstance(query, str) else query.as_string(connection))
        return execute(connection, query, *args, **kwargs)

    with monkeypatch.context() as capture:
        capture.setattr(Connection, "execute", record)
        denied = search_admitted_native_spans(hidden, requested, terms)
        assert denied.complete and denied.matches == () and not denied.scanned_bytes
        assert not any("substring(body_bytes" in sql for sql in statements)
        statements.clear()
        started = perf_counter_ns()
        found = search_admitted_native_spans(context, requested, terms)
        first_ms = (perf_counter_ns() - started) / 1_000_000

    assert not found.complete
    assert found.graph_revision_id == receipt.published_revision_id
    assert found.source_authority_epoch == context.source_view.epoch
    expected = (strong.evidence_ref_id, weak.evidence_ref_id)
    assert tuple(match.pin.evidence_ref_id for match in found.matches) == expected
    assert [match.matched_terms for match in found.matches] == [("gate", "éphanna"), ("gate",)]
    dotted = search_admitted_native_spans(context, expected, ("İ",))
    assert dotted.complete and len(dotted.matches) == 1
    assert dotted.matches[0].pin == found.matches[0].pin
    assert dotted.matches[0].matched_terms == ("İ".casefold(),)
    assert found.scanned_spans == 2
    assert found.scanned_bytes == len((stronger + weaker).encode())
    assert not any("substring(body_bytes" in sql for sql in statements)
    assert sum("knowledge_native_span_terms" in sql for sql in statements) == 1
    assert sum("NULL AS body_bytes" in sql for sql in statements) == 1
    assert not any("sha256(a.body_bytes)" in sql for sql in statements)
    started = perf_counter_ns()
    assert search_admitted_native_spans(context, requested, terms) == found
    record_property("scan_first_ms", first_ms)
    record_property("scan_repeat_ms", (perf_counter_ns() - started) / 1_000_000)
    record_property("source_bytes", len(body.encode()))
    record_property("scan_bytes", found.scanned_bytes)
    record_property("scan_sql_statements", len(statements))
    for match, text in zip(found.matches, (stronger, weaker), strict=True):
        reopened = open_admitted_native_span(context, match.pin)
        assert reopened is not None and reopened.text == text
    miss = search_admitted_native_spans(context, expected, ("unmatched",))
    assert miss.complete and miss.matches == () and miss.scanned_bytes == found.scanned_bytes

    # Prepare an existing proof without changing Graph or source-authority state.
    exact_pin = found.matches[0].pin
    with pg.database.transaction() as connection:
        connection.execute(
            "DELETE FROM dungeonmind.knowledge_native_span_terms WHERE span_id = %s",
            (exact_pin.span_id,),
        )
    incomplete = search_admitted_native_spans(context, expected, terms)
    assert not incomplete.complete and incomplete.matches == (found.matches[1],)
    for _ in range(2):
        assert repository.prepare_native_span_terms(
            space_id=genesis.space_id, pins=(exact_pin,),
        ) == 1
    assert repository.get_head(genesis.space_id).head_revision_id == receipt.published_revision_id
    assert repository.open_native_source_view(genesis.space_id).epoch == context.source_view.epoch
    assert search_admitted_native_spans(context, requested, terms) == found

    def corrupt_byte(position):
        with pg.database.transaction() as connection:
            connection.execute(
                """
                UPDATE dungeonmind.knowledge_native_source_admissions
                SET body_bytes = set_byte(body_bytes, %s, 90)
                WHERE space_id = %s AND source_revision_id = %s
                """,
                (position, genesis.space_id, receipt.source_revision_id),
            )

    # The selected slice still matches, but reopening checks the entire body.
    corrupt_byte(0)
    assert search_admitted_native_spans(context, requested, terms) == found
    with pytest.raises(NativeTextSourceAccessIntegrityError) as full_digest:
        open_admitted_native_span(context, found.matches[0].pin)
    assert full_digest.value.reason == "source record integrity failed"
    with pytest.raises(PersistenceIntegrityError):
        repository.prepare_native_span_terms(space_id=genesis.space_id, pins=(exact_pin,))

    # Nomination still uses the published term proof after source byte corruption.
    # A fresh exact read must refuse either corrupted source.
    corrupt_byte(first)
    assert search_admitted_native_spans(context, requested, terms) == found
    with pytest.raises(NativeTextSourceAccessIntegrityError):
        open_admitted_native_evidence_spans(context, expected)

    # Term proof drift refuses nomination, and missing terms are partial.
    with pg.database.transaction() as connection:
        connection.execute(
            "UPDATE dungeonmind.knowledge_native_span_terms SET terms = ARRAY['tampered'] "
            "WHERE span_id = %s", (strong.span_id,),
        )
    with pytest.raises(NativeTextSourceAccessIntegrityError) as corrupt:
        search_admitted_native_spans(context, expected, terms)
    assert corrupt.value.reason == "native passage batch integrity failed"
    with pg.database.transaction() as connection:
        connection.execute(
            "DELETE FROM dungeonmind.knowledge_native_span_terms WHERE span_id = %s",
            (strong.span_id,),
        )
    partial = search_admitted_native_spans(context, expected, terms)
    assert not partial.complete and partial.matches == (found.matches[1],)

    repository.withdraw_native_source(
        space_id=genesis.space_id, source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    refreshed = refresh_native_text_source_access_context(repository=repository, context=context)
    withdrawn = search_admitted_native_spans(refreshed, expected, terms)
    assert withdrawn.complete and withdrawn.matches == () and not withdrawn.scanned_bytes


@pytest.mark.parametrize("width", [16, MAX_NATIVE_TEXT_PASSAGE_BYTES])
def test_native_span_search_bounds_bytes_and_result_count(pg, width):
    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    fragment = "witness " * (width // 8)
    count = MAX_NATIVE_SPAN_SEARCH_MATCHES + 1 if width == 16 else 9
    request = _request(
        space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id,
        body=fragment * count + "unsearched tail",
    )
    slice_digest = sha256(fragment.encode()).hexdigest()
    receipt = publish_native_text_source_evidence(
        repository=repository, domain_contract=domain, semantic_profile=profile,
        request=request.model_copy(update={
            "spans": [NativeTextEvidenceSpanRequestV1(
                client_ref=f"span-{index}", evidence_role="support",
                start_byte=width * index, end_byte=width * (index + 1),
                expected_slice_sha256=slice_digest,
            ) for index in range(count)],
        }),
    )
    context = open_native_text_source_access_context(
        repository=repository, space_id=genesis.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    requested = tuple(binding.evidence_ref_id for binding in reversed(receipt.bindings))
    found = search_admitted_native_spans(context, requested, ("witness",))
    scanned = min(count, MAX_NATIVE_SPAN_SEARCH_BYTES // width)
    assert not found.complete and found.scanned_spans == scanned
    assert found.scanned_bytes == scanned * width
    assert tuple(match.pin.evidence_ref_id for match in found.matches) == requested[
        :min(scanned, MAX_NATIVE_SPAN_SEARCH_MATCHES)
    ]
    prefix = requested[:1] * MAX_NATIVE_SPAN_SEARCH_CANDIDATES
    capped = search_admitted_native_spans(context, prefix + requested[1:], ("witness",))
    assert not capped.complete and capped.scanned_spans == 1
    assert capped.matches[0].pin.evidence_ref_id == requested[0]
    expanded = search_admitted_native_spans(
        context, prefix + requested[1:], ("witness",), transfer_waves=2, max_matches=count,
    )
    assert expanded.complete and expanded.scanned_spans == count
    assert expanded.scanned_bytes == count * width
    assert tuple(match.pin.evidence_ref_id for match in expanded.matches) == requested
    shorter = search_admitted_native_spans(
        context, requested, ("witness",), transfer_waves=2, max_matches=2,
    )
    assert not shorter.complete and shorter.scanned_spans == count
    assert shorter.matches == expanded.matches[:2]
    batch = open_admitted_native_evidence_spans(context, requested)
    assert batch.complete == (scanned == count)
    returned = tuple(p.pin.evidence_ref_id for p in batch.passages if p is not None)
    assert returned == requested[:scanned]
    assert batch.passages[scanned:] == (None,) * (count - scanned)


def test_ordered_native_span_waves_preserve_whole_source_limit_on_text_only(pg, monkeypatch):
    from psycopg import Connection

    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    receipt = genesis
    width = MAX_NATIVE_TEXT_PASSAGE_BYTES
    fragment = "witness " * (width // 8)
    slice_digest = sha256(fragment.encode()).hexdigest()
    refs = []
    for index, (count, tail) in enumerate(((9, ""), (1, "unselected tail"))):
        request = _request(
            space_id=genesis.space_id, parent_revision_id=receipt.published_revision_id,
            body=fragment * count + tail,
        )
        receipt = publish_native_text_source_evidence(
            repository=repository, domain_contract=domain, semantic_profile=profile,
            request=request.model_copy(update={
                "admission_id": f"admission:transfer-wave-{index}",
                "spans": [NativeTextEvidenceSpanRequestV1(
                    client_ref=f"span-{position}", evidence_role="support",
                    start_byte=width * position, end_byte=width * (position + 1),
                    expected_slice_sha256=slice_digest,
                ) for position in range(count)],
            }),
        )
        refs.append(tuple(binding.evidence_ref_id for binding in receipt.bindings))

    context = open_native_text_source_access_context(
        repository=repository, space_id=genesis.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    first, later = refs
    ordered = (*first[:8], *later, first[-1])
    batch = open_admitted_native_evidence_spans(context, ordered)
    assert not batch.complete and batch.passages[8:] == (None, None)

    execute = Connection.execute
    statements = []

    def record(connection, query, *args, **kwargs):
        statements.append(query if isinstance(query, str) else query.as_string(connection))
        return execute(connection, query, *args, **kwargs)

    with monkeypatch.context() as capture:
        capture.setattr(Connection, "execute", record)
        with pytest.raises(ValueError, match="wave count"):
            open_admitted_native_evidence_spans(context, ordered, transfer_waves=5)
        assert not statements
        expanded = open_admitted_native_evidence_spans(context, ordered, transfer_waves=2)

    assert sum("span_index_matches" in sql for sql in statements) == 1
    assert sum("substring(body_bytes" in sql for sql in statements) == 2
    assert not expanded.complete and expanded.passages[-1] is None
    assert expanded.passages[:8] == batch.passages[:8]
    assert tuple(p.pin.evidence_ref_id for p in expanded.passages[:-1]) == ordered[:-1]
    assert open_admitted_native_span(context, expanded.passages[8].pin) == expanded.passages[8]

    statements.clear()
    with monkeypatch.context() as capture:
        capture.setattr(Connection, "execute", record)
        for options in ({"transfer_waves": 5}, {"max_matches": 129}):
            with pytest.raises(ValueError):
                search_admitted_native_spans(context, ordered, ("witness",), **options)
        assert not statements
        nominations = search_admitted_native_spans(
            context, ordered, ("witness",), transfer_waves=2, max_matches=len(ordered),
        )
    assert nominations.complete
    assert nominations.scanned_spans == len(ordered)
    assert nominations.scanned_bytes == len(ordered) * width
    assert tuple(match.pin.evidence_ref_id for match in nominations.matches) == ordered
    assert all(match.matched_terms == ("witness",) for match in nominations.matches)
    assert all(not hasattr(match, "text") for match in nominations.matches)
    assert sum("span_index_matches" in sql for sql in statements) == 1
    assert sum("knowledge_native_span_terms" in sql for sql in statements) == 1
    assert not any("substring(body_bytes" in sql for sql in statements)
    assert not any("sha256(a.body_bytes)" in sql for sql in statements)


def test_term_search_finds_last_partition_but_never_the_whole_pin(pg):
    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    parts = (b"Lanterns. ", b"Indigo.")
    request = _request(
        space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id,
        body=b"".join(parts).decode(),
    )
    spans = [
        NativeTextEvidenceSpanRequestV1(
            client_ref=f"part-{offset}", evidence_role="support", start_byte=offset,
            end_byte=offset + len(part), expected_slice_sha256=sha256(part).hexdigest(),
        )
        for offset, part in zip((0, len(parts[0])), parts, strict=True)
    ]
    receipt = publish_native_text_source_evidence(
        repository=repository, domain_contract=domain, semantic_profile=profile,
        request=request.model_copy(update={"spans": [*request.spans, *spans]}),
    )
    context = open_native_text_source_access_context(
        repository=repository, space_id=genesis.space_id,
        revision_id=receipt.publication_receipt.published_revision_id, domain_contract=domain,
    )
    whole, first, last = (item.evidence_ref_id for item in receipt.bindings)
    for order in ((first, last), (last, first)):
        hits = search_admitted_native_spans(context, order, ("indigo",))
        assert hits.complete and hits.scanned_spans == 2
        match, = hits.matches
        assert match.pin.evidence_ref_id == last
        assert open_admitted_native_span(context, match.pin).text == "Indigo."
        batch = open_admitted_native_evidence_spans(context, order)
        assert not batch.complete and batch.passages[1] is None
    rejected = search_admitted_native_spans(context, (whole,), ("indigo",))
    assert not rejected.complete and not rejected.matches and not rejected.scanned_spans


def test_postgres_commits_exact_source_and_replays_after_descendant(pg, monkeypatch):
    from psycopg import Connection

    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    request = _request(
        space_id="space:postgres-native-source",
        parent_revision_id=genesis.published_revision_id,
    )
    receipt = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )
    context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=receipt.published_revision_id,
        domain_contract=domain,
    )
    statements = []
    execute = Connection.execute

    def count(connection, query, *args, **kwargs):
        statements.append(query)
        return execute(connection, query, *args, **kwargs)

    with monkeypatch.context() as counter:
        counter.setattr(Connection, "execute", count)
        access = open_admitted_native_text(context, receipt.bindings[0].evidence_ref_id)
    assert len(statements) == 3
    assert access.status == "available"
    assert access.body_text == BODY

    child = _knowledge(repository).get_revision(request.space_id, receipt.published_revision_id)
    assert child is not None
    from dungeonmind.contracts.vnext.knowledge import PublishKnowledgeRevisionCommand

    next_command = PublishKnowledgeRevisionCommand(
        space_id=request.space_id,
        parent_revision_id=receipt.published_revision_id,
        expected_parent_revision_id=receipt.published_revision_id,
        operation_ids=["op:descendant"],
        graph_schema=child.revision.graph_schema,
        graph_payload=child.graph_payload,
        domain_contract_ref=child.revision.domain_contract_ref,
        semantic_profile_ref=child.revision.semantic_profile_ref,
        migration_origin_ref=child.revision.migration_origin_ref,
        created_at=NOW.replace(minute=2),
    )
    _knowledge(repository).publish_publication(next_command, "pub:descendant")
    replay = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )
    assert replay == receipt
    assert repository.get_head(request.space_id).head_revision_id != receipt.published_revision_id

    # A newer head does not widen this read's Graph membership. The source
    # authority is reopened while the exact parsed child is reused.
    refreshed = refresh_native_text_source_access_context(repository=repository, context=context)
    assert refreshed.parsed is context.parsed
    assert refreshed.revision_id == receipt.published_revision_id
    assert refreshed.source_view is not context.source_view
    assert open_admitted_native_text(refreshed, receipt.bindings[0].evidence_ref_id) == access


def test_postgres_lost_post_commit_response_recovers_and_replays_fresh_repository(pg):
    hook_calls = 0

    def lose_response_after_commit() -> None:
        nonlocal hook_calls
        hook_calls += 1
        if hook_calls == 1:
            raise RuntimeError("injected response loss after commit")

    repository = PostgresNativeSourceEvidenceRepository(
        pg.database,
        after_publication_commit=lose_response_after_commit,
    )
    domain, profile, genesis = _init(repository)
    request = _request(
        space_id="space:postgres-native-source",
        parent_revision_id=genesis.published_revision_id,
    )
    events_before = _knowledge(repository).head_events(request.space_id)
    epoch_before = repository.open_native_source_view(request.space_id).epoch

    # The repository commits, then loses the response. The public operation
    # must recover the exact companion receipt instead of reporting failure.
    recovered = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )
    assert hook_calls == 1
    assert recovered.published_revision_id != genesis.published_revision_id
    assert recovered.publication_receipt.published_revision_id == recovered.published_revision_id

    # Simulate a process/repository restart and exact retry. No second child,
    # event, admission row or epoch increment may be introduced.
    fresh_repository = _repository(pg)
    assert (
        fresh_repository.get_native_source_admission_receipt(request.space_id, request.admission_id)
        == recovered
    )
    assert (
        fresh_repository.get_publication_receipt(request.space_id, request.admission_id)
        == recovered.publication_receipt
    )
    head_after_commit = fresh_repository.get_head(request.space_id)
    events_after_commit = _knowledge(fresh_repository).head_events(request.space_id)
    epoch_after_commit = fresh_repository.open_native_source_view(request.space_id).epoch
    assert head_after_commit is not None
    assert head_after_commit.head_revision_id == recovered.published_revision_id
    assert len(events_after_commit) == len(events_before) + 1
    assert epoch_after_commit == epoch_before + 1

    replay = publish_native_text_source_evidence(
        repository=fresh_repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )
    assert replay == recovered
    assert fresh_repository.get_head(request.space_id) == head_after_commit
    assert _knowledge(fresh_repository).head_events(request.space_id) == events_after_commit
    assert fresh_repository.open_native_source_view(request.space_id).epoch == epoch_after_commit
    with pg.database.transaction() as conn:
        assert (
            conn.execute(
                """
                SELECT COUNT(*) AS n FROM dungeonmind.knowledge_native_source_admissions
                WHERE space_id = %s AND admission_id = %s
                """,
                (request.space_id, request.admission_id),
            ).fetchone()["n"]
            == 1
        )


@pytest.mark.parametrize("failure_stage", ["revision", "publication_receipt", "source", "receipt"])
def test_postgres_failure_rolls_back_child_receipts_event_and_epoch(pg, failure_stage: str):
    domain, profile = _domain(), _profile()

    def fail() -> None:
        raise RuntimeError("injected transaction failure")

    repository = PostgresNativeSourceEvidenceRepository(
        pg.database,
        after_native_source_insert=fail if failure_stage == "source" else None,
        after_native_receipt_insert=fail if failure_stage == "receipt" else None,
    )
    genesis = initialize_empty_knowledge_space(
        repository=repository,
        space_id="space:postgres-native-source",
        initialization_id="init:postgres-native-source",
        created_at=NOW,
        domain_contract=domain,
        semantic_profile=profile,
    )
    repository._after_revision_insert = fail if failure_stage == "revision" else None
    repository._after_receipt_insert = fail if failure_stage == "publication_receipt" else None
    before_epoch = repository.open_native_source_view("space:postgres-native-source").epoch
    before_events = repository.head_events("space:postgres-native-source")
    request = _request(
        space_id="space:postgres-native-source",
        parent_revision_id=genesis.published_revision_id,
    )

    with pytest.raises(KnowledgePublicationOutcomeUnknownError):
        publish_native_text_source_evidence(
            repository=repository,
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )

    assert (
        repository.get_head("space:postgres-native-source").head_revision_id
        == genesis.published_revision_id
    )
    assert repository.head_events("space:postgres-native-source") == before_events
    assert (
        repository.get_native_source_admission_receipt(
            "space:postgres-native-source", request.admission_id
        )
        is None
    )
    assert repository.open_native_source_view("space:postgres-native-source").epoch == before_epoch
    with pg.database.transaction() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM dungeonmind.knowledge_native_source_admissions"
            ).fetchone()["n"]
            == 0
        )


def test_postgres_same_id_concurrent_replay_has_one_committed_result(pg):
    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    request = _request(
        space_id="space:postgres-native-source",
        parent_revision_id=genesis.published_revision_id,
    )

    def publish():
        return publish_native_text_source_evidence(
            repository=_repository(pg),
            request=request,
            domain_contract=domain,
            semantic_profile=profile,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = tuple(pool.map(lambda _: publish(), range(2)))
    assert first == second
    assert len(_knowledge(repository).head_events(request.space_id)) == 2
    assert (
        repository.open_native_source_view(request.space_id).epoch >= first.source_authority_epoch
    )


def test_postgres_different_admissions_racing_same_parent_have_one_winner(pg):
    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    requests = (
        _request(
            space_id="space:postgres-native-source",
            admission_id="admit:first",
            parent_revision_id=genesis.published_revision_id,
        ),
        _request(
            space_id="space:postgres-native-source",
            admission_id="admit:second",
            parent_revision_id=genesis.published_revision_id,
        ),
    )

    def publish(request):
        try:
            return publish_native_text_source_evidence(
                repository=_repository(pg),
                request=request,
                domain_contract=domain,
                semantic_profile=profile,
            )
        except KnowledgeStaleParentRevisionError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(publish, requests))
    assert sum(not isinstance(item, KnowledgeStaleParentRevisionError) for item in outcomes) == 1
    assert sum(isinstance(item, KnowledgeStaleParentRevisionError) for item in outcomes) == 1
    assert len(_knowledge(repository).head_events("space:postgres-native-source")) == 2


def test_postgres_lists_exact_origin_admissions_without_opening_bodies(pg, monkeypatch):
    from dungeonmind.infrastructure.postgres import vnext_sources as storage

    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    verify = storage._verified_native_metadata
    observed = []

    def metadata(conn, space, rows):
        for row in rows:
            assert "body_bytes" not in row
            observed.append(row["admission_id"])
        return verify(conn, space, rows)

    monkeypatch.setattr(storage, "_verified_native_metadata", metadata)
    _assert_exact_origin_admissions(repository, domain, profile, genesis)
    assert set(observed) == {"admit:z", "admit:a"}


def test_postgres_source_metadata_reads_no_body_and_defers_byte_verification(pg, monkeypatch):
    from dungeonmind.application.vnext import list_admitted_native_text_sources
    from dungeonmind.application.vnext.errors import NativeTextSourceAccessIntegrityError
    from dungeonmind.contracts.vnext.native_source import NativeTextSourceOriginV1
    from dungeonmind.infrastructure.postgres import vnext_sources as storage

    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    request = _request(
        space_id="space:postgres-native-source", parent_revision_id=genesis.published_revision_id
    )
    origin = NativeTextSourceOriginV1(
        namespace="test.producer", object_id="object:1", revision_id="r:1"
    )
    request = request.model_copy(update={"origin": origin})
    receipt = publish_native_text_source_evidence(
        repository=repository, request=request, domain_contract=domain, semantic_profile=profile
    )
    context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=receipt.published_revision_id,
        domain_contract=domain,
    )
    actual = storage._verify_native_record
    reads = []

    def record(row, span_rows, space_id, admission_id, *, include_body):
        result = actual(row, span_rows, space_id, admission_id, include_body=include_body)
        reads.append(include_body)
        if not include_body:
            assert row.get("body_bytes") is None
            assert result["body"] is None
        return result

    monkeypatch.setattr(storage, "_verify_native_record", record)
    result = list_admitted_native_text_sources(context)
    assert result.complete and len(result.sources) == 1 and reads == [False]
    assert result.sources[0].origin == origin
    result.sources[0].origin.object_id = "changed"
    assert list_admitted_native_text_sources(context).sources[0].origin == origin
    assert reads == [False, False]
    evidence_id = result.sources[0].evidence_ref_ids[0]
    assert open_admitted_native_text(context, evidence_id).status == "available"
    assert reads == [False, False, True]

    # Metadata is not proof of byte integrity. Exact opening retains that check.
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_native_source_admissions "
            "SET body_bytes=%s WHERE space_id=%s AND admission_id=%s",
            (b"corrupted bytes", request.space_id, request.admission_id),
        )
    assert list_admitted_native_text_sources(context).complete
    with pytest.raises(NativeTextSourceAccessIntegrityError):
        open_admitted_native_text(context, evidence_id)


@pytest.mark.parametrize("corruption", ["fingerprint", "origin"])
def test_postgres_metadata_does_not_skip_record_integrity(pg, corruption):
    from dungeonmind.application.vnext import list_admitted_native_text_sources
    from dungeonmind.application.vnext.errors import NativeTextSourceAccessIntegrityError

    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    request = _request(
        space_id="space:postgres-native-source", parent_revision_id=genesis.published_revision_id
    )
    receipt = publish_native_text_source_evidence(
        repository=repository, request=request, domain_contract=domain, semantic_profile=profile
    )
    context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=receipt.published_revision_id,
        domain_contract=domain,
    )
    with pg.database.transaction() as conn:
        if corruption == "fingerprint":
            conn.execute(
                "UPDATE dungeonmind.knowledge_native_source_admissions "
                "SET record_fingerprint=%s WHERE space_id=%s AND admission_id=%s",
                ("0" * 64, request.space_id, request.admission_id),
            )
        else:
            conn.execute(
                "UPDATE dungeonmind.knowledge_native_source_admissions "
                "SET origin=%s::jsonb WHERE space_id=%s AND admission_id=%s",
                ('{"namespace":"other","object_id":"foreign","revision_id":"other"}',
                 request.space_id, request.admission_id),
            )
    with pytest.raises(NativeTextSourceAccessIntegrityError):
        list_admitted_native_text_sources(context)


@pytest.mark.parametrize("text_first", [True, False])
def test_postgres_retains_pdf_before_publication(pg, text_first):
    from hashlib import sha256
    from io import BytesIO

    from pypdf import PdfWriter

    from dungeonmind.application.vnext.native_pdf_access import open_native_pdf_region
    from dungeonmind.contracts.vnext.pdf_region import NativePdfRegionV1, NativePdfSourceAdmissionV1

    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(output)
    body = output.getvalue()
    request = NativePdfSourceAdmissionV1.model_validate({
        "space_id": "space:postgres-native-source",
        "admission_id": "admission:pdf",
        "created_at": NOW,
        "content_sha256": sha256(body).hexdigest(),
        "source_classification": "test:pdf",
        "authority": "primary",
        "visibility": {"kind": "public"},
    })
    from dungeonmind.application.vnext.errors import KnowledgePublicationIdempotencyConflictError

    text_request = _request(
        space_id=request.space_id, parent_revision_id=genesis.published_revision_id,
    ).model_copy(update={"admission_id": request.admission_id})

    def admit_text():
        return publish_native_text_source_evidence(
            repository=repository, request=text_request, domain_contract=domain,
            semantic_profile=profile,
        )

    if text_first:
        admit_text()
        with pytest.raises(KnowledgePublicationIdempotencyConflictError):
            repository.retain_native_pdf_source(request, body)
        return

    head = repository.get_head(request.space_id)
    old_view = repository.open_native_source_view(request.space_id)
    revision = repository.retain_native_pdf_source(request, body)
    assert repository.retain_native_pdf_source(request, body) == revision
    assert repository.list_public_native_pdf_revisions(request.space_id) == [revision]
    assert repository.list_public_native_pdf_revisions("space:unrelated") == []
    assert repository.list_public_native_pdf_revisions(
        request.space_id, after_revision_id=revision.source_revision_id,
    ) == []
    current_view = repository.open_native_source_view(request.space_id)
    assert current_view.epoch == old_view.epoch + 1
    keys = dict(
        artifact_ids=[revision.source_artifact_id],
        revision_ids=[revision.source_revision_id],
    )
    snapshot = old_view.get_provenance_snapshot(**keys)
    assert snapshot.get_revision(revision.source_revision_id) is None
    current = current_view.get_provenance_snapshot(**keys)
    assert current.get_revision(revision.source_revision_id) == revision
    assert current.get_artifact(revision.source_artifact_id) is not None
    unrelated = repository.open_native_source_view("space:unrelated")
    snapshot = unrelated.get_provenance_snapshot(**keys)
    assert snapshot.get_revision(revision.source_revision_id) is None
    locator = NativePdfRegionV1(
        source_revision_id=revision.source_revision_id,
        content_sha256=revision.content_sha256,
        page=1, left=0, top=0, right=1, bottom=1,
    )
    assert open_native_pdf_region(
        locator, authorized_space_id=request.space_id,
        audience=frozenset(), declared_labels=frozenset(),
        load=repository.get_native_pdf_source,
    ) == body
    with pytest.raises(ValueError, match="outside"):
        open_native_pdf_region(
            locator.model_copy(update={"page": 2}), authorized_space_id=request.space_id,
            audience=frozenset(), declared_labels=frozenset(),
            load=repository.get_native_pdf_source,
        )
    truncated = b"%PDF-1.7\n"
    with pytest.raises(ValueError, match="Invalid PDF"):
        repository.retain_native_pdf_source(
            request.model_copy(update={"content_sha256": sha256(truncated).hexdigest()}),
            truncated,
        )
    assert repository.get_head(request.space_id) == head
    with pytest.raises(KnowledgePublicationIdempotencyConflictError):
        admit_text()

    epoch = repository.withdraw_native_source(
        space_id=request.space_id,
        source_artifact_id=revision.source_artifact_id,
        source_revision_id=revision.source_revision_id,
    )
    fresh = repository.open_native_source_view(request.space_id)
    assert fresh.epoch == epoch == current_view.epoch + 1
    assert fresh.get_provenance_snapshot(**keys).get_artifact(
        revision.source_artifact_id
    ).status == "retracted"
    assert current_view.get_provenance_snapshot(**keys).get_artifact(
        revision.source_artifact_id
    ) == current.get_artifact(revision.source_artifact_id)
    assert repository.get_native_pdf_source(request.space_id, revision.source_revision_id) is None
    assert repository.retain_native_pdf_source(request, body) == revision
    assert repository.get_head(request.space_id) == head


def test_postgres_concurrent_withdrawal_preserves_graph_and_pinned_source_view(pg, monkeypatch):
    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    request = _request(
        space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id
    )
    receipt = publish_native_text_source_evidence(
        repository=repository, request=request, domain_contract=domain, semantic_profile=profile
    )
    context = open_native_text_source_access_context(
        repository=repository, space_id=request.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    evidence_id = receipt.bindings[0].evidence_ref_id
    assert open_admitted_native_text(context, evidence_id).body_text == BODY
    head = repository.get_head(request.space_id)
    events = repository.head_events(request.space_id)
    identity = dict(
        space_id=request.space_id, source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(ValueError):
        repository.withdraw_native_source(**{**identity, "space_id": "space:foreign"})
    transaction = repository._database.transaction

    @contextmanager
    def fail_before_commit():
        with transaction() as conn:
            yield conn
            raise RuntimeError("injected withdrawal rollback")

    with monkeypatch.context() as patch:
        patch.setattr(repository._database, "transaction", fail_before_commit)
        with pytest.raises(RuntimeError, match="injected withdrawal rollback"):
            repository.withdraw_native_source(**identity)
    unchanged = refresh_native_text_source_access_context(repository=repository, context=context)
    assert unchanged.source_view.epoch == context.source_view.epoch
    assert open_admitted_native_text(unchanged, evidence_id).body_text == BODY
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(repository.withdraw_native_source, **identity)
        second = executor.submit(_repository(pg).withdraw_native_source, **identity)
        assert first.result() == second.result() == context.source_view.epoch + 1
    fresh = _repository(pg)
    refreshed = refresh_native_text_source_access_context(repository=fresh, context=context)
    assert refreshed.source_view.epoch == context.source_view.epoch + 1
    assert open_admitted_native_text(refreshed, evidence_id).status == "unavailable"
    assert open_admitted_native_text(context, evidence_id).body_text == BODY
    assert open_admitted_native_text_batch(refreshed, (evidence_id,)) == (
        open_admitted_native_text(refreshed, evidence_id),
    )
    assert open_admitted_native_text_batch(context, (evidence_id,)) == (
        open_admitted_native_text(context, evidence_id),
    )
    assert fresh.get_head(request.space_id) == head
    assert fresh.head_events(request.space_id) == events
    assert (
        fresh.get_native_source_admission_receipt(request.space_id, request.admission_id)
        == receipt
    )


@pytest.mark.parametrize(
    "repository_type", [PostgresNativeSourceEvidenceRepository, PostgresOperatorSourceRepository]
)
def test_refresh_and_exact_source_read_share_one_connection(pg, monkeypatch, repository_type):
    if repository_type is PostgresOperatorSourceRepository:
        authority = _operator_fixture()[3]
        repository = repository_type(pg.database, approval_authority=authority.verifier)
    else:
        repository = repository_type(pg.database)
    domain, profile, genesis = _init(repository)
    request = _request(space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id)
    receipt = publish_native_text_source_evidence(
        repository=repository, request=request, domain_contract=domain, semantic_profile=profile
    )
    context = open_native_text_source_access_context(
        repository=repository, space_id=request.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    evidence_id = receipt.bindings[0].evidence_ref_id
    expected = open_admitted_native_text(context, evidence_id)
    assert expected.body_text == BODY
    original_connect = pg.database.connect
    connections = []

    def connect():
        connection = original_connect()
        connections.append(connection)
        return connection

    monkeypatch.setattr(pg.database, "connect", connect)
    with refresh_native_text_source_access_scope(repository=repository, context=context) as fresh:
        assert fresh.parsed is context.parsed
        assert type(fresh.source_view) is type(context.source_view)
        assert open_admitted_native_text(fresh, evidence_id) == expected
        assert len(connections) == 1
    assert connections[0].closed
    with pytest.raises(PersistenceUnavailableError, match="read scope is closed"):
        open_admitted_native_text(fresh, evidence_id)

    repository.withdraw_native_source(
        space_id=request.space_id,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    before = len(connections)
    with refresh_native_text_source_access_scope(repository=repository, context=context) as fresh:
        assert fresh.source_view.epoch > context.source_view.epoch
        assert open_admitted_native_text(fresh, evidence_id).status == "unavailable"
        assert len(connections) == before + 1
    assert open_admitted_native_text(context, evidence_id) == expected


def test_selection_read_connection_refreshes_authority_and_expires_each_scope(pg, monkeypatch):
    repository = PostgresNativeSourceEvidenceRepository(pg.database)
    domain, profile, genesis = _init(repository)
    request = _request(space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id)
    receipt = publish_native_text_source_evidence(
        repository=repository, request=request, domain_contract=domain, semantic_profile=profile
    )
    context = open_native_text_source_access_context(
        repository=repository, space_id=request.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    evidence_id = receipt.bindings[0].evidence_ref_id
    original_connect = pg.database.connect
    connections = []

    def connect():
        connection = original_connect()
        connections.append(connection)
        return connection

    monkeypatch.setattr(pg.database, "connect", connect)
    with repository.reuse_native_source_read_connection():
        with refresh_native_text_source_access_scope(
            repository=repository, context=context
        ) as first:
            assert open_admitted_native_text(first, evidence_id).body_text == BODY
        assert len(connections) == 1 and not connections[0].closed
        assert connections[0].read_only is True
        with pytest.raises(PersistenceUnavailableError, match="read scope is closed"):
            open_admitted_native_text(first, evidence_id)

        withdrawn_epoch = repository.withdraw_native_source(
            space_id=request.space_id, source_artifact_id=receipt.source_artifact_id,
            source_revision_id=receipt.source_revision_id,
        )
        assert len(connections) == 2 and connections[1].closed
        with (
            repository.reuse_native_source_read_connection(),
            refresh_native_text_source_access_scope(repository=repository, context=context)
            as reopened,
        ):
            assert reopened.source_view.epoch == withdrawn_epoch > first.source_view.epoch
            assert open_admitted_native_text(reopened, evidence_id).status == "unavailable"
        assert len(connections) == 2 and not connections[0].closed
    assert connections[0].closed
    with refresh_native_text_source_access_scope(repository=repository, context=context) as fresh:
        assert open_admitted_native_text(fresh, evidence_id).status == "unavailable"
    assert len(connections) == 3 and connections[2].closed


@pytest.mark.parametrize(
    "repository_type", [PostgresNativeSourceEvidenceRepository, PostgresOperatorSourceRepository]
)
def test_pinned_source_read_scope_reuses_a_read_only_connection(pg, monkeypatch, repository_type):
    if repository_type is PostgresOperatorSourceRepository:
        authority = _operator_fixture()[3]
        repository = repository_type(pg.database, approval_authority=authority.verifier)
    else:
        repository = repository_type(pg.database)
    domain, profile, genesis = _init(repository)
    request = _request(
        space_id="space:postgres-native-source",
        parent_revision_id=genesis.published_revision_id,
    )
    receipt = publish_native_text_source_evidence(
        repository=repository,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
    )
    context = open_native_text_source_access_context(
        repository=repository,
        space_id=request.space_id,
        revision_id=receipt.published_revision_id,
        domain_contract=domain,
    )
    evidence_id = receipt.bindings[0].evidence_ref_id
    expected = open_admitted_native_text(context, evidence_id)
    assert expected.body_text == BODY
    connections = []
    connect = pg.database.connect

    def counted_connect():
        connection = connect()
        connections.append(connection)
        return connection

    monkeypatch.setattr(pg.database, "connect", counted_connect)
    with context.source_view.read_scope() as view:
        scoped = replace(context, source_view=view)
        assert view.epoch == context.source_view.epoch
        assert open_admitted_native_text(scoped, evidence_id) == expected
        with pytest.raises(PersistenceIntegrityError), view._database.transaction() as conn:
            row = conn.execute("SHOW transaction_read_only").fetchone()
            assert row["transaction_read_only"] == "on"
            conn.execute("SELECT 1 / 0")
        assert open_admitted_native_text(scoped, evidence_id) == expected
        assert open_admitted_native_text(scoped, "missing").status == "unavailable"
        with (
            view._database.transaction(),
            pytest.raises(PersistenceUnavailableError, match="requires sequential reads"),
        ):
            open_admitted_native_text(scoped, evidence_id)
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(open_admitted_native_text, scoped, evidence_id)
            with pytest.raises(PersistenceUnavailableError, match="belongs to another thread"):
                future.result()
        assert open_admitted_native_text(scoped, evidence_id) == expected
        metadata = {
            "artifact_ids": [expected.source_artifact_id],
            "revision_ids": [expected.source_revision_id],
        }
        snapshot = view.get_native_metadata_snapshot(**metadata)
        assert snapshot.provenance.get_artifact(expected.source_artifact_id) is not None
        assert len(connections) == 1
    assert connections[0].closed
    with pytest.raises(PersistenceUnavailableError, match="read scope is closed"):
        open_admitted_native_text(scoped, evidence_id)


@pytest.mark.parametrize("missing_span", [False, True])
def test_native_metadata_snapshot_batches_text_admission_and_span_reads(
    pg, monkeypatch, missing_span,
):
    from psycopg import Connection

    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    parent_id = genesis.published_revision_id
    receipts = []
    for index in range(5):
        request = _request(
            space_id=genesis.space_id,
            admission_id=f"admit:batch-{index}",
            parent_revision_id=parent_id,
            body=f"{BODY}\nSource {index}",
        )
        receipt = publish_native_text_source_evidence(
            repository=repository, request=request, domain_contract=domain, semantic_profile=profile
        )
        receipts.append(receipt)
        parent_id = receipt.published_revision_id

    view = repository.open_native_source_view(genesis.space_id)
    statements = []
    execute = Connection.execute

    def count(connection, query, *args, **kwargs):
        statements.append(query)
        return execute(connection, query, *args, **kwargs)

    with monkeypatch.context() as counter:
        counter.setattr(Connection, "execute", count)
        for selection in (receipts[:1], receipts):
            statements.clear()
            artifacts = [item.source_artifact_id for item in selection]
            revisions = [item.source_revision_id for item in selection]
            snapshot = view.get_native_metadata_snapshot(
                artifact_ids=artifacts, revision_ids=revisions
            )
            assert set(snapshot.provenance.artifacts_by_id) == set(artifacts)
            assert set(snapshot.provenance.revisions_by_id) == set(revisions)
            assert len(statements) == 3

    keys = [
        (receipt.source_artifact_id, receipt.source_revision_id, proof.span_id)
        for receipt in reversed(receipts)
        for proof in receipt.bindings
    ]
    expected = tuple(
        view.get_native_text_source(
            source_artifact_id=artifact_id, source_revision_id=revision_id, span_id=span_id
        )
        for artifact_id, revision_id, span_id in keys
    )
    assert all(item is not None for item in expected)
    with monkeypatch.context() as counter:
        counter.setattr(Connection, "execute", count)
        for size in (1, len(keys)):
            statements.clear()
            request_keys = [*keys[:size], keys[0], ("absent", "absent", "absent")]
            result = view.get_native_text_sources(request_keys)
            assert result == (*expected[:size], expected[0], None)
            assert len(statements) == 2

    with pg.database.transaction() as conn:
        statement = (
            "DELETE FROM dungeonmind.knowledge_native_source_spans"
            if missing_span
            else "UPDATE dungeonmind.knowledge_native_source_spans "
            """SET proof = proof || '{"unexpected": true}'::jsonb"""
        )
        conn.execute(
            statement + " WHERE space_id = %s AND admission_id = %s",
            (genesis.space_id, receipts[-1].admission_id),
        )
    with pytest.raises(PersistenceIntegrityError, match="span index drift"):
        view.get_native_metadata_snapshot(
            artifact_ids=[item.source_artifact_id for item in receipts],
            revision_ids=[item.source_revision_id for item in receipts],
        )
    with pytest.raises(PersistenceIntegrityError, match="span index drift"):
        view.get_native_text_sources(keys)


def test_native_metadata_snapshot_preserves_legacy_mirror_normalization(pg):
    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    receipt = publish_native_text_source_evidence(
        repository=repository,
        request=_request(
            space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id,
        ),
        domain_contract=domain,
        semantic_profile=profile,
    )
    view = repository.open_native_source_view(genesis.space_id)
    selectors = dict(
        artifact_ids=[receipt.source_artifact_id], revision_ids=[receipt.source_revision_id],
    )
    with pg.database.transaction() as conn:
        conn.execute(
            """
            UPDATE dungeonmind.knowledge_native_source_admissions AS a
            SET span_proofs = (
                SELECT jsonb_agg(item.proof - 'schema_version' ORDER BY item.ordinality)
                FROM jsonb_array_elements(a.span_proofs) WITH ORDINALITY AS item(proof, ordinality)
            )
            WHERE (space_id, admission_id) = (%s, %s)
            """,
            (genesis.space_id, receipt.admission_id),
        )
    snapshot = view.get_native_metadata_snapshot(**selectors)
    assert snapshot.provenance.get_revision(receipt.source_revision_id) is not None

    with pg.database.transaction() as conn:
        conn.execute(
            """
            UPDATE dungeonmind.knowledge_native_source_spans
            SET proof = proof - 'schema_version'
            WHERE (space_id, admission_id) = (%s, %s)
            """,
            (genesis.space_id, receipt.admission_id),
        )
    # The raw sides now agree, but the original mirror reads the normalized
    # typed proof, whose required wire representation includes schema_version.
    with pytest.raises(PersistenceIntegrityError, match="span index drift"):
        view.get_native_metadata_snapshot(**selectors)


@pytest.mark.parametrize("audience_can_open", [True, False])
def test_selective_source_membership_matches_exact_source_only_authority(
    pg, monkeypatch, audience_can_open,
):
    repository = _repository(pg)
    label = "test:private"
    domain, profile, genesis = _init(repository, visibility_labels=[label])
    request = _request(
        space_id=genesis.space_id,
        parent_revision_id=genesis.published_revision_id,
        visibility=LabelsAnyVisibility(kind="labels_any", labels=[label]),
    )
    receipt = publish_native_text_source_evidence(
        repository=repository, request=request, domain_contract=domain, semantic_profile=profile,
    )
    pin = dict(space_id=request.space_id, revision_id=receipt.published_revision_id)
    labels = [label] if audience_can_open else []
    options = dict(**pin, domain_contract=domain, audience_labels=labels)
    ordinary = open_native_text_source_access_context(repository=repository, **options)
    assert open_selective_native_text_source_access_context(repository, **options) is None
    publish_selective_read_projection(pg.database, **pin)
    publish_selective_read_projection(
        pg.database, space_id=genesis.space_id, revision_id=genesis.published_revision_id,
    )

    def fail_graph_open(*args, **kwargs):
        pytest.fail("source-only preparation attempted a full Graph open")

    monkeypatch.setattr(repository, "get_revision", fail_graph_open)
    monkeypatch.setattr(repository, "get_revision_for_native_read", fail_graph_open)
    monkeypatch.setattr(
        "dungeonmind.application.vnext.native_source_access.build_parsed_knowledge_revision",
        fail_graph_open,
    )
    candidate = open_selective_native_text_source_access_context(repository, **options)
    assert isinstance(candidate.parsed, NativeTextSourceMembership)
    assert candidate.parsed.identity == ordinary.parsed.identity
    assert candidate.parsed.evidence_by_id == ordinary.parsed.evidence_by_id
    expected_catalog = list_admitted_native_text_sources(ordinary)
    assert list_admitted_native_text_sources(candidate) == expected_catalog
    evidence_id = receipt.bindings[0].evidence_ref_id
    expected = open_admitted_native_text(ordinary, evidence_id)
    assert expected.status == ("available" if audience_can_open else "unavailable")
    assert open_admitted_native_text(candidate, evidence_id) == expected
    assert open_admitted_native_text_batch(candidate, (evidence_id, "unknown")) == (
        expected, open_admitted_native_text(ordinary, "unknown"),
    )

    historical = open_selective_native_text_source_access_context(
        repository, **(options | {"revision_id": genesis.published_revision_id}),
    )
    assert open_admitted_native_text(historical, evidence_id).status == "unavailable"
    repository.withdraw_native_source(
        space_id=request.space_id,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with refresh_native_text_source_access_scope(repository=repository, context=candidate) as fresh:
        assert fresh.source_view.epoch > candidate.source_view.epoch
        assert open_admitted_native_text(fresh, evidence_id).status == "unavailable"
    assert open_admitted_native_text(candidate, evidence_id) == expected


@pytest.mark.parametrize(
    "corruption",
    ["evidence_missing", "evidence_changed", "evidence_scalar", "source_seal", "header"],
)
def test_active_source_membership_rejects_incomplete_or_corrupt_projection(pg, corruption):
    repository = _repository(pg)
    domain, profile, genesis = _init(repository)
    request = _request(space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id)
    receipt = publish_native_text_source_evidence(
        repository=repository, request=request, domain_contract=domain, semantic_profile=profile,
    )
    pin = dict(space_id=request.space_id, revision_id=receipt.published_revision_id)
    publish_selective_read_projection(pg.database, **pin)
    with pg.database.transaction() as connection:
        if corruption == "evidence_missing":
            connection.execute(
                "DELETE FROM dungeonmind.selective_read_records WHERE family = 'evidence'"
            )
        elif corruption == "evidence_changed":
            connection.execute(
                """UPDATE dungeonmind.selective_read_records
                SET value = jsonb_set(value, '{can_open_source}', 'false')
                WHERE family = 'evidence'"""
            )
        elif corruption == "evidence_scalar":
            connection.execute(
                "UPDATE dungeonmind.selective_read_records SET value='null' WHERE family='evidence'"
            )
        elif corruption == "header":
            connection.execute(
                """UPDATE dungeonmind.knowledge_revisions SET revision_payload = jsonb_set(
                revision_payload, '{domain_contract_ref,descriptor_sha256}', to_jsonb(%s::text))""",
                ("0" * 64,),
            )
        else:
            connection.execute(
                "UPDATE dungeonmind.selective_read_activations SET source_sql_sha256 = %s",
                ("0" * 64,),
            )

    def resolve_domain(domain_ref, profile_ref):
        assert corruption != "header", "descriptor resolver received an unauthenticated header"
        return domain

    with pytest.raises(PersistenceIntegrityError, match="selective"):
        open_selective_native_text_source_access_context(
            repository, **pin, domain_contract=resolve_domain,
        )


def test_current_source_policy_applies_to_pinned_metadata_and_citations(pg):
    from dungeonmind.contracts.vnext.native_source import NativeTextSourceOriginV1

    writer = _repository(pg)
    domain, profile, genesis = _init(writer)
    origin = NativeTextSourceOriginV1(
        namespace="test.producer", object_id="object:policy", revision_id="r:1",
    )
    request = _request(
        space_id=genesis.space_id, parent_revision_id=genesis.published_revision_id,
    )
    prefix = BODY[:7].encode()
    request = request.model_copy(update={
        "origin": origin,
        "spans": [*request.spans, NativeTextEvidenceSpanRequestV1(
            client_ref="bounded", evidence_role="support", start_byte=0, end_byte=len(prefix),
            expected_slice_sha256=sha256(prefix).hexdigest(),
        )],
    })
    receipt = publish_native_text_source_evidence(
        repository=writer, request=request, domain_contract=domain, semantic_profile=profile,
    )
    revoked = False
    tamper = False

    def policy(space, entries):
        assert space == genesis.space_id
        assert all(item_origin == origin for _, _, item_origin in entries)
        if tamper:
            for artifact, _, _ in entries:
                artifact.source_classification = "test.source:changed"
        return [
            artifact.model_copy(update={"status": "retracted"}) if revoked else artifact
            for artifact, _, _ in entries
        ]

    reader = PostgresNativeSourceEvidenceRepository(pg.database, source_read_projection=policy)
    context = open_native_text_source_access_context(
        repository=reader, space_id=genesis.space_id,
        revision_id=receipt.published_revision_id, domain_contract=domain,
    )
    artifact_id, revision_id = receipt.source_artifact_id, receipt.source_revision_id
    span_id = receipt.bindings[0].span_id

    def check(view, expected):
        metadata = view.get_native_metadata_snapshot(
            artifact_ids=[artifact_id], revision_ids=[revision_id],
        )
        assert metadata.provenance.get_artifact(artifact_id).status == expected
        assert metadata.get_origin(artifact_id, revision_id) == origin
        row, = view.get_native_span_metadata(((artifact_id, revision_id, span_id),))
        assert row.artifact.status == expected
        exact = view.get_native_text_source(
            source_artifact_id=artifact_id, source_revision_id=revision_id, span_id=span_id,
        )
        assert exact.source_artifact.status == expected

    check(context.source_view, "active")
    assert list_admitted_native_text_sources(context=context).sources
    bounded = next(proof for proof in receipt.bindings if proof.client_ref == "bounded")
    evidence_id = bounded.evidence_ref_id
    assert open_admitted_native_text(context, evidence_id).status == "available"
    passages = open_admitted_native_evidence_spans(context, (evidence_id,))
    assert passages.passages[0] is not None
    tamper = True
    with pytest.raises(PersistenceIntegrityError, match="changed record identity"):
        check(context.source_view, "active")
    tamper = False
    revoked = True
    with context.source_view.read_scope() as view:
        check(view.open_coherent_view(), "retracted")
    assert not list_admitted_native_text_sources(context=context).sources
    assert open_admitted_native_text(context, evidence_id).status == "unavailable"

    def reuse(*_):
        pytest.fail("revoked document bytes reached the reuse boundary")

    denied = open_admitted_native_evidence_spans(context, (evidence_id,), reuse_transfer=reuse)
    assert denied.passages == (None,)
    check(writer.open_native_source_view(genesis.space_id), "active")
    revoked = False
    check(context.source_view, "active")
    writer.withdraw_native_source(
        space_id=genesis.space_id, source_artifact_id=artifact_id, source_revision_id=revision_id,
    )
    check(reader.open_native_source_view(genesis.space_id), "retracted")
