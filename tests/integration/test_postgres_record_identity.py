"""Only admitted names, aliases and selected endpoints may be returned."""

from copy import deepcopy

import pytest

from dungeonmind.application.vnext import publish_native_text_source_evidence
from dungeonmind.application.vnext.admission import AlwaysAdmitPolicy
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    record_entity,
    record_identity,
)
from dungeonmind.infrastructure.postgres.record_assertion import RecordAssertionProjection
from tests.integration.conftest import TRUNCATE_SQL
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_graph_storage import _migration
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_entity import _read
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_object import _audience_creation, _projection
from tests.unit.test_vnext_cas_publication import SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _lab_descriptors, _literal
from tests.unit.test_vnext_native_source_admission import _request

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


def _find(db, rid, *labels, selected=(), allow=True, **scope):
    request = _projection(revision_id=rid, **scope)
    domain, profile = _lab_descriptors()
    return record_identity.read_record_identities(
        db,
        space_id=SPACE,
        revision_id=rid,
        name_predicate="lab:title",
        labels=frozenset(labels),
        entity_ids=frozenset(selected),
        authorize=lambda _, *args: (
            allow
            and args
            == (
                SPACE,
                rid,
                "lab:title",
                frozenset(selected),
                frozenset(labels),
            )
        ),
        project=lambda _: RecordAssertionProjection(
            request, domain, profile, AlwaysAdmitPolicy("lab.always")
        ),
        source_projection=lambda _, rows: [row[0] for row in rows],
    )


def test_exact_alias_or_name_and_index_reversal(isolated, monkeypatch):
    db = isolated
    with db.transaction() as conn:
        conn.execute(TRUNCATE_SQL)
    repo = PostgresNativeSourceEvidenceRepository(db)
    root = repo.publish_revision(genesis_command()).revision
    domain, profile = _lab_descriptors()
    source = publish_native_text_source_evidence(
        repository=repo,
        request=_request(space_id=SPACE, parent_revision_id=root.revision_id),
        domain_contract=domain,
        semantic_profile=profile,
    )
    proof = source.bindings[0].evidence_ref_id
    parent = source.published_revision_id
    payload = deepcopy(repo.get_revision(SPACE, parent).graph_payload)
    payload["entities"].append(dict(schema_version="dm_entity_v1", entity_id="ent:bob"))
    for key in ("alice", "bob"):
        payload["assertions"].append(
            _literal("title:" + key, "ent:" + key, key.title(), evidence_id=proof).model_dump(
                mode="json"
            )
        )
    for key in ("ent:Straße", "ent:isolated"):
        payload["entities"].append(dict(schema_version="dm_entity_v1", entity_id=key))
    edge = _literal("link", "ent:bob", "", evidence_id=proof).model_dump(mode="json")
    edge["predicate"] = "lab:reports_to"
    edge["value"] = {"kind": "entity_ref", "entity_id": "ent:Straße"}
    payload["assertions"].append(edge)
    payload["aliases"].append(
        dict(
            schema_version="dm_identity_alias_v1",
            alias_id="alias:ace",
            entity_id="ent:alice",
            alias_text="Ace",
            evidence_ref_ids=[proof],
            standing="established",
        )
    )
    rid = repo.publish_revision(
        genesis_command(
            payload=payload,
            parent_revision_id=parent,
            expected_parent_revision_id=parent,
            operation_ids=["op:labels"],
        )
    ).revision.revision_id
    expected = tuple(_read(db, rid, f"ent:{key}", full=True) for key in ("alice", "bob"))
    convert_fixture(db, repo.get_revision(SPACE, rid).revision)
    with db.transaction() as conn:
        migration = _migration(conn, monkeypatch, "0050_record_alias")
        migration["downgrade"]()
        migration["upgrade"]()
    calls = []

    def read(conn, pin, event, key, **options):
        calls.append(key)
        return record_entity._entity_facts(conn, pin, event, key, **options)

    monkeypatch.setattr(record_identity, "_entity_facts", read)
    with pytest.raises(PermissionError):
        _find(db, rid, "Ace", allow=False)
    assert _find(db, rid, "unrelated") == () and not calls
    assert _find(db, rid, "aCE") == expected[:1] and calls == ["ent:alice"]
    assert _find(db, rid, " BOB ") == expected[1:]
    assert _find(db, rid, "ent:BOB") == ()
    assert _find(db, rid, "ent:isolated", selected=("ent:isolated",)) == ()
    result = _find(db, rid, "ENT:STRASSE")
    assert calls[-1] == "ent:Straße"
    (unnamed,) = result
    assert unnamed.entity.entity_id == "ent:Straße"
    assert _find(db, rid, "ace", selected=("ent:bob",)) == expected


@pytest.mark.parametrize("private_source", [True, False])
def test_hidden_identity_match_is_not_disclosed(isolated, private_source):
    saved = _publish(isolated, _audience_creation(isolated, private_source))
    rid = saved.published_revision_id
    identifier = next(r.durable_id for r in saved.results if r.result_kind == "entity")
    assert _find(isolated, rid, "Scout", identifier, selected=(identifier,), audience=True) == ()
    visible = _find(isolated, rid, "SCOUT", audience=True, audience_labels=["lab:hidden"])
    assert len(visible) == 1 and visible[0].found
