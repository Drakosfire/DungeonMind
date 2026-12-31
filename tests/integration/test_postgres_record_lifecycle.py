import json
from datetime import timedelta

import pytest

from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_export import export_record_graph
from dungeonmind.infrastructure.postgres.record_vocabulary import (
    prepare_vocabulary,
    publish_vocabulary,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_only_storage import _migrate
from tests.integration.test_postgres_record_vocabulary import _raw
from tests.unit.test_vnext_profile_transition import fixture
from tests.unit.test_vnext_record_vocabulary import example

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


def test_reversible_lifecycle(isolated, monkeypatch):
    from dungeonmind.application.vnext.record_vocabulary import LifecycleEdit, VocabularyRequest
    from dungeonmind.domain.canonical import canonical_sha256

    db = isolated
    args = example(audience=True)
    req = args["request"]
    pins = dict(domain=args["domain"], profile=args["profile"])
    fixture(
        PostgresNativeSourceEvidenceRepository(db),
        current_override=args["profile"],
        payload=example()["graph"],
        audience=True,
    )
    convert_fixture(db, args["parent"])
    result = _migrate(db, "upgrade", "0056_record_lifecycle")
    assert result.returncode == 0, result.stderr
    space = req.space_id
    before = _raw(db, space, req.parent_revision_id)
    edits = tuple(
        LifecycleEdit(
            assertion_id=r["assertion_id"],
            before_sha256=canonical_sha256(r),
            replacement="retracted",
        )
        for r in sorted(before["assertions"], key=lambda r: r["assertion_id"])
        if r["assertion_id"] in {"a", "b"}
    )
    request = VocabularyRequest(
        **{**req.model_dump(), "schema_version": "dm_record_lifecycle_v1", "edits": edits}
    )
    plan = prepare_vocabulary(db, request=request, **pins)
    command = dict(request=request, intent=plan.intent, **pins)
    from dataclasses import replace

    from dungeonmind.domain.errors import PersistenceIntegrityError
    from dungeonmind.infrastructure.postgres import record_vocabulary as owner

    dispatch = owner._commit_record_change

    def invalid_successor(*args, plan_locked, **kwargs):
        def modified(conn, parent):
            change = plan_locked(conn, parent)
            kind, key, body = change.rows[0]
            data = json.loads(body)
            data["predicate"] = "lab:other"

            def force_pair_check(conn, receipt):
                conn.execute("SET CONSTRAINTS ALL IMMEDIATE")

            return replace(
                change,
                rows=((kind, key, json.dumps(data)), *change.rows[1:]),
                store_companion=force_pair_check,
            )

        dispatch(*args, plan_locked=modified, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(owner, "_commit_record_change", invalid_successor)
        with pytest.raises(PersistenceIntegrityError, match="invalid lifecycle successor"):
            publish_vocabulary(db, **command)
    assert _raw(db, space, req.parent_revision_id) == before
    receipt = publish_vocabulary(db, **command)
    assert publish_vocabulary(db, **command) == receipt
    changed = _raw(db, space, plan.revision.revision_id)
    assert (
        json.loads(export_record_graph(db, space_id=space, revision_id=req.parent_revision_id))
        == before
    )
    for row in changed["assertions"]:
        if row["assertion_id"] in {"a", "b"}:
            assert row["metadata"]["lifecycle"] == "retracted"
            row["metadata"]["lifecycle"] = "active"
    assert changed == before
    inverse = plan.recovery(
        publication_id="restore", created_at=req.created_at + timedelta(seconds=2)
    )
    recovery = prepare_vocabulary(db, request=inverse, **pins)
    publish_vocabulary(db, request=inverse, intent=recovery.intent, **pins)
    assert _raw(db, space, recovery.revision.revision_id) == before
    assert _migrate(db, "downgrade", "0055_record_vocabulary").returncode != 0
