"""PDF erasure must see the same dependencies across both graph formats."""

from types import SimpleNamespace
from typing import Any

import pytest

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.application.vnext.native_pdf_access import (
    bind_native_pdf_evidence,
    register_native_pdf_evidence,
)
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import _saved, copy_db
from tests.integration.test_postgres_vnext_pdf_deletion import (
    _child,
    _intent,
    _pdf,
    _region,
)
from tests.unit.test_vnext_cas_publication import NOW, SPACE
from tests.unit.test_vnext_governed_materialization import _literal

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


def _convert_head(db, repo):
    head = repo.get_head(SPACE)
    assert head
    original = repo.get_revision(SPACE, head.head_revision_id)
    assert original
    convert_fixture(db, original.revision)


def _evidence(repo, revision):
    evidence = bind_native_pdf_evidence(
        _region(revision),
        authorized_space_id=SPACE,
        audience=frozenset(),
        declared_labels=frozenset(),
        load=repo.get_native_pdf_source,
    )
    assert evidence is not None
    return evidence.model_dump(mode="json")


def _blocked(host, revision):
    with pytest.raises(DeletionRefused) as error:
        host.api.preview(request=_intent(host, revision))
    return error.value.details["blockers"]


def test_pdf_counts_only_overlapping_claims_and_aliases_at_each_event(copy_db):
    repo, host, _, _, revision = _pdf(SimpleNamespace(database=copy_db))
    head = repo.get_head(SPACE)
    assert head
    registered = register_native_pdf_evidence(
        _region(revision),
        authorized_space_id=SPACE,
        audience=frozenset(),
        declared_labels=frozenset(),
        load=repo.get_native_pdf_source,
        repository=repo,
        created_at=NOW,
        expected_parent_revision_id=head.head_revision_id,
        publication_id="fixture:region",
    )
    assert registered is not None
    evidence, _ = registered
    key = evidence.evidence_ref_id
    child = _child(repo, [evidence.model_dump(mode="json")])
    child.graph_payload.update(
        entities=[{"entity_id": "entity:owner"}],
        assertions=[
            _literal("claim:1", "entity:owner", "citation", evidence_id=key).model_dump(mode="json")
        ],
        aliases=[
            dict(
                alias_id="alias:1",
                entity_id="entity:owner",
                alias_text="Owner",
                evidence_ref_ids=[key],
                standing="established",
            )
        ],
    )
    repo.publish_publication(child, "fixture:claim")
    # Retain the alias for one more event, then rebind the same evidence
    # ID to a different document. That final event must not count.
    alias = _child(repo, child.graph_payload["evidence"])
    alias.graph_payload["assertions"] = []
    repo.publish_revision(alias)
    other = evidence.model_dump(mode="json")
    other.update(source_artifact_id="other", source_revision_id=None, source_locator="other")
    repo.publish_revision(_child(repo, [other]))
    host.scope.update(dependent_citations=1, dependent_publications=1)
    expected = _blocked(host, revision)
    assert expected == {
        "dependent_citations": 4,
        "dependent_revisions": 3,
        "graph_evidence": 1,
        "publication_dependency": 3,
    }
    _convert_head(copy_db, repo)
    before = _saved(copy_db)
    assert _blocked(host, revision) == expected
    assert _saved(copy_db) == before


@pytest.mark.parametrize("reference", ["revision", "artifact", "locator"])
def test_reference_only_in_closed_history_blocks_pdf_removal(copy_db, reference):
    repo, host, _, _, revision = _pdf(SimpleNamespace(database=copy_db))
    evidence = _evidence(repo, revision)
    if reference != "revision":
        evidence["source_revision_id"] = None
    if reference != "artifact":
        evidence["source_artifact_id"] = "other"
    evidence["source_locator"] = (
        f"embedded {revision.source_revision_id} locator" if reference == "locator" else "other"
    )
    repo.publish_revision(_child(repo, [evidence]))
    repo.publish_revision(_child(repo, []))
    expected = _blocked(host, revision)
    assert expected == {"dependent_revisions": 1, "graph_evidence": 1}
    _convert_head(copy_db, repo)
    assert _blocked(host, revision) == expected
    with copy_db.transaction() as conn:
        conn.execute("DELETE FROM dungeonmind.knowledge_record_versions WHERE end_at IS NOT NULL")
    with pytest.raises(PersistenceIntegrityError):
        host.api.preview(request=_intent(host, revision))


def test_shared_evidence_still_counts_inside_a_retired_revision(copy_db):
    repo, host, _, _, revision = _pdf(SimpleNamespace(database=copy_db))
    evidence = _evidence(repo, revision)
    command = _child(repo, [evidence])
    command.graph_payload["entities"] = [{"entity_id": "entity:removed"}]
    repo.publish_revision(command)
    preview = host.api.preview(request=host.request("entity", "entity:removed"))
    fence: dict[str, Any] = host.fence(preview)
    host.api.confirm(**fence, confirmed=True)
    expected = _blocked(host, revision)
    assert expected == {"dependent_revisions": 2, "graph_evidence": 1}
    _convert_head(copy_db, repo)
    assert _blocked(host, revision) == expected


def test_unreferenced_pdf_preview_preserves_graph_and_counts(copy_db):
    repo, host, _, _, revision = _pdf(SimpleNamespace(database=copy_db))
    original = _child(repo, [])
    original.graph_payload["entities"] = [{"entity_id": "entity:unrelated"}]
    repo.publish_revision(original)
    request = _intent(host, revision)
    expected = host.api.preview(request=request)
    _convert_head(copy_db, repo)
    before = _saved(copy_db)
    actual = host.api.preview(request=request)
    assert actual["counts"] == expected["counts"]
    protected = dict(expected["protected_shared"])
    protected["affected_rows"] += 2  # One registration and one surviving interval.
    assert actual["protected_shared"] == protected
    assert actual["state_sha256"] != expected["state_sha256"]
    assert _saved(copy_db) == before
