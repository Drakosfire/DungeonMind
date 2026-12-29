import json
from dataclasses import replace
from datetime import timedelta

from psycopg import Connection
import pytest

from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_append import _header
from dungeonmind.infrastructure.postgres.record_export import export_record_graph
from dungeonmind.infrastructure.postgres.record_head import _registered_header
from dungeonmind.infrastructure.postgres.record_import import (
    _export_import,
    _record_graph,
    _SnapshotGraphRows,
)
from dungeonmind.infrastructure.postgres.record_source_audit import audit_record_publication
from dungeonmind.infrastructure.postgres.record_vocabulary import (
    prepare_vocabulary,
    publish_vocabulary,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_only_storage import _migrate
from tests.unit.test_vnext_profile_transition import fixture
from tests.unit.test_vnext_record_vocabulary import example

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


def _raw(db, space, rid):
    with db.transaction() as conn:
        _, step = _registered_header(conn, space, rid)
        return _export_import(conn, space, step)


def test_owner_publication_and_recovery(isolated, monkeypatch):
    db = isolated
    args = example()
    request = args["request"]
    pins = dict(domain=args["domain"], profile=args["profile"])
    fixture(
        PostgresNativeSourceEvidenceRepository(db),
        current_override=args["profile"],
        payload=args["graph"],
    )
    convert_fixture(db, args["parent"])
    result = _migrate(db, "upgrade", "0055_record_vocabulary")
    assert result.returncode == 0, result.stderr
    space = request.space_id
    parent = request.parent_revision_id
    before = _raw(db, space, parent)
    plan = prepare_vocabulary(db, request=request, **pins)
    command = dict(request=request, intent=plan.intent, **pins)
    bad = request.model_copy(update={"publication_id": "other"})
    bad_plan = prepare_vocabulary(db, request=bad, **pins)
    with pytest.raises(PersistenceIntegrityError, match="unreviewed"):
        publish_vocabulary(db, request=bad, intent=plan.intent, **pins)
    with pytest.raises(PersistenceIntegrityError, match="immutable"), db.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_record_versions SET body=body WHERE record_id='a'"
        )

    from dungeonmind.infrastructure.postgres import record_vocabulary as owner

    dispatch = owner._commit_record_change

    def tamper(*args, replace_assertions, **kwargs):
        def alter(conn, change, step):
            kind, key, body = change.rows[0]
            altered = json.dumps({**json.loads(body), "unexpected": True})
            rows = ((kind, key, altered), *change.rows[1:])
            replace_assertions(conn, replace(change, rows=rows), step)
            # Force the database fence before the Python receipt verifier can run.
            conn.execute("SET CONSTRAINTS ALL IMMEDIATE")

        dispatch(*args, replace_assertions=alter, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(owner, "_commit_record_change", tamper)
        # Without a matching receipt, the deferred pair check refuses the change.
        with pytest.raises(PersistenceIntegrityError, match="query returned no rows"):
            publish_vocabulary(db, **command)
    assert _raw(db, space, parent) == before

    def interrupt(*args):
        raise RuntimeError("interrupted after head advance")

    with monkeypatch.context() as m:
        m.setattr(
            "dungeonmind.infrastructure.postgres.record_vocabulary._audit_vocabulary", interrupt
        )
        with pytest.raises(RuntimeError, match="interrupted"):
            publish_vocabulary(db, **command)
    assert _raw(db, space, parent) == before
    receipt = publish_vocabulary(db, **command)
    assert receipt == publish_vocabulary(db, **command)
    with pytest.raises(KnowledgeStaleParentRevisionError):
        publish_vocabulary(db, request=bad, intent=bad_plan.intent, **pins)
    child = receipt.published_revision_id

    def export(rid):
        return json.loads(export_record_graph(db, space_id=space, revision_id=rid))

    assert export(parent) == before
    transferred = []
    execute = Connection.execute

    def observe_import(conn, query, *args, **kwargs):
        cursor = execute(conn, query, *args, **kwargs)
        if "ORDER BY kind, position_override, record_id" not in str(query):
            return cursor
        rows = cursor.fetchall()
        transferred.append((len(rows), sum(row["body"] is not None for row in rows)))
        return iter(rows)

    with monkeypatch.context() as reads:
        reads.setattr(Connection, "execute", observe_import)
        changed = export(child)
        anchor, head = transferred
        parent_count = sum(map(len, before.values()))
        assert anchor == (parent_count, parent_count - len(plan.replacements))
        assert head == (len(plan.replacements), 0)
        transferred.clear()
        reads.setattr(_SnapshotGraphRows, "remember_anchor_closings", lambda *_: None)
        assert export(child) == changed
        assert transferred == [(parent_count, parent_count), head]
    rows = {a["assertion_id"]: a for a in changed["assertions"]}
    assert rows["a"]["value"]["term"] == "lab:clerk"
    assert rows["b"]["subject_entity_id"] == "ent:bob"
    with db.transaction() as conn:
        assert audit_record_publication(conn, space, request.publication_id, child) is False
    undo = plan.recovery(publication_id="undo", created_at=request.created_at + timedelta(hours=1))
    recovery = prepare_vocabulary(db, request=undo, **pins)
    restored = publish_vocabulary(db, request=undo, intent=recovery.intent, **pins)
    assert _raw(db, space, restored.published_revision_id) == before
    restored_graph = export(restored.published_revision_id)
    restored_assertions = {row["assertion_id"]: row for row in restored_graph["assertions"]}
    original_assertions = {row["assertion_id"]: row for row in before["assertions"]}
    for record_id in ("a", "b"):
        restored_row = restored_assertions[record_id]
        original_row = original_assertions[record_id]
        assert restored_row["value"] == original_row["value"]
        assert restored_row["predicate"] == original_row["predicate"]
        assert restored_row["subject_entity_id"] == original_row["subject_entity_id"]

    with db.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        rows = _SnapshotGraphRows(conn, space)
        for pin in (parent, child, restored.published_revision_id, child, parent, parent):
            revision, step = _header(conn, space, pin)
            assert _export_import(conn, space, step, rows=rows) == _export_import(conn, space, step)
            assert _record_graph(conn, revision, step, rows=rows) == _record_graph(
                conn, revision, step,
            )
    assert publish_vocabulary(db, **command) == receipt
    assert export(child) == changed
    assert export(parent) == before
    result = _migrate(db, "downgrade", "0054_record_only_storage")
    assert result.returncode == 0, result.stderr
    assert _raw(db, space, restored.published_revision_id) == before
