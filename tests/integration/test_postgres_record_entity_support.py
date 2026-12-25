"""Scoped complete-object reads include only authorized neighbors and source excerpts."""

from dataclasses import replace
from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy, ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.native_source_access import open_admitted_native_text
from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
from dungeonmind.infrastructure.postgres.record_entity import open_record_object_if_active
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_entity import _read
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_link_undo import edge
from tests.integration.test_postgres_record_object import _audience_creation, _projection
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "edge", "isolated"]
pytestmark = pytest.mark.integration


def _open(db, rid, entity, **scope):
    return partial(
        open_record_object_if_active,
        db,
        space_id=SPACE,
        revision_id=rid,
        entity_id=entity,
        authorize=lambda conn, space, rev, key: (space, rev, key) == (SPACE, rid, entity),
        project=lambda pin: RecordAssertionProjection(
            _projection(revision_id=rid, **scope),
            *_lab_descriptors(),
            AlwaysAdmitPolicy("lab.always"),
        ),
        source_projection=lambda _, rows: [row[0] for row in rows],
    )


def test_one_selected_neighborhood_at_exact_event(admitted, edge, monkeypatch):
    db, receipt, make = admitted
    _, source, read, undo = edge
    key = read.keywords["selection"]
    rid = read().child_revision_id
    _publish(db, make("other", rid))
    execute = Connection.execute
    queries = []

    def observe(conn, sql, *args, **kwargs):
        if "knowledge_record_versions" in str(sql):
            assert "start_at<=" in sql and "end_at>" in sql
            assert any(k in sql for k in ("record_id=", "subject_entity_id", "body->>'entity_id'"))
            if "%(ids)s" in sql:
                queries.append(args[0]["ids"])
        return execute(conn, sql, *args, **kwargs)

    ref = source.bindings[0].evidence_ref_id
    for entity, neighbor in [(key.source_id, key.target_id), (key.target_id, key.source_id)]:
        expected = _read(db, rid, entity, full=True)
        related = _read(db, rid, neighbor, full=True, complete=False)
        queries.clear()
        with monkeypatch.context() as guard:
            guard.setattr(Connection, "execute", observe)
            with _open(db, rid, entity)() as selected:
                assert selected.complete == expected
                assert len(selected.related) == 1
                actual = selected.related[0]
                # The batch shares provenance. Only work counters may differ.
                assert replace(actual, work=related.work) == related
                assert (
                    open_admitted_native_text(selected.support, ref).body_text == "Reports to Alice"
                )
                person = receipt.bindings[0].evidence_ref_id
                assert open_admitted_native_text(selected.support, person).status == "available"
                assert open_admitted_native_text(selected.support, "absent").status == "unavailable"
        assert queries == [[neighbor]]

    open_target = _open(db, rid, key.target_id)
    excluded = ExcludeByAssertionIdPolicy("lab.always", frozenset([key.assertion_id]))
    project = open_target.keywords["project"]
    with open_target(project=lambda pin: replace(project(pin), domain_policy=excluded)) as hidden:
        assert not hidden.related and hidden.support.parsed.get_evidence(ref) is None
        assert hidden.support.parsed.get_evidence(person) is None
    undo()
    with open_target() as withdrawn:
        assert withdrawn.complete == _read(db, rid, key.target_id, full=True)
        assert not withdrawn.related and withdrawn.support.parsed.get_evidence(ref) is None
        assert open_admitted_native_text(withdrawn.support, ref).status == "unavailable"


def test_no_access_and_missing(admitted):
    db, receipt, _ = admitted
    open_missing = _open(db, receipt.publication_receipt.published_revision_id, "absent")
    with open_missing() as missing:
        assert not missing.complete.found and not missing.related
        assert not missing.support.parsed.evidence_by_id
    with pytest.raises(PermissionError), open_missing(entity_id="unapproved"):
        pytest.fail("authorization skipped")


@pytest.mark.parametrize("labels", [[], ["lab:hidden"]])
def test_visibility_limits_membership(isolated, labels):
    saved = _publish(isolated, _audience_creation(isolated, True))
    entity = next(row.durable_id for row in saved.results if row.client_op_id == "entity-op")
    args = isolated, saved.published_revision_id, entity
    scope = dict(audience=True, audience_labels=labels)
    with _open(*args, **scope)() as selected:
        assert selected.complete == _read(*args, **scope, full=True)
        assert bool(selected.support.parsed.evidence_by_id) == bool(labels)


def test_compact_subject_excludes_incoming_evidence_without_expanding_neighbors(
    admitted, edge, monkeypatch
):
    from dungeonmind.infrastructure.postgres import record_entity

    db, person, _ = admitted
    _, source, read, undo = edge
    key = read.keywords["selection"]
    rid = read().child_revision_id
    ref = source.bindings[0].evidence_ref_id
    monkeypatch.setattr(
        record_entity, "_related_subjects", lambda *_: pytest.fail("expanded neighbors")
    )
    for entity in (key.source_id, key.target_id, "missing"):
        with _open(db, rid, entity)(expand_related=False) as selected:
            assert not selected.related
            assert selected.subject == _read(db, rid, entity, full=True, complete=False)
            assert selected.complete == _read(db, rid, entity, full=True)
            if entity == key.target_id:
                assert ref in {row.evidence_ref_id for row in selected.complete.evidence}
                assert ref not in {row.evidence_ref_id for row in selected.subject.evidence}
                assert (
                    selected.support.parsed.get_evidence(person.bindings[0].evidence_ref_id) is None
                )
    undo()
    with _open(db, rid, key.target_id)(expand_related=False) as selected:
        assert selected.support.parsed.get_evidence(ref) is None
        assert selected.subject == _read(db, rid, key.target_id, full=True, complete=False)
        assert selected.complete == _read(db, rid, key.target_id, full=True)
