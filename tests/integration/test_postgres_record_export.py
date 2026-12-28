"""Canonical exports over an imported snapshot and record-only descendants."""

import json

import pytest
from psycopg import Connection

from dungeonmind.application.vnext import materialization
from dungeonmind.application.vnext.materialization import decode_native_graph_payload
from dungeonmind.application.vnext.native_source_admission import (
    _snapshot_command,
    plan_native_source_append,
)
from dungeonmind.domain.canonical import canonical_json, sha256_text
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_append,
    record_export,
)
from dungeonmind.infrastructure.postgres.record_export import export_record_graph
from dungeonmind.infrastructure.postgres.record_source import RecordSourceCommand
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _export(db, rid):
    return export_record_graph(db, space_id=SPACE, revision_id=rid)


def test_preserve_original_order_and_encode_record_child_as_native_snapshot(isolated, monkeypatch):
    db = isolated
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(db)
    graph = genesis_command().graph_payload
    graph["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    assert graph["entities"][0]["entity_id"] > "ent:00"
    parent = repo.publish_revision(genesis_command(payload=graph)).revision
    convert_fixture(db, parent)
    domain, profile = _lab_descriptors()
    request = _request(space_id=SPACE, parent_revision_id=parent.revision_id)
    plan = plan_native_source_append(
        parent=parent, request=request, domain_contract=domain, semantic_profile=profile
    )
    expected = _snapshot_command(plan, decode_native_graph_payload(graph)).graph_payload
    command = RecordSourceCommand(request, domain, profile, lambda *_: True)
    pin = command.prepare(db)
    command.dispatch(db, pin)
    child = command.read(db, pin).publication_receipt.published_revision_id
    assert _export(db, parent.revision_id) == canonical_json(graph).encode()

    def unexpected_raw_digest(_payload):
        pytest.fail("record normalization fingerprinted the raw Graph payload")

    with monkeypatch.context() as normalization:
        normalization.setattr(materialization, "canonical_sha256", unexpected_raw_digest)
        assert _export(db, child) == canonical_json(expected).encode()
        stored = repo._read_record_graph(SPACE, child)
    assert stored.graph_payload_sha256 == sha256_text(canonical_json(expected))
    assert _export(db, "unknown") is None
    assert export_record_graph(db, space_id="other", revision_id=child) is None


def _publish(db, command):
    pin = command.prepare(db)
    command.dispatch(db, pin)
    return command.read(db, pin)


@pytest.mark.parametrize("split_batches", [False, True])
def test_pin_source_person_and_link_independently(admitted, monkeypatch, split_batches):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    before = _export(db, source)
    person = _publish(db, make("person", source))
    ids = {item.client_op_id: item.durable_id for item in person.results}
    after = _export(db, person.published_revision_id)
    link = _publish(db, make("link", person.published_revision_id, ids["entity-op"]))
    assert _export(db, source) == before
    assert _export(db, person.published_revision_id) == after
    assert len(json.loads(before)["entities"]) == 1
    assert ids["entity-op"] in {e["entity_id"] for e in json.loads(after)["entities"]}
    previous = {a["assertion_id"] for a in json.loads(after)["assertions"]}
    assert {ids["Scout"], ids["Guide"]} <= previous
    checked_headers = []
    receipt_reads = []
    header_reads = []
    endpoint_reads = []
    read_header = record_append._verify_record_header
    execute = Connection.execute

    def observe_header(row, space, revision_id):
        checked_headers.append(revision_id)
        return read_header(row, space, revision_id)

    def observe_query(conn, query, *args, **kwargs):
        cursor = execute(conn, query, *args, **kwargs)
        statement = str(query)
        if (
            "FROM dungeonmind.knowledge_publication_receipts" in statement
            and "record_fingerprint" in statement
        ):
            receipt_reads.append(cursor.rowcount)
        if "JOIN dungeonmind.knowledge_head_events tip" in statement:
            header_reads.append(statement)
        if "true AS opening" in statement:
            endpoint_reads.append(statement)
        return cursor

    with monkeypatch.context() as observed:
        observed.setattr(record_append, "_verify_record_header", observe_header)
        observed.setattr(Connection, "execute", observe_query)
        if split_batches:
            observed.setattr(record_export, "_HISTORY_BATCH_SIZE", 2)
        current = json.loads(_export(db, link.published_revision_id))
        assert checked_headers == [link.published_revision_id, person.published_revision_id, source]
        assert receipt_reads == [3]
        batches = 2 if split_batches else 1
        assert len(header_reads) == 1 + batches
        assert len(endpoint_reads) == batches
        receipt_reads.clear()
        checked_headers.clear()
        assert _export(db, source) == before
    assert checked_headers == [source]
    assert receipt_reads == [1]
    assert {a["assertion_id"] for a in current["assertions"]} == previous | {
        link.results[0].durable_id
    }


@pytest.mark.parametrize("receipt_count", [0, 2])
def test_retained_export_requires_one_exact_receipt(admitted, monkeypatch, receipt_count):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    _publish(db, make("person", source))
    execute = Connection.execute

    def replace_receipts(conn, query, *args, **kwargs):
        cursor = execute(conn, query, *args, **kwargs)
        if str(query).startswith(record_export._RECORD_RECEIPT_SELECT):
            rows = list(cursor)
            assert len(rows) == 1
            return iter(rows * receipt_count)
        return cursor

    monkeypatch.setattr(Connection, "execute", replace_receipts)
    with pytest.raises(
        PersistenceIntegrityError, match="expected one publication for record revision"
    ):
        _export(db, source)


# Replace a row in the isolated fixture. The staging guard rejects UPDATE.
_replace_evidence = """
    WITH saved AS (
        DELETE FROM dungeonmind.knowledge_record_versions
        WHERE kind='evidence' AND start_at IN (
            SELECT event_id FROM dungeonmind.knowledge_head_events
            WHERE previous_revision_id IS NOT NULL
        ) RETURNING *
    ) INSERT INTO dungeonmind.knowledge_record_versions
        (space_id, space_key, kind, record_id, start_at, end_at, position_override, body)
    SELECT space_id, space_key, kind, record_id, start_at, {}, {}, body FROM saved
"""


@pytest.mark.parametrize(
    ("damage", "error"),
    [
        (
            """DELETE FROM dungeonmind.knowledge_record_versions WHERE kind='assertions'
            AND start_at=(SELECT min(event_id) FROM dungeonmind.knowledge_head_events)""",
            "record_fingerprint",
        ),
        (_replace_evidence.format("end_at", "2"), "change mismatch"),
        (
            """UPDATE dungeonmind.knowledge_publication_receipts
            SET record_fingerprint=repeat('1',64) WHERE publication_id <> 'person'""",
            "receipt drift",
        ),
        (
            """UPDATE dungeonmind.knowledge_head_events
            SET occurred_at=occurred_at + interval '1 second'
            WHERE previous_revision_id IS NOT NULL AND target_revision_id <>
            (SELECT head_revision_id FROM dungeonmind.knowledge_heads)""",
            "event drift",
        ),
        (
            _replace_evidence.format(
                "(SELECT max(event_id) FROM dungeonmind.knowledge_head_events)", "position_override"
            ),
            "change mismatch",
        ),
    ],
)
def test_damaged_ancestor_or_extra_close_invalidates_export(admitted, damage, error):
    db, receipt, make = admitted
    person = _publish(db, make("person", receipt.publication_receipt.published_revision_id))
    with db.transaction() as conn:
        assert conn.execute(damage).rowcount
    with pytest.raises(PersistenceIntegrityError, match=error):
        _export(db, person.published_revision_id)
