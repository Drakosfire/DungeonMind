"""A confirmed relationship permits only scoped string reads at its verified child."""

from dataclasses import replace
from functools import partial

import pytest
from psycopg import Connection

from dungeonmind.application.vnext.admission import ExcludeByAssertionIdPolicy
from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.contracts.vnext.domain import LiteralValue
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import (
    PostgresNativeSourceEvidenceRepository,
    vnext_knowledge,
)
from dungeonmind.infrastructure.postgres.record_link_strings import read_admitted_link_strings
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_object import _projection
from tests.integration.test_postgres_record_relationship import relationship
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["admitted", "isolated", "relationship"]
pytestmark = pytest.mark.integration


@pytest.fixture
def labels(relationship):
    key, read, _ = relationship

    def allow(conn, selection, predicate, projection):
        assert (
            conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        )
        return selection == key and predicate == "lab:title" and projection.space_id == SPACE

    return partial(
        read_admitted_link_strings,
        *read.args,
        **(read.keywords | {"authorize": allow}),
        predicate="lab:title",
        source_projection=lambda space, sources: [a for a, _, _ in sources],
    )


def test_historical_labels_stay_bound_to_exact_link(relationship, admitted, labels, monkeypatch):
    db, _, make = admitted
    key, read, _ = relationship
    before = read()
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    result = labels()
    assert result.relationship == before
    assert result.source_values == ("Guide", "Scout")
    assert result.target_values == ()
    # A later name must never be substituted into the original receipt.
    later = make("later", before.child_revision_id, key.target_id)
    (item,) = later.contribution.items
    title = item.model_copy(update={"predicate": "lab:title", "value": LiteralValue(value="Later")})
    later = replace(later, contribution=later.contribution.model_copy(update={"items": [title]}))
    pin = later.prepare(db)
    later.dispatch(db, pin)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        labels(request=_projection(revision_id=before.child_revision_id))
    current = read()
    queries = []
    revision_reads = []
    execute = Connection.execute

    def capture(conn, query, *args, **kwargs):
        if "subject_entity_id" in str(query) and "start_at" in str(query):
            queries.append(args[0])
        if "e.target_revision_id=r.revision_id" in str(query):
            revision_reads.append(args[0][1])
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", capture)
    assert labels() == replace(result, relationship=current)
    assert revision_reads.count(before.child_revision_id) == 1
    assert revision_reads.count(current.current_revision_id) == 1
    (query,) = queries
    assert query["ids"] == sorted([key.source_id, key.target_id])
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT event_id FROM dungeonmind.knowledge_head_events "
            "WHERE space_id=%s AND target_revision_id=%s",
            (SPACE, before.child_revision_id),
        ).fetchone()
        assert query["event"] == row["event_id"]


def test_admission_separates_labels_from_edge(relationship, labels):
    key, _, person = relationship
    claims = person().assertions
    excluded = ExcludeByAssertionIdPolicy("lab.always", frozenset({claims[0].assertion_id}))
    assert labels(domain_policy=excluded).source_values == (claims[1].value.value,)
    assert (
        labels(
            domain_policy=ExcludeByAssertionIdPolicy("lab.always", frozenset({key.assertion_id}))
        )
        is None
    )
    assert labels(predicate="lab:other", authorize=lambda *_: True).source_values == ()
    with pytest.raises(PermissionError):
        labels(predicate="lab:other")
    with pytest.raises(PersistenceIntegrityError):
        labels(selection=replace(key, target_id=key.source_id), authorize=lambda *_: True)
    with pytest.raises(ValueError, match="assertion-local"):
        labels(domain_policy=object())


def test_hidden_or_withdrawn_source_cannot_supply_link_strings(labels, admitted):
    db, receipt, _ = admitted

    def hide(space, entries):
        return [a.model_copy(update={"status": "retracted"}) for a, _, _ in entries]

    assert labels(source_projection=hide) is None
    PostgresNativeSourceEvidenceRepository(db).withdraw_native_source(
        space_id=SPACE,
        source_artifact_id=receipt.source_artifact_id,
        source_revision_id=receipt.source_revision_id,
    )
    with pytest.raises(PermissionError):
        labels()
