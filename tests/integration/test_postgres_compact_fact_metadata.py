"""Exercise the stored JSON compatibility boundary of compact facts."""

from json import dumps

import pytest

from dungeonmind.domain.errors import PersistenceIntegrityError
from dungeonmind.infrastructure.postgres import record_display

pytestmark = pytest.mark.integration


def _metadata(audience):
    return {
        "visibility": {"kind": "labels_all", "labels": ["lab:owner"]},
        "epistemic_basis": "asserted",
        "claim_mode": "lab:observed",
        "evidence_ref_ids": ["ev:1"],
        "temporal_scope": {"kind": "domain_ref", "schema": "lab:time", "payload": None},
        "domain_metadata": [
            {"schema": "lab:extension", "payload": {"text": "Été", "values": [1, 0.2, None]}},
            {"schema": "lab:empty", "payload": None},
        ],
        **({"lifecycle": "active"} if audience else {"standing": "established"}),
    }


def _parse(metadata, audience, *, compact=True):
    row = {
        "record_id": "claim:1",
        "projection": {
            "schema_version": "dm_assertion_v2" if audience else "dm_assertion_v1",
            "subject_entity_id": "ent:subject",
            "predicate": "lab:title",
            "value": {"kind": "literal"},
        },
        "metadata_text": dumps(metadata, ensure_ascii=False),
        "label": "Title",
    }
    record_display._parse_display_rows([row], audience=audience, defer_payload_hash=compact)
    return row["body"]


@pytest.mark.parametrize("audience", [False, True])
def test_compact_fact_uses_json_validation_without_python_decode(audience, monkeypatch):
    metadata = _metadata(audience)
    expected = _parse(metadata, audience, compact=False)

    def fail_decode(_):
        pytest.fail("a complete compact fact should validate directly from JSON")

    monkeypatch.setattr(record_display, "loads", fail_decode)
    assert _parse(metadata, audience) == expected


@pytest.mark.parametrize("audience", [False, True])
def test_compact_fact_accepts_omitted_legacy_null_payloads(audience):
    metadata = _metadata(audience)
    expected = _parse(metadata, audience, compact=False)

    del metadata["domain_metadata"][1]["payload"]
    del metadata["temporal_scope"]["payload"]

    assert _parse(metadata, audience) == expected


@pytest.mark.parametrize("audience", [False, True])
@pytest.mark.parametrize("missing", ["domain_metadata", "visibility"])
def test_compact_fact_rejects_incomplete_stored_metadata(audience, missing):
    metadata = _metadata(audience)
    del metadata[missing]

    with pytest.raises(PersistenceIntegrityError, match="malformed assertion display projection"):
        _parse(metadata, audience)
