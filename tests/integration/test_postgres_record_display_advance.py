"""Exercise record-only display reuse proofs against real publications."""

from dataclasses import replace

import pytest

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_display_advance as advance
from dungeonmind.infrastructure.postgres.record_head import read_record_head
from tests.integration.test_postgres_record_add import admitted
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_display import _reader
from tests.integration.test_postgres_record_export import _publish
from tests.integration.test_postgres_record_source import _operation
from tests.unit.test_vnext_cas_publication import SPACE
from tests.unit.test_vnext_governed_materialization import _lab_descriptors

__all__ = ["admitted", "isolated"]
pytestmark = pytest.mark.integration


def _head(db):
    return read_record_head(
        db, space_id=SPACE, expected_revision_id=None, authorize=lambda *_: True,
    )


def _add_source(db, base, key):
    domain, profile = _lab_descriptors()
    pins = {"domain_contract": domain, "semantic_profile": profile}
    receipt = _publish(db, _operation(base, pins, key=key))
    assert receipt is not None
    return _head(db)


def _verify(db, base, target, authorize=lambda *_: True):
    return advance.verify_evidence_only_record_advance(
        db, retained_revision_id=base.revision_id, expected_head=target, authorize=authorize,
    )


def test_verified_evidence_only_advance_matches_the_admitted_display(admitted):
    db, original, make = admitted
    person = _publish(db, make("person", original.publication_receipt.published_revision_id))
    before = _reader(db, person.published_revision_id)()
    assert before.names and before.provenance.artifact_ids

    intermediate = _add_source(db, before.head, "source:unused-first")
    target = _add_source(db, intermediate, "source:unused-next")

    def authorize(conn, space, previous, following):
        settings = conn.execute("SHOW transaction_read_only").fetchone()
        assert settings["transaction_read_only"] == "on"
        return (space, previous, following) == (SPACE, before.head.revision_id, target.revision_id)

    assert _verify(db, before.head, target, authorize)
    assert target.source_epoch > before.head.source_epoch
    assert replace(before, head=target) == _reader(db, target.revision_id)()


def test_advance_rejects_an_assertion_edit_and_old_or_wrong_source_heads(admitted):
    db, _, make = admitted
    base = _head(db)
    intermediate = _add_source(db, base, "source:unused")
    assert _verify(db, base, intermediate)
    assert not _verify(db, base, replace(intermediate, source_epoch=base.source_epoch))
    person = _publish(db, make("person", intermediate.revision_id))
    target = _head(db)
    assert target.revision_id == person.published_revision_id

    assert not _verify(db, base, target)
    assert not _verify(db, base, intermediate)
    assert not _verify(db, base, base)
    assert not _verify(db, replace(base, revision_id="missing"), target)


@pytest.mark.parametrize("limit", ["_MAX_EVENTS", "_MAX_OPENINGS"])
def test_bounded_windows_fall_back_before_loading_endpoint_bodies(admitted, monkeypatch, limit):
    db, _, _ = admitted
    base = _head(db)
    intermediate = _add_source(db, base, "source:unused-first")
    target = _add_source(db, intermediate, "source:unused-next")
    monkeypatch.setattr(advance, limit, 1)
    monkeypatch.setattr(advance, "_endpoints", lambda *_: pytest.fail("read over budget"))
    assert not _verify(db, base, target)


def test_denied_advance_cannot_inspect_history(admitted, monkeypatch):
    db, _, _ = admitted
    base = _head(db)
    target = _add_source(db, base, "source:unused")
    monkeypatch.setattr(advance, "_retained_header", lambda *_: pytest.fail("read denied history"))
    with pytest.raises(PermissionError, match="record display advance denied"):
        _verify(db, base, target, authorize=lambda *_: False)


def test_advance_fails_when_openings_do_not_match_the_committed_change(admitted, monkeypatch):
    db, _, _ = admitted
    base = _head(db)
    target = _add_source(db, base, "source:unused")
    monkeypatch.setattr(advance, "_endpoints", lambda *_: ({}, {}))
    with pytest.raises(PersistenceIntegrityError):
        _verify(db, base, target)
