"""Reserved World initialization on converted and appended native history."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from dungeonmind.application.vnext.errors import KnowledgeStaleParentRevisionError
from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import vnext_knowledge
from dungeonmind.infrastructure.postgres.record_genesis import GenesisSelection, read_record_genesis
from dungeonmind.infrastructure.postgres.record_pdf_region import register_record_pdf_region
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_conversion import copy_db
from tests.integration.test_postgres_record_pdf_inventory import _convert_head
from tests.integration.test_postgres_record_pdf_region import _args
from tests.integration.test_postgres_vnext_pdf_deletion import _child, _pdf
from tests.unit.test_vnext_cas_publication import SPACE

__all__ = ["copy_db", "isolated"]
pytestmark = pytest.mark.integration


def _read(db, pin):
    return read_record_genesis(db, selection=pin, authorize=lambda _, selected: selected == pin)


def test_empty_and_source_only_history(copy_db, monkeypatch):
    db = copy_db
    repo, _, _, _, revision = _pdf(SimpleNamespace(database=db))
    rid = repo.get_head(SPACE).head_revision_id
    pin = GenesisSelection(SPACE, "init:fixture", rid)
    _convert_head(db, repo)
    for name in ("_read_revision", "_reconstruct", "_insert_revision", "_insert_artifact"):
        monkeypatch.setattr(vnext_knowledge, name, lambda *_a, **_k: pytest.fail("snapshot path"))
    verified = _read(db, pin)
    for missing in (None, "", "   "):
        with pytest.raises(PersistenceIntegrityError, match="pinned head"):
            _read(db, replace(pin, head_revision_id=missing))
    assert verified.revision.revision_id == verified.receipt.published_revision_id == rid
    with pytest.raises(PermissionError):
        read_record_genesis(db, selection=pin, authorize=lambda *_: False)
    with pytest.raises(PersistenceIntegrityError):
        _read(db, replace(pin, initialization_id="other"))
    saved = register_record_pdf_region(db, **_args(db, revision))
    with pytest.raises(KnowledgeStaleParentRevisionError):
        _read(db, pin)
    current = replace(pin, head_revision_id=saved.revision_id)
    assert _read(db, current) == verified
    for unrelated in ("rev:missing", rid):
        with pytest.raises(PersistenceIntegrityError, match="descend"):
            _read(db, replace(current, published_revision_id=unrelated))


def test_only_reviewed_descendant_can_open_a_populated_world(copy_db):
    db = copy_db
    repo, _, _, _, revision = _pdf(SimpleNamespace(database=db))
    child = _child(repo, [])
    child.graph_payload["entities"] = [{"entity_id": "entity:example"}]
    reviewed = repo.publish_revision(child).revision.revision_id
    _convert_head(db, repo)
    saved = register_record_pdf_region(db, **_args(db, revision))
    pin = GenesisSelection(SPACE, "init:fixture", saved.revision_id)
    with pytest.raises(PersistenceIntegrityError, match="source-only"):
        _read(db, pin)
    result = _read(db, replace(pin, published_revision_id=reviewed))
    assert result.revision.revision_id == child.parent_revision_id
