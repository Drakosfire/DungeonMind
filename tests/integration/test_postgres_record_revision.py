"""Check bounded evidence readback against a separately published native snapshot."""

import pytest

from dungeonmind.application.vnext.native_source_admission import (
    plan_source_record_revision,
    publish_native_text_source_evidence,
)
from dungeonmind.domain.canonical import canonical_json
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import relational_history as history
from tests.integration.test_postgres_vnext_native_source_admission import _init, _repository
from tests.unit.test_vnext_native_source_admission import _request

pytestmark = pytest.mark.integration


def _stage_append(conn, step, plan):
    for evidence in plan.parts.evidence:
        conn.execute(
            """INSERT INTO pg_temp.dm_versions(kind, record_id, start_at, body)
               VALUES ('evidence', %s, %s, %s::jsonb)""",
            (evidence.evidence_ref_id, step, canonical_json(evidence.model_dump(mode="json"))),
        )


def test_two_record_steps_match_independent_snapshot_exports(pg):
    repo = _repository(pg)
    domain, profile, genesis = _init(repo)
    pins = dict(domain_contract=domain, semantic_profile=profile)
    space = genesis.space_id
    snapshot_id = genesis.published_revision_id
    with pg.database.transaction() as conn:
        history._create_tables(conn)
        parent = history._read_revision_header(conn, space, snapshot_id)
        snapshots = []
        for step in (1, 2):
            args = dict(space_id=space, admission_id=f"admit:{step}", body=f"source {step}")
            plan, child = plan_source_record_revision(
                parent=parent,
                request=_request(parent_revision_id=parent.revision_id, **args),
                **pins,
            )
            expected_id = child.revision_id
            _stage_append(conn, step, plan)
            history._verify_record_revision(conn, step, child, expected_id=expected_id)
            receipt = publish_native_text_source_evidence(
                repository=repo, request=_request(parent_revision_id=snapshot_id, **args), **pins
            )
            snapshot_id = receipt.published_revision_id
            assert expected_id != snapshot_id
            snapshots.append(repo.get_revision(space, snapshot_id).graph_payload)
            parent = child
        for step, payload in enumerate(snapshots, 1):
            assert canonical_json(history._export(conn, step)) == canonical_json(payload)


@pytest.mark.parametrize(
    "corruption",
    [
        "DELETE FROM pg_temp.dm_versions WHERE start_at=2",
        "UPDATE pg_temp.dm_versions SET body='{}' WHERE start_at=2",
        "UPDATE pg_temp.dm_versions SET position_override=1 WHERE start_at=2",
        "UPDATE pg_temp.dm_versions SET record_id='other' WHERE start_at=2",
        "INSERT INTO pg_temp.dm_versions(kind,record_id,start_at,body) "
        "VALUES ('aliases','x',2,'{}')",
        "UPDATE pg_temp.dm_versions SET end_at=2 WHERE start_at=1",
    ],
)
def test_readback_rejects_wrong_header_or_any_endpoint_drift(pg, corruption, monkeypatch):
    repo = _repository(pg)
    domain, profile, genesis = _init(repo)
    space = genesis.space_id
    with pg.database.transaction() as conn:
        history._create_tables(conn)
        parent = history._read_revision_header(conn, space, genesis.published_revision_id)
        for step in (1, 2):
            request = _request(
                space_id=space, parent_revision_id=parent.revision_id, admission_id=f"admit:{step}"
            )
            plan, child = plan_source_record_revision(
                parent=parent, request=request, domain_contract=domain, semantic_profile=profile
            )
            _stage_append(conn, step, plan)
            parent = child
        expected_id = child.revision_id
        with monkeypatch.context() as patch:
            patch.setattr(history, "_read_change", lambda *a, **k: pytest.fail("untrusted count"))
            forged = child.model_copy(update={"opened": 10**10})
            with pytest.raises(PersistenceIntegrityError, match="identity"):
                history._verify_record_revision(conn, 2, forged, expected_id=expected_id)
        conn.execute(corruption)
        with pytest.raises(PersistenceIntegrityError, match="change mismatch"):
            history._verify_record_revision(conn, 2, child, expected_id=expected_id)
