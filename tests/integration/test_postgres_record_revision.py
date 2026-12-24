"""Check bounded evidence readback against a separately published native snapshot."""

import pytest

from dungeonmind.application.vnext.native_source_admission import (
    plan_source_record_revision,
    publish_native_text_source_evidence,
)
from dungeonmind.application.vnext.record_publication import RecordPublicationIntent
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceiptV2
from dungeonmind.domain.canonical import canonical_json
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import relational_history as history
from tests.integration.test_postgres_vnext_native_source_admission import _init, _repository
from tests.unit.test_vnext_native_source_admission import _request
from tests.unit.test_vnext_record_publication import _receipt

pytestmark = pytest.mark.integration


def _verify(conn, step, intent, receipt, revision):
    intent.verify(
        receipt=receipt,
        revision=revision,
        read_change=lambda opening, closing: history._read_change(
            conn, step, opening=opening, closing=closing
        ),
    )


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
        conn.execute("""
            CREATE TEMP TABLE published (
                step bigint PRIMARY KEY, receipt jsonb NOT NULL, header jsonb NOT NULL
            ) ON COMMIT DROP
        """)
        snapshots = []
        intents = []
        for step in (1, 2):
            args = dict(space_id=space, admission_id=f"admit:{step}", body=f"source {step}")
            plan, child = plan_source_record_revision(
                parent=parent,
                request=_request(parent_revision_id=parent.revision_id, **args),
                **pins,
            )
            expected_id = child.revision_id
            intents.append(RecordPublicationIntent.from_plan(args["admission_id"], child))
            _stage_append(conn, step, plan)
            conn.execute(
                "INSERT INTO pg_temp.published VALUES (%s,%s::jsonb,%s::jsonb)",
                (
                    step,
                    _receipt(intents[-1], child).model_dump_json(),
                    child.model_dump_json(),
                ),
            )
            receipt = publish_native_text_source_evidence(
                repository=repo, request=_request(parent_revision_id=snapshot_id, **args), **pins
            )
            snapshot_id = receipt.published_revision_id
            assert expected_id != snapshot_id
            snapshots.append(repo.get_revision(space, snapshot_id).graph_payload)
            parent = child
        for step, payload in enumerate(snapshots, 1):
            row = conn.execute(
                "SELECT receipt, header FROM pg_temp.published WHERE step=%s", (step,)
            ).fetchone()
            _verify(
                conn,
                step,
                intents[step - 1],
                KnowledgePublicationReceiptV2.model_validate(row["receipt"]),
                RecordRevision.model_validate(row["header"]),
            )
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
        intent = RecordPublicationIntent.from_plan(request.admission_id, child)
        receipt = _receipt(intent, child)
        with monkeypatch.context() as patch:
            patch.setattr(history, "_read_change", lambda *a, **k: pytest.fail("untrusted count"))
            forged = child.model_copy(update={"opened": 10**10})
            with pytest.raises(PersistenceIntegrityError, match="header"):
                _verify(conn, 2, intent, receipt, forged)
        conn.execute(corruption)
        with pytest.raises(PersistenceIntegrityError, match="change mismatch"):
            _verify(conn, 2, intent, receipt, child)
