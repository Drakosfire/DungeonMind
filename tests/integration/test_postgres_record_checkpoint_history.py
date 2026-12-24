"""Assemble synthetic checkpoints and verify a later plan on a fresh connection."""

import json
import re

import pytest
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.application.vnext.record_checkpoint import deletion_checkpoint
from dungeonmind.application.vnext.records import KnowledgeHeadEvent
from dungeonmind.contracts.vnext.knowledge import KnowledgeHead
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_append import _header
from dungeonmind.infrastructure.postgres.vnext_knowledge import _advance_head
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_decision import _insert
from tests.integration.test_postgres_record_export import _export, _publish
from tests.integration.test_postgres_record_retirement import _plan
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_record_checkpoint import _prepare, _proof

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _fixture_checkpoint(db, args, *, damage=None):
    """Test setup only. The staging guard still discards the entire import."""
    plan = _plan(db, args["request"])
    assert dict(plan.residuals) == args["retired"]
    stored = deletion_checkpoint(**args)
    child = stored.revision
    with db.transaction() as conn:
        if not re.fullmatch("append_[a-f0-9]{32}", conn.info.dbname):
            raise RuntimeError("expected disposable database")
        for kind, key, start in plan.versions:
            assert (
                conn.execute(
                    """DELETE FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind=%s AND record_id=%s AND start_at=%s""",
                    (SPACE, kind, key, start),
                ).rowcount
                == 1
            )
        for rid, digest in plan.residuals:
            assert (
                conn.execute(
                    """UPDATE dungeonmind.knowledge_revisions SET retired_payload_sha256=%s
                   WHERE space_id=%s AND revision_id=%s""",
                    (digest, SPACE, rid),
                ).rowcount
                == 1
            )
        doc = child.model_dump(mode="json")
        fingerprint = canonical_sha256(dict(revision=doc, graph_payload=stored.graph_payload))
        conn.execute(
            """INSERT INTO dungeonmind.knowledge_revisions
               (space_id,revision_id,parent_revision_id,created_at,graph_schema,
                graph_payload_sha256,schema_version,record_fingerprint,revision_payload)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                SPACE,
                child.revision_id,
                child.parent_revision_id,
                child.created_at,
                child.graph_schema,
                child.graph_payload_sha256,
                child.schema_version,
                fingerprint,
                Jsonb(doc),
            ),
        )
        _advance_head(
            conn,
            KnowledgeHead(
                space_id=SPACE, head_revision_id=child.revision_id, updated_at=child.created_at
            ),
            KnowledgeHeadEvent(
                SPACE, "publish", child.parent_revision_id, child.revision_id, child.created_at
            ),
        )
        # Reinsert only the surviving rows through the real anti-resurrection
        # checks. Never use this fixture as a record-backed deletion writer.
        count = conn.execute(
            """CREATE TEMP TABLE keep ON COMMIT DROP AS
               SELECT * FROM dungeonmind.knowledge_record_versions"""
        ).rowcount
        _insert(conn, _proof(args, child), damage)
        assert not conn.execute("SELECT 1 FROM dungeonmind.knowledge_record_versions").fetchone()
        assert (
            conn.execute(
                "INSERT INTO dungeonmind.knowledge_record_versions SELECT * FROM keep"
            ).rowcount
            == count
        )
    return stored


def _args(db, rid, kind, target, previous=()):
    with db.transaction() as conn:
        parent, _ = _header(conn, SPACE, rid)
    payload = _export(db, rid)
    assert payload is not None
    return _prepare(parent, json.loads(payload), kind, target, previous)


def _person(admitted):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    person = _publish(db, make("person", source))
    ids = {item.client_op_id: item.durable_id for item in person.results}
    return source, person.published_revision_id, ids


@pytest.mark.parametrize(
    "admitted,unsorted", [("original", False), ("unsorted", True)], indirect=["admitted"]
)
def test_replan_across_two_checkpoints_and_a_new_relationship(admitted, unsorted):
    db, _, make = admitted
    source, person, ids = _person(admitted)
    with db.transaction() as conn:
        header, _ = _header(conn, SPACE, source)
        root = header.parent_revision_id
        assert not conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_revisions WHERE graph_payload IS NOT NULL"
        ).fetchone()
    expected = genesis_command().graph_payload
    if unsorted:
        expected["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:00"})
    original = _export(db, source)
    first = _fixture_checkpoint(db, _args(db, person, "assertion", ids["Scout"]))
    checkpoint = first.revision.revision_id
    assert _export(db, person) is None
    assert _export(db, checkpoint) == canonical_json(first.graph_payload).encode()
    link = _publish(db, make("link", checkpoint, ids["entity-op"]))
    second = _fixture_checkpoint(
        db, _args(db, link.published_revision_id, "entity", ids["entity-op"], (person, checkpoint))
    )
    latest = second.revision.revision_id
    assert _export(db, latest) == _export(db, source) == original
    assert _export(db, root) == canonical_json(expected).encode()
    for rid in (person, checkpoint, link.published_revision_id):
        assert _export(db, rid) is None
    protected = _args(db, latest, "entity", "ent:alice")
    with pytest.raises(DeletionRefused, match="shared_source_proof"):
        _plan(db, protected["request"])
    # The head can immediately support a fresh append and a third, independent plan.
    subsequent = _publish(db, make("after", latest, "ent:alice"))
    target = subsequent.results[0].durable_id
    args = _args(db, subsequent.published_revision_id, "assertion", target)
    plan = _plan(db, args["request"])
    assert {key for _, key, _ in plan.versions} == {target}
    assert plan.residuals == (
        (subsequent.published_revision_id, canonical_sha256(second.graph_payload)),
    )


@pytest.mark.parametrize("damage", ["preview", "target", "child"])
def test_resealed_decision_blocks_second_plan(admitted, damage):
    db, _, _ = admitted
    _, person, ids = _person(admitted)
    stored = _fixture_checkpoint(db, _args(db, person, "assertion", ids["Scout"]), damage=damage)
    with pytest.raises(PersistenceIntegrityError, match="checkpoint link"):
        _export(db, stored.revision.revision_id)
    args = _prepare(stored.revision, stored.graph_payload, "entity", ids["entity-op"], (person,))
    with pytest.raises(PersistenceIntegrityError, match="checkpoint link"):
        _plan(db, args["request"])
