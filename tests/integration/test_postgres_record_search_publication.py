"""Resolve only displayed, admitted publication bindings in the pinned read."""

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.native_source_admission import (
    publish_native_text_source_evidence,
)
from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.domain.errors import PersistenceIntegrityError, PersistenceUnavailableError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_search_display import _open
from tests.integration.test_postgres_vnext_prospective_publication import _publish as _legacy
from tests.unit.test_vnext_cas_publication import SPACE, _parsed_parent, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors, _meta
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_prospective_publication import _assertion, _contribution, _entity

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


@pytest.fixture
def converted(isolated):
    db = isolated
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    domain, profile = _lab_descriptors()
    pins = dict(domain_contract=domain, semantic_profile=profile)
    repo = PostgresNativeSourceEvidenceRepository(db)
    parent = repo.publish_revision(genesis_command()).revision
    source = publish_native_text_source_evidence(
        repository=repo,
        request=_request(space_id=SPACE, parent_revision_id=parent.revision_id),
        **pins,
    )
    claim = _assertion(predicate="lab:title", value=LiteralValue(value="Scout")).model_copy(
        update={"metadata": _meta(source.bindings[0].evidence_ref_id)}
    )
    saved = _legacy(repo, _parsed_parent(repo), _contribution([_entity(), claim]), "pub:test")
    result = saved.prospective_result
    convert_fixture(db, repo.get_revision(SPACE, result.published_revision_id).revision)
    return db, result


def _verify(db, result, monkeypatch):
    rid = result.published_revision_id
    read = _open(db, rid, "Scout", ())
    execute = Connection.execute
    revision_reads = []

    def observe(conn, sql, *args, **kwargs):
        if "e.target_revision_id=r.revision_id" in str(sql):
            revision_reads.append(args[0][1])
        if "knowledge_record_versions" in str(sql):
            assert (
                "record_id=" in sql
                or "record_search_keys" in sql
                or "%(ids)s" in sql
                or "start_at=%s LIMIT" in sql
            )
        return execute(conn, sql, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", observe)
    with read() as selected:
        claim = selected.matches.hits[0].admitted_match_assertions[0]
        verify = selected.publication_revision
        revision_reads.clear()
        assert verify(result.publication_id, claim.assertion_id) == rid
        assert revision_reads == [rid]
        assert verify("missing", claim.assertion_id) is None
        with pytest.raises(PermissionError):
            verify(result.publication_id, "other")
    with pytest.raises(PersistenceUnavailableError):
        verify(result.publication_id, claim.assertion_id)
    with read(select_display=lambda _: ()) as empty, pytest.raises(PermissionError):
        empty.publication_revision(result.publication_id, claim.assertion_id)


def test_legacy_witness(converted, monkeypatch):
    _verify(*converted, monkeypatch)


def test_native_witness(admitted, monkeypatch):
    db, source, make = admitted
    saved = _publish(db, make("pub:test", source.publication_receipt.published_revision_id))
    _publish(db, make("later", saved.published_revision_id))
    _verify(db, saved, monkeypatch)


@pytest.mark.parametrize("field", ["record_fingerprint", "conversion_sha256"])
def test_changed_proof_refuses_attribution(converted, field):
    db, result = converted
    with db.transaction() as conn:
        conn.execute(
            f"""UPDATE dungeonmind.knowledge_prospective_publication_results
                         SET {field}=%s WHERE space_id=%s""",
            ("0" * 64, SPACE),
        )
    with _open(db, result.published_revision_id, "Scout", ())() as selected:
        claim = selected.matches.hits[0].admitted_match_assertions[0]
        with pytest.raises(PersistenceIntegrityError):
            selected.publication_revision(result.publication_id, claim.assertion_id)


def test_publication_must_bind_the_requested_witness_at_the_pin(admitted):
    db, source, make = admitted
    first = _publish(db, make("first", source.publication_receipt.published_revision_id))
    second = _publish(db, make("second", first.published_revision_id))
    witness = next(row.durable_id for row in first.results if row.client_op_id == "Scout")
    with (
        _open(db, first.published_revision_id, "Scout", ())() as earlier,
        pytest.raises(PersistenceIntegrityError, match="after selected revision"),
    ):
        earlier.publication_revision("second", witness)
    with _open(db, second.published_revision_id, "Scout", ())() as later:
        assert later.publication_revision("second", witness) is None
        assert later.publication_revision("first", witness) == first.published_revision_id


def test_converted_witness_body_drift_even_at_same_id(converted, monkeypatch):
    from dungeonmind.infrastructure.postgres import record_search_publication as adapter

    db, result = converted
    witness = next(row.durable_id for row in result.results if row.result_kind == "assertion")
    # The database prevents in-place changes. Simulate drift at the row
    # decoding boundary without touching that constraint.
    original = adapter._result_bodies

    def drift(*args):
        bodies = original(*args)
        bodies["assertion", witness]["value"]["value"] = "Scout changed"
        return bodies

    monkeypatch.setattr(adapter, "_result_bodies", drift)
    with (
        _open(db, result.published_revision_id, "Scout", ())() as read,
        pytest.raises(PersistenceIntegrityError, match="conversion proof mismatch"),
    ):
        read.publication_revision(result.publication_id, witness)
