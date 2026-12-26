"""One pinned assertion must match native evidence without exporting the graph."""

from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.errors import KnowledgeReadContextIntegrityError
from dungeonmind.application.vnext.evidence_reads import EvidenceReadService
from dungeonmind.application.vnext.native_source_access import (
    open_native_text_source_access_context,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_assertion import (
    RecordAssertionProjection,
    read_record_assertion_if_active,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_checkpoint_history import _person
from tests.integration.test_postgres_record_deletion_confirm import _fence
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_head import _retained, root
from tests.integration.test_postgres_record_object import _audience_creation, _projection
from tests.integration.test_postgres_vnext_deletion import Host
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "isolated", "root"]
pytestmark = pytest.mark.integration


def _read(db, rid, aid, **options):
    def permit(conn, space, revision, assertion):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return (space, revision, assertion) == (SPACE, rid, aid)

    return partial(
        read_record_assertion_if_active,
        db,
        space_id=SPACE,
        revision_id=rid,
        assertion_id=aid,
        authorize=permit,
        project=lambda pin: RecordAssertionProjection(
            _projection(revision_id=pin.revision_id, **options),
            *_lab_descriptors(),
            AlwaysAdmitPolicy("lab.always"),
        ),
        source_projection=lambda _, rows: [row[0] for row in rows],
    )


def _full(db, request, aid):
    domain, profile = _lab_descriptors()
    access = open_native_text_source_access_context(
        repository=PostgresNativeSourceEvidenceRepository(db),
        space_id=SPACE,
        revision_id=request.revision_id,
        domain_contract=domain,
    )
    context = KnowledgeReadContext(
        parsed=access.parsed,
        request=request,
        domain_contract=domain,
        semantic_profile=profile,
        domain_policy=AlwaysAdmitPolicy("lab.always"),
        source_reader=access.source_view,
    )
    return EvidenceReadService().get_assertion_evidence(context, aid)


def test_historical_pin_and_current_withdrawal(admitted, monkeypatch):
    db, receipt, make = admitted
    source = receipt.publication_receipt.published_revision_id
    person = _publish(db, make("person", source))
    ids = {r.client_op_id: r.durable_id for r in person.results}
    rid, aid = person.published_revision_id, ids["Scout"]
    _publish(db, make("link", rid, ids["entity-op"]))
    expected = _full(db, _projection(revision_id=rid), aid)
    assert expected.available and expected.anchors
    read = _read(db, rid, aid)
    execute = Connection.execute
    selected = []

    def observe(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            assert "record_id=" in sql and "start_at<=" in sql and "end_at>" in sql
            selected.append(args[0][1])
        return execute(conn, sql, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Connection, "execute", observe)
        assert read() == expected
    assert selected == [[aid], "entities", "evidence"]
    assert not _read(db, source, aid)().available
    assert not _read(db, rid, "absent")().available
    excluded = ExcludeByAssertionIdPolicy("lab.always", frozenset([aid]))
    project = read.keywords["project"]
    assert not read(project=lambda pin: replace(project(pin), domain_policy=excluded)).available
    with pytest.raises(PersistenceIntegrityError, match="projection mismatch"):
        read(project=lambda pin: replace(project(pin), request=_projection(revision_id=source)))
    with pytest.raises(PersistenceIntegrityError, match="projection mismatch"):
        _read(db, rid, aid, audience=True)()
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    hidden = read()
    assert not hidden.available and hidden.assertion is None and not hidden.anchors
    assert hidden == _full(db, _projection(revision_id=rid), aid)


@pytest.mark.parametrize("private_source", [True, False])
def test_audience_source_and_assertion_access(isolated, private_source):
    saved = _publish(isolated, _audience_creation(isolated, private_source))
    rid = saved.published_revision_id
    aid = next(r.durable_id for r in saved.results if r.client_op_id == "title")
    assert not _read(isolated, rid, aid, audience=True)().available
    options = dict(audience=True, audience_labels=["lab:hidden"])
    visible = _read(isolated, rid, aid, **options)()
    assert visible.available and visible == _full(
        isolated, _projection(revision_id=rid, **options), aid
    )


def test_only_an_authorized_retained_snapshot_delegates(isolated, root):
    read = _read(isolated, root.revision_id, "missing")
    with pytest.raises(PermissionError):
        read(authorize=lambda *_: 1)
    assert read() is None
    convert_fixture(isolated, root)
    assert not read().available
    with pytest.raises(PermissionError):
        read(assertion_id="other")
    with pytest.raises(KnowledgeReadContextIntegrityError, match="retained graph"):
        _read(isolated, "unknown", "missing")()


def test_retirement_blocks_even_a_surviving_claim_at_the_old_pin(admitted):
    db, _, _ = admitted
    _, person, ids = _person(admitted)
    host = Host(SimpleNamespace(database=db))
    previous = _read(db, person, ids["Guide"])
    assert previous().available
    assert _retained(db, person).revision_id == person
    saved = host.api.confirm(**_fence(host, "assertion", ids["Scout"]), confirmed=True)
    with pytest.raises(KnowledgeReadContextIntegrityError, match="retained graph"):
        previous()
    with pytest.raises(KnowledgeReadContextIntegrityError, match="retained graph"):
        _retained(db, person)
    child = saved["result_revision_id"]
    assert not _read(db, child, ids["Scout"])().available
    assert _read(db, child, ids["Guide"])().available
