"""Proof storage remains discriminated across the storage transition."""

import runpy
import subprocess
import sys
from pathlib import Path

import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

from dungeonmind.application.vnext.native_source_admission import (
    plan_source_record_revision,
    publish_native_text_source_evidence,
)
from dungeonmind.domain.canonical import canonical_sha256
from tests.integration.conftest import RECOVERY_SCHEMA
from tests.integration.test_postgres_vnext_native_source_admission import _init, _repository
from tests.unit.test_vnext_native_source_admission import _request

pytestmark = pytest.mark.integration


def _plan(pg):
    repo = _repository(pg)
    domain, profile, initial = _init(repo)
    parent = repo.get_revision(initial.space_id, initial.published_revision_id)
    request = _request(space_id=initial.space_id, parent_revision_id=initial.published_revision_id)
    pins = dict(request=request, domain_contract=domain, semantic_profile=profile)
    plan, revision = plan_source_record_revision(parent=parent.revision, **pins)
    return repo, pins, plan, revision


def _header(conn, revision):
    doc = revision.model_dump(mode="json")
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_revisions
           (space_id, revision_id, parent_revision_id, created_at, graph_schema,
            schema_version, record_fingerprint, revision_payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            revision.space_id,
            revision.revision_id,
            revision.parent_revision_id,
            revision.created_at,
            revision.graph_schema,
            revision.schema_version,
            canonical_sha256(doc),
            Jsonb(doc),
        ),
    )


def _receipt(conn, plan, child):
    receipt = dict(
        schema_version="dm_knowledge_publication_receipt_v2",
        space_id=child.space_id,
        publication_id=plan.request.admission_id,
        command_sha256=child.command_sha256,
        expected_parent_revision_id=child.parent_revision_id,
        published_revision_id=child.revision_id,
        header_sha256=canonical_sha256(child.model_dump(mode="json")),
        change_sha256=child.change_sha256,
        status="published",
    )
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_publication_receipts
            (schema_version,space_id,publication_id,command_sha256,expected_parent_revision_id,
             published_revision_id,header_sha256,change_sha256,status,record_fingerprint,
             revision_schema) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (*receipt.values(), canonical_sha256(receipt), child.schema_version),
    )
    return receipt


def _admission(conn, plan, receipt):
    artifact = plan.parts.artifact
    revision = plan.parts.revision
    (proof,) = plan.parts.span_proofs
    payload = dict(
        schema_version="dm_native_source_admission_receipt_v2",
        publication_receipt=receipt,
        source_authority_epoch=1,
        source_artifact_id=artifact.source_artifact_id,
        source_revision_id=revision.source_revision_id,
        origin=None,
        bindings=[
            dict(
                client_ref=plan.request.spans[0].client_ref,
                span_id=proof.span_id,
                evidence_ref_id=proof.evidence_ref_id,
            )
        ],
    )
    conn.execute(
        """INSERT INTO dungeonmind.knowledge_native_source_admissions
           (space_id,admission_id,schema_version,command_sha256,source_authority_epoch,
            source_artifact_id,source_revision_id,published_revision_id,source_artifact,
            source_revision,body_bytes,span_proofs,receipt_payload,record_fingerprint,
            publication_schema) VALUES (%s,%s,%s,%s,1,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            plan.request.space_id,
            plan.request.admission_id,
            payload["schema_version"],
            receipt["command_sha256"],
            artifact.source_artifact_id,
            revision.source_revision_id,
            receipt["published_revision_id"],
            Jsonb(artifact.model_dump(mode="json")),
            Jsonb(revision.model_dump(mode="json")),
            plan.parts.body_bytes,
            Jsonb([proof.model_dump(mode="json")]),
            Jsonb(payload),
            canonical_sha256(payload),
            receipt["schema_version"],
        ),
    )


def test_record_proofs_cannot_activate_or_cross_formats(pg, monkeypatch):
    _, _, plan, child = _plan(pg)
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        from tests.integration.test_postgres_graph_storage import _migration

        transition = _migration(conn, monkeypatch, "0051_record_storage")
        transition["downgrade"]()
        with pytest.raises(errors.CheckViolation) as blocked, conn.transaction():
            _header(conn, child)
        assert blocked.value.diag.constraint_name == "native_record_activation_pending"
        # Only the disposable fixture owner, inside a rollback-only transaction.
        transition["upgrade"]()
        _header(conn, child)
        rec = _receipt(conn, plan, child)
        _admission(conn, plan, rec)
        for assignment in (
            "graph_payload='{}'",
            "graph_payload_sha256='fake'",
            "revision_payload=revision_payload-'change_sha256'",
            "revision_payload=revision_payload-'schema_version'",
            "record_fingerprint=repeat('0',64)",
            "parent_revision_id=NULL",
            "parent_revision_id=revision_id",
            "schema_version='unknown'",
        ):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute(
                    "UPDATE dungeonmind.knowledge_revisions SET "
                    + assignment
                    + " WHERE revision_id=%s",
                    (child.revision_id,),
                )
        for assignment in (
            "graph_payload_sha256='fake'",
            "header_sha256=NULL",
            "change_sha256=NULL",
            "header_sha256=repeat('f',64)",
            "change_sha256='bad'",
            "expected_parent_revision_id=NULL",
            "expected_parent_revision_id=published_revision_id",
            "revision_schema='dm_knowledge_revision_v1'",
        ):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute("UPDATE dungeonmind.knowledge_publication_receipts SET " + assignment)
        for assignment in (
            "source_authority_epoch=2",
            "receipt_payload=receipt_payload-'origin'",
            "publication_schema='dm_knowledge_publication_receipt_v1'",
        ):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute(
                    "UPDATE dungeonmind.knowledge_native_source_admissions SET " + assignment
                )
        # An otherwise legal v1 receipt cannot refer to a record child.
        with pytest.raises(errors.ForeignKeyViolation) as mixed, conn.transaction():
            conn.execute(
                """
                INSERT INTO dungeonmind.knowledge_publication_receipts
                    (schema_version,space_id,publication_id,command_sha256,
                     published_revision_id,graph_payload_sha256,status,record_fingerprint)
                VALUES ('dm_knowledge_publication_receipt_v1',%s,'other','command',
                        %s,'snapshot','published','stamp')
            """,
                (child.space_id, child.revision_id),
            )
        assert mixed.value.diag.constraint_name == "native_receipt_revision_format"

        # Execute the migration's real DDL inside this transaction. An external
        # Alembic session would only see the original v1 state after rollback.
        path = Path(__file__).parents[2] / "migrations" / "versions" / "0032_record_proofs.py"
        migration = runpy.run_path(str(path))
        monkeypatch.setattr(migration["op"], "execute", conn.execute)
        with (
            pytest.raises(errors.RaiseException, match="cannot downgrade persisted"),
            conn.transaction(),
        ):
            migration["downgrade"]()


def test_snapshot_proofs_survive_downgrade_and_upgrade(pg):
    repo, pins, _, child = _plan(pg)
    receipt = publish_native_text_source_evidence(repository=repo, **pins)
    with pg.database.connect() as conn, conn.transaction(force_rollback=True):
        # A checkpoint without its matching storage registration must fail
        # when the deferred per-World foreign key is checked.
        with pytest.raises(errors.ForeignKeyViolation) as mismatch, conn.transaction():
            conn.execute("UPDATE dungeonmind.knowledge_revisions SET graph_payload=NULL")
            conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        assert mismatch.value.diag.constraint_name == "native_revision_storage"
        for assignment in (
            "graph_payload_sha256=NULL",
            "schema_version='forged'",
        ):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute("UPDATE dungeonmind.knowledge_revisions SET " + assignment)
        for assignment in ("header_sha256=repeat('a',64)", "graph_payload_sha256=NULL"):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute("UPDATE dungeonmind.knowledge_publication_receipts SET " + assignment)
        with pytest.raises(errors.ForeignKeyViolation) as crossed, conn.transaction():
            conn.execute(
                "UPDATE dungeonmind.knowledge_native_source_admissions "
                "SET published_revision_id=%s",
                (child.parent_revision_id,),
            )
        assert crossed.value.diag.constraint_name == "native_admission_publication_format"
    for operation in (("downgrade", "0031_native_record_versions"), ("upgrade", RECOVERY_SCHEMA)):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", *operation],
            cwd=Path(__file__).parents[2],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert publish_native_text_source_evidence(repository=repo, **pins) == receipt
