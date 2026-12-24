"""Check retired links inside a rollback-only transaction on a synthetic database."""

from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from dungeonmind.contracts.vnext.deletion import DeletionRequest
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres.record_append import _header, _verify_transition
from dungeonmind.infrastructure.postgres.record_retirement import _graph_at
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_retirement import _plan
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _mark(conn, rid, digest):
    assert (
        conn.execute(
            """UPDATE dungeonmind.knowledge_revisions SET retired_payload_sha256=%s
           WHERE space_id=%s AND revision_id=%s""",
            (digest, SPACE, rid),
        ).rowcount
        == 1
    )


@pytest.mark.parametrize("kind", ["assertion", "entity"])
def test_retirement_audit_never_reconciles_deleted_facts(admitted, kind):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    command = make("person", source)
    intent = command.prepare(db)
    person = _publish(db, command)
    rid = person.published_revision_id
    ids = {item.client_op_id: item.durable_id for item in person.results}
    link = _publish(db, make("link", rid, ids["entity-op"]))
    host = Host(SimpleNamespace(database=db))
    target = ids["Scout" if kind == "assertion" else "entity-op"]
    plan = _plan(db, DeletionRequest.model_validate(host.request(kind, target)))
    residuals = dict(plan.residuals)
    assert set(residuals) == {rid, link.published_revision_id}
    with db.connect() as conn, conn.transaction(force_rollback=True):
        for collection, key, start in plan.versions:
            assert (
                conn.execute(
                    """DELETE FROM dungeonmind.knowledge_record_versions
                   WHERE space_id=%s AND kind=%s AND record_id=%s AND start_at=%s""",
                    (SPACE, collection, key, start),
                ).rowcount
                == 1
            )
        for child, digest in plan.residuals:
            _, step = _header(conn, SPACE, child)
            _mark(conn, child, digest)
            graph, record = _graph_at(conn, SPACE, step, child, residuals)
            assert record and canonical_sha256(graph) == digest
            with pytest.raises(PersistenceIntegrityError, match="retired record residual drift"):
                _graph_at(conn, SPACE, step, child, {child: "0" * 64})
            with pytest.raises(PersistenceIntegrityError, match="retired event drift"):
                _graph_at(conn, SPACE, step + 1, child, residuals)
            with pytest.raises(PersistenceIntegrityError, match="missing or inconsistent"):
                _header(conn, SPACE, child)
        with pytest.raises(PersistenceIntegrityError, match="missing or inconsistent"):
            _verify_transition(conn, intent)
    assert command.read(db, intent) == person


@pytest.mark.parametrize(
    ("damage", "error"),
    [
        ("receipt", "retired publication receipt drift"),
        ("result", "retired creation result drift"),
        ("allocation", "allocation drift"),
        ("extra", "unexpected retired creation endpoints"),
        ("missing", "missing retired creation result"),
    ],
)
def test_retired_creation_requires_proof_even_when_all_new_rows_are_gone(admitted, damage, error):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    person = _publish(db, make("person", source))
    rid = person.published_revision_id
    with db.connect() as conn, conn.transaction(force_rollback=True):
        _, step = _header(conn, SPACE, rid)
        assert (
            conn.execute(
                "DELETE FROM dungeonmind.knowledge_record_versions WHERE start_at=%s", (step,)
            ).rowcount
            == 3
        )
        digest = "1" * 64
        _mark(conn, rid, digest)
        if damage == "receipt":
            conn.execute(
                """UPDATE dungeonmind.knowledge_publication_receipts
                   SET record_fingerprint=repeat('0',64) WHERE published_revision_id=%s""",
                (rid,),
            )
        elif damage == "result":
            conn.execute(
                """UPDATE dungeonmind.knowledge_prospective_publication_results
                   SET record_fingerprint=repeat('0',64) WHERE published_revision_id=%s""",
                (rid,),
            )
        elif damage == "allocation":
            resealed = person.model_dump(mode="json")
            resealed["results"][0]["durable_id"] = "asrt:" + "a" * 32
            conn.execute(
                """UPDATE dungeonmind.knowledge_prospective_publication_results
                   SET result_bindings=%s, record_fingerprint=%s WHERE published_revision_id=%s""",
                (Jsonb(resealed["results"]), canonical_sha256(resealed), rid),
            )
        elif damage == "extra":
            conn.execute(
                """INSERT INTO dungeonmind.knowledge_record_versions
                   (space_id,space_key,kind,record_id,start_at,body)
                   SELECT space_id,space_key,'entities','ent:extra',%s,
                          '{"entity_id":"ent:extra","schema_version":"dm_entity_v1"}'
                   FROM dungeonmind.knowledge_record_versions LIMIT 1""",
                (step,),
            )
        else:
            conn.execute(
                """DELETE FROM dungeonmind.knowledge_prospective_publication_results
                   WHERE published_revision_id=%s""",
                (rid,),
            )
        with pytest.raises(PersistenceIntegrityError, match=error):
            _graph_at(conn, SPACE, step, rid, {rid: digest})


def test_source_introduction_cannot_be_a_retired_creation(admitted):
    db, receipt, _ = admitted
    rid = receipt.publication_receipt.published_revision_id
    with db.connect() as conn, conn.transaction(force_rollback=True):
        _, step = _header(conn, SPACE, rid)
        digest = "1" * 64
        _mark(conn, rid, digest)
        with pytest.raises(PersistenceIntegrityError, match="retired source introduction"):
            _graph_at(conn, SPACE, step, rid, {rid: digest})
