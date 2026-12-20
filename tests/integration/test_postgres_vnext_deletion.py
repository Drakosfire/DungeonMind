"""End-to-end deletion proofs. All rows are created by the disposable pg fixture."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import pytest
from pydantic import ValidationError
from pypdf import PdfWriter

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.contracts.vnext.deletion import DeletionScope
from dungeonmind.contracts.vnext.pdf_region import NativePdfSourceAdmissionV1
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres._revision_verification_cache import (
    VerifiedKnowledgeRevisionCache,
)
from dungeonmind.infrastructure.postgres.selective_read_projection import (
    publish_selective_read_projection,
)
from dungeonmind.infrastructure.postgres.vnext_deletion import PostgresDeletionAuthority
from dungeonmind.infrastructure.postgres.vnext_knowledge import PostgresKnowledgeRevisionRepository
from tests.integration.test_postgres_vnext_native_source_evidence_extension import snapshot
from tests.integration.test_postgres_vnext_space_provisioning import _create
from tests.unit.test_vnext_cas_publication import NOW, SPACE, genesis_command
from tests.unit.test_vnext_governed_materialization import _literal
from tests.unit.test_vnext_native_source_publication import exercise_success, publish, request_for

pytestmark = pytest.mark.integration


class Host:
    """Trusted locked binding is deliberately separate from untrusted calls."""

    def __init__(self, pg, space=SPACE):
        self.database = pg.database
        self.scope = dict(
            actor_subject="account:alice",
            owner_subject="account:alice",
            managed_world_id="managed:one",
            space_id=space,
            binding_version=1,
            catalog_revision=8,
            inventory_sha256="a" * 64,
            exclusive=True,
            mode="active",
        )
        self.api = PostgresDeletionAuthority(pg.database, guard=self.guard)

    @contextmanager
    def guard(self, intent, action):
        yield DeletionScope(**self.scope)

    def request(self, kind="world", target=None):
        space = self.scope["space_id"]
        head = PostgresKnowledgeRevisionRepository(self.database).get_head(space)
        return dict(
            owner_subject="account:alice",
            managed_world_id="managed:one",
            space_id=space,
            binding_version=1,
            catalog_revision=8,
            inventory_sha256="a" * 64,
            operation_id=str(uuid4()),
            expected_revision_id=head.head_revision_id,
            target_kind=kind,
            target_id=target or space,
        )

    def fence(self, preview):
        req, digest = preview["request"], preview["preview_sha256"]
        purge_id = f"purge:{canonical_sha256(preview)}"
        self.scope.update(
            fenced_request_sha256=canonical_sha256(req),
            confirmed_preview_sha256=digest,
            confirmed_purge_id=purge_id,
        )
        return dict(request=req, preview_sha256=digest, purge_id=purge_id)


def _graph(pg):
    repo = PostgresKnowledgeRevisionRepository(
        pg.database, verification_cache=VerifiedKnowledgeRevisionCache(max_bytes=500_000)
    )
    command = genesis_command()
    g = command.graph_payload
    g["entities"].append({"schema_version": "dm_entity_v1", "entity_id": "ent:bob"})
    g["aliases"].append(
        dict(
            schema_version="dm_identity_alias_v1",
            alias_id="alias:ace",
            entity_id="ent:alice",
            alias_text="Ace",
            evidence_ref_ids=["ev:lab"],
            standing="established",
        )
    )
    g["assertions"].append(_literal("name:bob", "ent:bob", "Bob").model_dump(mode="json"))
    for i, (a, b) in enumerate((("bob", "alice"), ("alice", "bob"), ("alice", "alice"))):
        edge = _literal(f"edge:{i}", f"ent:{a}", "").model_dump(mode="json")
        edge["value"] = {"kind": "entity_ref", "entity_id": f"ent:{b}"}
        g["assertions"].append(edge)
    child = repo.publish_revision(command)
    return repo, child.revision.revision_id


def test_entity_closure_history_and_exact_cache_fence(pg):
    repo, first = _graph(pg)
    old = repo.get_revision(SPACE, first)
    second = repo.publish_revision(
        genesis_command(
            payload=old.graph_payload,
            operation_ids=["step:2"],
            parent_revision_id=first,
            expected_parent_revision_id=first,
        )
    ).revision.revision_id
    publish_selective_read_projection(pg.database, space_id=SPACE, revision_id=second)
    other = repo.publish_revision(genesis_command().model_copy(update={"space_id": "space:other"}))
    host = Host(pg)
    before = snapshot(pg)
    preview = host.api.preview(request=host.request("entity", "ent:alice"))
    assert snapshot(pg) == before
    assert preview["counts"] | {"affected_rows": 0} == dict(
        entities=1,
        assertions=4,
        aliases=1,
        evidence=0,
        revisions=2,
        native_sources=0,
        pdf_sources=0,
        pdf_bytes=0,
        affected_rows=0,
        receipts=0,
        publications=0,
    )
    assert preview["protected_shared"]["evidence"] == 1
    args = host.fence(preview)
    receipt = host.api.confirm(**args, confirmed=True)
    assert host.api.confirm(**args, confirmed=True) == receipt
    current = receipt["result_revision_id"]
    graph = repo.get_revision(SPACE, current).graph_payload
    assert [r["entity_id"] for r in graph["entities"]] == ["ent:bob"]
    assert [r["assertion_id"] for r in graph["assertions"]] == ["name:bob"]
    assert not graph["aliases"] and graph["evidence"] == old.graph_payload["evidence"]
    assert repo.get_revision("space:other", other.revision.revision_id) == other
    for pin in (first, second):
        assert repo.get_revision(SPACE, pin) is None
        assert repo.get_revision_for_native_read(SPACE, pin) == (None, None)
    assert repo.get_native_read_artifact(old) is None
    with pg.database.transaction() as conn:
        assert not conn.execute("SELECT 1 FROM dungeonmind.selective_read_activations").fetchone()
        rows = conn.execute(
            "SELECT graph_payload FROM dungeonmind.knowledge_revisions WHERE space_id=%s", (SPACE,)
        ).fetchall()
        assert all(r["graph_payload"] == graph for r in rows)
    with pytest.raises(PersistenceIntegrityError, match="deleted graph identity"):
        repo.publish_revision(
            genesis_command(
                payload=old.graph_payload,
                parent_revision_id=current,
                expected_parent_revision_id=current,
                operation_ids=["resurrect"],
            )
        )
    # A second deletion must scrub the previous residuals too.
    second_args = host.fence(host.api.preview(request=host.request("entity", "ent:bob")))
    host.api.confirm(**second_args, confirmed=True)
    with pg.database.transaction() as conn:
        assert not conn.execute(
            "SELECT 1 FROM dungeonmind.knowledge_revisions "
            "WHERE space_id=%s AND graph_payload::text LIKE '%%ent:bob%%'",
            (SPACE,),
        ).fetchone()


@pytest.mark.parametrize("link", ["alias", "edge:0", "edge:1", "edge:2"])
def test_delayed_references_cannot_resurrect_deleted_entity(pg, link):
    repo, first = _graph(pg)
    original = repo.get_revision(SPACE, first).graph_payload
    host = Host(pg)
    preview = host.api.preview(request=host.request("entity", "ent:alice"))
    rid = host.api.confirm(**host.fence(preview), confirmed=True)["result_revision_id"]
    graph = repo.get_revision(SPACE, rid).graph_payload
    if link == "alias":
        graph["aliases"] = original["aliases"]
    else:
        graph["assertions"].append(
            next(a for a in original["assertions"] if a["assertion_id"] == link)
        )
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="deleted graph identity"):
        repo.publish_revision(
            genesis_command(
                payload=graph,
                parent_revision_id=rid,
                expected_parent_revision_id=rid,
                operation_ids=["delayed"],
            )
        )
    assert snapshot(pg) == before


def test_relationship_removal_preserves_both_endpoints(pg):
    repo, first = _graph(pg)
    host = Host(pg)
    preview = host.api.preview(request=host.request("assertion", "edge:0"))
    args = host.fence(preview)
    before = repo.get_revision(SPACE, first).graph_payload
    receipt = host.api.confirm(**args, confirmed=True)
    after = repo.get_revision(SPACE, receipt["result_revision_id"]).graph_payload
    before["assertions"] = [a for a in before["assertions"] if a["assertion_id"] != "edge:0"]
    assert after == before
    assert receipt["counts"]["assertions"] == 1
    assert receipt["counts"]["entities"] == 0


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"actor_subject": "account:other"}, "unavailable"),
        ({"owner_subject": "account:other"}, "unavailable"),
        ({"managed_world_id": "world:other"}, "unavailable"),
        ({"space_id": "space:other"}, "unavailable"),
        ({"exclusive": False}, "shared_or_busy"),
        ({"binding_version": 2}, "stale_binding"),
        ({"catalog_revision": 9}, "stale_binding"),
        ({"inventory_sha256": "b" * 64}, "stale_binding"),
    ],
)
def test_binding_on_every_path(pg, change, reason):
    _graph(pg)
    host = Host(pg)
    request = host.request()
    args = host.fence(host.api.preview(request=request))
    before = snapshot(pg)
    host.scope.update(change)
    with pytest.raises(DeletionRefused, match=reason):
        host.api.preview(request=request)
    with pytest.raises(DeletionRefused, match=reason):
        host.api.confirm(**args, confirmed=True)
    with pytest.raises(DeletionRefused, match=reason):
        host.api.receipt(**args)
    assert snapshot(pg) == before


def test_confirm_requires_exact_intent_fence_and_head(pg):
    repo, first = _graph(pg)
    host = Host(pg)
    request = host.request()
    with pytest.raises(ValidationError):
        host.api.preview(request=request | {"target_id": "another"})
    with pytest.raises(DeletionRefused, match="unavailable"):
        host.api.preview(request=host.request("entity", "missing"))
    preview = host.api.preview(request=request)
    args = host.fence(preview)
    with pytest.raises(DeletionRefused, match="confirmation_required"):
        host.api.confirm(**args, confirmed=1)
    with pytest.raises(DeletionRefused, match="confirmation_required"):
        host.api.confirm(**(args | {"purge_id": "purge:" + "1" * 64}), confirmed=True)
    with pytest.raises(DeletionRefused, match="confirmation_required"):
        host.api.confirm(**(args | {"preview_sha256": "0" * 64}), confirmed=True)
    host.scope.update(mode="recovery")
    assert host.api.receipt(**args) is None
    with pytest.raises(DeletionRefused, match="recovery_only"):
        host.api.confirm(**args, confirmed=True)
    host.scope.update(mode="active")
    repo.publish_revision(
        genesis_command(
            parent_revision_id=first, expected_parent_revision_id=first, operation_ids=["changed"]
        )
    )
    with pytest.raises(DeletionRefused, match="stale_revision"):
        host.api.confirm(**args, confirmed=True)
    assert host.api.receipt(**args) is None


def test_world_allocation_concurrent_retry_and_no_resurrection(pg, migrated_database):
    receipt = _create(migrated_database, "fixture:allocation")
    host = Host(pg, receipt.space_id)
    args = host.fence(host.api.preview(request=host.request()))
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: host.api.confirm(**args, confirmed=True), range(4)))
    assert all(r == results[0] for r in results)
    assert results[0]["result_revision_id"] is None
    host.scope.update(mode="recovery", exclusive=False)
    assert PostgresDeletionAuthority(pg.database, guard=host.guard).receipt(**args) == results[0]
    assert host.api.confirm(**args, confirmed=True) == results[0]
    with (
        pytest.raises(PersistenceIntegrityError, match="append-only"),
        pg.database.transaction() as conn,
    ):
        conn.execute("UPDATE dungeonmind.knowledge_deletion_receipts SET allocation_key=NULL")
    with pytest.raises(PersistenceIntegrityError, match="deleted allocation"):
        _create(migrated_database, "fixture:allocation")
    repo = PostgresKnowledgeRevisionRepository(pg.database)
    with pytest.raises(PersistenceIntegrityError, match="deleted space"):
        repo.publish_revision(genesis_command().model_copy(update={"space_id": receipt.space_id}))
    assert repo.get_head(receipt.space_id) is None
    with pg.database.transaction() as conn:
        assert not conn.execute("SELECT 1 FROM dungeonmind.knowledge_spaces").fetchone()
        assert (
            len(conn.execute("SELECT 1 FROM dungeonmind.knowledge_deletion_receipts").fetchall())
            == 1
        )


def test_world_allocation_drift_refuses_both_preview_and_confirm(pg, migrated_database):
    receipt = _create(migrated_database, "fixture:allocation")
    host = Host(pg, receipt.space_id)
    request = host.request()
    args = host.fence(host.api.preview(request=request))
    with pg.database.transaction() as conn:
        conn.execute(
            "UPDATE dungeonmind.knowledge_space_provisioning_receipts "
            "SET allocation_id='drifted' WHERE space_id=%s",
            (receipt.space_id,),
        )
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="provisioning receipt column drift"):
        host.api.preview(request=request)
    with pytest.raises(PersistenceIntegrityError, match="provisioning receipt column drift"):
        host.api.confirm(**args, confirmed=True)
    assert snapshot(pg) == before


@pytest.mark.parametrize("kind", ["world", "entity"])
def test_failure_before_receipt_rolls_back_every_mutation_then_retries(pg, kind):
    _graph(pg)
    host = Host(pg)
    request = host.request(kind, "ent:alice" if kind == "entity" else None)
    args = host.fence(host.api.preview(request=request))
    with pg.database.transaction() as conn:
        conn.execute("""CREATE FUNCTION dungeonmind.fixture_failure() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'fixture interrupt'; END $$;
            CREATE TRIGGER fixture_failure BEFORE INSERT ON dungeonmind.knowledge_deletion_receipts
            FOR EACH ROW EXECUTE FUNCTION dungeonmind.fixture_failure()""")
    before = snapshot(pg)
    try:
        with pytest.raises(PersistenceIntegrityError, match="fixture interrupt"):
            host.api.confirm(**args, confirmed=True)
        assert snapshot(pg) == before
        assert host.api.receipt(**args) is None
    finally:
        with pg.database.transaction() as conn:
            conn.execute(
                "DROP TRIGGER fixture_failure ON dungeonmind.knowledge_deletion_receipts;"
                "DROP FUNCTION dungeonmind.fixture_failure()"
            )
    result = host.api.confirm(**args, confirmed=True)
    assert host.api.receipt(**args) == result
    swapped = request | {"target_kind": "assertion", "target_id": "edge:1"}
    changed = host.fence({"request": swapped, "preview_sha256": args["preview_sha256"]})
    with pytest.raises(DeletionRefused, match="operation_conflict"):
        host.api.confirm(**changed, confirmed=True)


@pytest.mark.parametrize("migrated", [True, False])
def test_native_source_preserved_alias_removed_for_object(pg, migrated):
    repo = PostgresNativeSourceEvidenceRepository(pg.database)
    domain, profile, root, _, pub = exercise_success(repo, "existing_support", migrated=migrated)
    parent = repo.get_revision(root.space_id, pub.publication_receipt.published_revision_id)
    host = Host(pg, root.space_id)
    request = host.request("entity", parent.graph_payload["entities"][0]["entity_id"])
    preview = host.api.preview(request=request)
    assert preview["protected_shared"]["native_sources"] == 1
    assert preview["counts"]["aliases"] == 1
    result = host.api.confirm(**host.fence(preview), confirmed=True)
    assert repo.get_revision(root.space_id, root.published_revision_id)
    child = repo.get_revision(root.space_id, result["result_revision_id"])
    assert child.graph_payload["evidence"] == parent.graph_payload["evidence"]
    assert child.graph_payload["aliases"] == []
    assert not child.graph_payload["entities"]
    if not migrated:
        followup = request_for(
            repo, domain, profile, root, mode="existing_support", operation="next"
        )
        assert publish(repo, domain, profile, followup)


def test_source_proof_dependency_blocks_object_world_removes_sources_and_pdf(pg):
    repo = PostgresNativeSourceEvidenceRepository(pg.database)
    _, _, root, _, pub = exercise_success(repo, "new_intervals")
    parent = repo.get_revision(root.space_id, pub.publication_receipt.published_revision_id)
    host = Host(pg, root.space_id)
    before = snapshot(pg)
    with pytest.raises(DeletionRefused, match="shared_source_proof"):
        host.api.preview(
            request=host.request("entity", parent.graph_payload["entities"][0]["entity_id"])
        )
    assert snapshot(pg) == before
    request = host.request()
    args = host.fence(host.api.preview(request=request))
    buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(buf)
    body = buf.getvalue()
    repo.retain_native_pdf_source(
        NativePdfSourceAdmissionV1.model_validate(
            {
                "space_id": root.space_id,
                "admission_id": "pdf",
                "created_at": NOW,
                "content_sha256": sha256(body).hexdigest(),
                "source_classification": "test:pdf",
                "authority": "primary",
                "visibility": {"kind": "public"},
            }
        ),
        body,
    )
    with pytest.raises(DeletionRefused, match="stale_preview"):
        host.api.confirm(**args, confirmed=True)
    request = host.request()
    preview = host.api.preview(request=request)
    assert preview["counts"]["pdf_sources"] == preview["counts"]["native_sources"] == 1
    host.api.confirm(**host.fence(preview), confirmed=True)
    assert repo.get_head(root.space_id) is None
    assert not repo.list_public_native_pdf_revisions(root.space_id)
    assert repo.get_native_source_admission_receipt(root.space_id, root.admission_id) is None


@pytest.mark.parametrize("drift", ["published_revision_id", "mode"])
def test_drift_cannot_hide_proof_introduction(pg, drift):
    repo = PostgresNativeSourceEvidenceRepository(pg.database)
    _, _, root, _, pub = exercise_success(repo, "new_intervals")
    published = pub.publication_receipt.published_revision_id
    parent = repo.get_revision(root.space_id, published)
    host = Host(pg, root.space_id)
    request = host.request("entity", parent.graph_payload["entities"][0]["entity_id"])
    with pytest.raises(DeletionRefused, match="shared_source_proof"):
        host.api.preview(request=request)
    with pg.database.transaction() as conn:
        if drift == "published_revision_id":
            conn.execute(
                "UPDATE dungeonmind.knowledge_publication_receipts "
                "SET published_revision_id=%s WHERE space_id=%s AND published_revision_id=%s",
                (root.published_revision_id, root.space_id, published),
            )
        else:
            conn.execute(
                "UPDATE dungeonmind.knowledge_native_source_publications "
                "SET mode='existing_support', "
                "source_authority_epoch_after=source_authority_epoch_before "
                "WHERE space_id=%s",
                (root.space_id,),
            )
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError):
        host.api.preview(request=request)
    assert snapshot(pg) == before


def _damage_ledger(pg, purge_id, damage):
    # Simulate storage corruption outside ordinary DML only in this disposable fixture.
    with pg.database.transaction() as conn:
        conn.execute(
            "ALTER TABLE dungeonmind.knowledge_deletion_receipts "
            "DISABLE TRIGGER protect_deletion_receipt"
        )
        assert (
            conn.execute(
                {
                    "space": "UPDATE dungeonmind.knowledge_deletion_receipts "
                    "SET space_key='damaged' WHERE purge_id=%s",
                    "kind": "UPDATE dungeonmind.knowledge_deletion_receipts "
                    "SET target_kind='entity' WHERE purge_id=%s",
                    "target": "UPDATE dungeonmind.knowledge_deletion_receipts "
                    "SET target_key='damaged' "
                    "WHERE purge_id=%s",
                    "allocation": "UPDATE dungeonmind.knowledge_deletion_receipts "
                    "SET allocation_key=NULL "
                    "WHERE purge_id=%s AND allocation_key IS NOT NULL",
                    "artifact": "UPDATE dungeonmind.knowledge_deletion_receipts "
                    "SET artifact_key=NULL "
                    "WHERE purge_id=%s AND artifact_key IS NOT NULL",
                }[damage],
                (purge_id,),
            ).rowcount
            == 1
        )
        conn.execute(
            "ALTER TABLE dungeonmind.knowledge_deletion_receipts "
            "ENABLE TRIGGER protect_deletion_receipt"
        )


@pytest.mark.parametrize(
    "kind,target,damage",
    [
        ("world", None, "space"),
        ("entity", "ent:alice", "target"),
        ("assertion", "edge:0", "kind"),
        ("assertion", "edge:0", "target"),
    ],
)
def test_damaged_identity_stops_recovery_and_late_publication(pg, kind, target, damage):
    repo, first = _graph(pg)
    original = repo.get_revision(SPACE, first).graph_payload
    host = Host(pg)
    args = host.fence(host.api.preview(request=host.request(kind, target)))
    rid = host.api.confirm(**args, confirmed=True)["result_revision_id"]
    _damage_ledger(pg, args["purge_id"], damage)
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="identity drift"):
        host.api.receipt(**args)
    with pytest.raises(PersistenceIntegrityError, match="identity drift"):
        host.api.confirm(**args, confirmed=True)
    with pytest.raises(PersistenceIntegrityError, match="identity drift"):
        repo.publish_revision(
            genesis_command(
                payload=original,
                parent_revision_id=rid,
                expected_parent_revision_id=rid,
                operation_ids=["delayed"],
            )
        )
    assert snapshot(pg) == before


def test_damaged_pdf_target_stops_readmission(pg):
    from tests.integration.test_postgres_vnext_pdf_deletion import _intent, _pdf

    repo, host, upload, data, pdf = _pdf(pg)
    args = host.fence(host.api.preview(request=_intent(host, pdf)))
    host.api.confirm(**args, confirmed=True)
    _damage_ledger(pg, args["purge_id"], "target")
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="identity drift"):
        host.api.receipt(**args)
    with pytest.raises(PersistenceIntegrityError, match="identity drift"):
        host.api.confirm(**args, confirmed=True)
    with pytest.raises(PersistenceIntegrityError, match="identity drift"):
        repo.retain_native_pdf_source(upload, data)
    assert snapshot(pg) == before


@pytest.mark.parametrize("damage", ["allocation", "artifact"])
def test_recovery_and_replay_require_intact_auxiliary_fences(pg, migrated_database, damage):
    from dungeonmind.application.vnext.native_pdf_access import bind_native_pdf_evidence
    from tests.integration.test_postgres_vnext_pdf_deletion import (
        _access,
        _child,
        _intent,
        _pdf,
        _region,
    )

    if damage == "allocation":
        receipt = _create(migrated_database, "fixture:allocation")
        host = Host(pg, receipt.space_id)
        request = host.request()
    else:
        repo, host, _, _, pdf = _pdf(pg)
        evidence = bind_native_pdf_evidence(_region(pdf), **_access(repo)).model_dump(mode="json")
        evidence.update(source_revision_id=None, source_locator=None)
        pending = _child(repo, [evidence])
        request = _intent(host, pdf)
    args = host.fence(host.api.preview(request=request))
    result = host.api.confirm(**args, confirmed=True)
    assert host.api.receipt(**args) == result
    _damage_ledger(pg, args["purge_id"], damage)
    before = snapshot(pg)
    with pytest.raises(PersistenceIntegrityError, match="integrity failure"):
        host.api.receipt(**args)
    with pytest.raises(PersistenceIntegrityError, match="integrity failure"):
        host.api.confirm(**args, confirmed=True)
    if damage == "allocation":
        with pytest.raises(PersistenceIntegrityError, match="deleted allocation"):
            _create(migrated_database, "fixture:allocation")
    else:
        with pytest.raises(PersistenceIntegrityError, match="deleted PDF evidence"):
            repo.publish_publication(pending, "fixture:late")
    assert snapshot(pg) == before


def test_durable_receipt_refuses_downgrade_and_detects_corruption(pg):
    import subprocess
    import sys
    from pathlib import Path

    _graph(pg)
    host = Host(pg)
    args = host.fence(host.api.preview(request=host.request()))
    result = host.api.confirm(**args, confirmed=True)
    downgrade = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "0025_native_span_terms"],
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
        check=False,
    )
    assert downgrade.returncode != 0
    assert "cannot downgrade permanent deletion decisions" in downgrade.stderr
    assert host.api.receipt(**args) == result
    with (
        pytest.raises(PersistenceIntegrityError, match="append-only"),
        pg.database.transaction() as conn,
    ):
        conn.execute("DELETE FROM dungeonmind.knowledge_deletion_receipts")
    _damage_ledger(pg, args["purge_id"], "target")
    with pytest.raises(PersistenceIntegrityError, match="identity drift"):
        host.api.receipt(**args)
    with pytest.raises(PersistenceIntegrityError, match="identity drift"):
        host.api.confirm(**args, confirmed=True)
