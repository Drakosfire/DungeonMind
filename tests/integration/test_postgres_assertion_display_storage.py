"""Exercise the projection table through real record publication and replacement."""

from datetime import timedelta

import pytest
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.record_vocabulary import LifecycleEdit, VocabularyRequest
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_vocabulary import (
    prepare_vocabulary,
    publish_vocabulary,
)
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_only_storage import _migrate
from tests.integration.test_postgres_record_vocabulary import _raw
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_profile_transition import fixture
from tests.unit.test_vnext_record_vocabulary import example

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration

_SCHEMA = "0057_record_display_projection"
_PREVIOUS = "0056_record_lifecycle"


def _change_schema(db, action, revision):
    result = _migrate(db, action, revision)
    assert result.returncode == 0, result.stderr


def _stored(db):
    with db.transaction() as conn:
        return conn.execute(
            """
            SELECT p.record_id, p.start_at, v.end_at, p.projection_version,
                   p.projection, p.literal_text
              FROM dungeonmind.knowledge_assertion_display_versions p
              JOIN dungeonmind.knowledge_record_versions v
                USING (space_id, kind, record_id, start_at)
             WHERE p.space_id=%s
             ORDER BY p.record_id, p.start_at
            """,
            (SPACE,),
        ).fetchall()


def test_new_display_projections_follow_record_publication_and_cleanup(admitted):
    db, source, make = admitted
    initial = source.publication_receipt.published_revision_id
    _change_schema(db, "upgrade", _SCHEMA)
    assert _stored(db) == []

    child = _publish(db, make("with-display-projection", initial)).published_revision_id
    canonical = _raw(db, SPACE, child)
    assertions = {row["assertion_id"]: row for row in canonical["assertions"]}
    saved = _stored(db)
    assert len(saved) == 2
    assert {row["literal_text"] for row in saved} == {"Scout", "Guide"}
    for row in saved:
        fact = row["projection"]
        assert row["projection_version"] == 1 and row["end_at"] is None
        assertion = assertions[row["record_id"]]
        assert fact["schema_version"] == assertion["schema_version"]
        assert fact["subject_entity_id"] == assertion["subject_entity_id"]
        assert fact["predicate"] == assertion["predicate"]
        assert fact["value"] == {"kind": "literal"}
        assert row["literal_text"] == assertion["value"]["value"]
        assert fact["metadata"]["evidence_ref_ids"] == assertion["metadata"]["evidence_ref_ids"]

    class RollbackFixture(Exception):
        pass

    with pytest.raises(RollbackFixture), db.transaction() as conn:
        conn.execute(
            """DELETE FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND kind='assertions' AND record_id=%s AND start_at=%s""",
            (SPACE, saved[0]["record_id"], saved[0]["start_at"]),
        )
        remaining = conn.execute(
            """SELECT count(*) AS count FROM dungeonmind.knowledge_assertion_display_versions
               WHERE space_id=%s""",
            (SPACE,),
        ).fetchone()
        assert remaining["count"] == 1
        raise RollbackFixture
    assert _stored(db) == saved

    _change_schema(db, "downgrade", _PREVIOUS)
    assert _raw(db, SPACE, child) == canonical
    _change_schema(db, "upgrade", _SCHEMA)
    assert _stored(db) == []
    assert _raw(db, SPACE, child) == canonical
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    _change_schema(db, "downgrade", "0053_direct_record_retirement")


def test_projection_retains_only_display_and_admission_fields(isolated):
    _change_schema(isolated, "upgrade", _SCHEMA)
    with isolated.transaction() as conn:
        assertion = {
            "schema_version": "dm_assertion_v2",
            "subject_entity_id": "ent:one",
            "predicate": "lab:fact",
            "value": {"kind": "literal", "value": {"unneeded": [1, 2, 3]}},
            "metadata": {
                "scope": [{"axis": "lab:scope", "value": "lab:section"}],
                "visibility": {"kind": "labels_all", "labels": ["lab:hidden"]},
                "claim_mode": "lab:fact",
                "lifecycle": "active",
                "evidence_ref_ids": ["ev:1", "ev:2"],
                "domain_metadata": [
                    {"schema": "lab:detail", "payload": {"unneeded": [1, 2, 3]}},
                    {"schema": "dungeonmind.support:independent_evidence_v1",
                     "payload": [["ev:1"], ["ev:2"]]},
                ],
                "temporal_scope": {"kind": "domain_ref", "schema": "lab:time", "payload": "unused"},
            },
        }
        value = conn.execute(
            "SELECT dungeonmind.build_assertion_display_projection_v1(%s) AS fact",
            (Jsonb(assertion),),
        ).fetchone()["fact"]
    assert value == {
        **assertion,
        "value": {"kind": "literal"},
        "metadata": {
            **assertion["metadata"],
            "domain_metadata": [
                {"schema": "lab:detail"},
                assertion["metadata"]["domain_metadata"][1],
            ],
            "temporal_scope": {"kind": "domain_ref", "schema": "lab:time"},
        },
    }
    _change_schema(isolated, "downgrade", "0053_direct_record_retirement")


def test_replacement_keeps_each_projection_bound_to_its_interval(isolated):
    args = example(audience=True)
    request = args["request"]
    pins = dict(domain=args["domain"], profile=args["profile"])
    fixture(
        PostgresNativeSourceEvidenceRepository(isolated),
        current_override=args["profile"],
        payload=example()["graph"],
        audience=True,
    )
    convert_fixture(isolated, args["parent"])
    _change_schema(isolated, "upgrade", _SCHEMA)
    before = _raw(isolated, SPACE, request.parent_revision_id)
    edits = [
        LifecycleEdit(
            assertion_id=row["assertion_id"],
            before_sha256=canonical_sha256(row),
            replacement="retracted",
        )
        for row in before["assertions"]
        if row["assertion_id"] == "a"
    ]
    update = VocabularyRequest.model_validate({
        **request.model_dump(), "schema_version": "dm_record_lifecycle_v1", "edits": edits,
    })
    plan = prepare_vocabulary(isolated, request=update, **pins)
    first = publish_vocabulary(isolated, request=update, intent=plan.intent, **pins)
    assert publish_vocabulary(isolated, request=update, intent=plan.intent, **pins) == first
    retracted, = _stored(isolated)
    assert retracted["projection"]["metadata"]["lifecycle"] == "retracted"

    inverse = plan.recovery(
        publication_id="restore", created_at=request.created_at + timedelta(seconds=2),
    )
    recovery = prepare_vocabulary(isolated, request=inverse, **pins)
    publish_vocabulary(isolated, request=inverse, intent=recovery.intent, **pins)
    closed, current = _stored(isolated)
    assert closed == {**retracted, "end_at": current["start_at"]}
    assert current["record_id"] == closed["record_id"]
    assert current["end_at"] is None and current["projection"]["metadata"]["lifecycle"] == "active"
    assert _raw(isolated, SPACE, recovery.revision.revision_id) == before
