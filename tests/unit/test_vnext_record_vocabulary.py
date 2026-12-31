"""Use real native wire records and exact witnesses for both graph generations."""

import json
from copy import deepcopy
from datetime import timedelta

import pytest

from dungeonmind.application.vnext.record_vocabulary import (
    TermEdit,
    VocabularyRequest,
    plan_vocabulary,
)
from dungeonmind.contracts.vnext.domain import SemanticProfileDescriptorV2
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError
from tests.unit.test_vnext_cas_publication import NOW
from tests.unit.test_vnext_profile_transition import fixture


def example(audience=False):
    base = fixture()
    profile = SemanticProfileDescriptorV2.model_validate(
        base.current.model_dump(mode="json")
        | {
            "predicates": [
                *base.current.predicates,
                {"term": "lab:supervises", "allowed_value_kinds": ["entity_ref"]},
                {"term": "lab:kind", "allowed_value_kinds": ["term_ref"]},
            ],
            "classification_terms": ["lab:scribe", "lab:clerk"],
        }
    )
    req = base.request
    payload = base.repo.get_revision(req.space_id, req.expected_parent_revision_id).graph_payload
    payload["entities"].append({"entity_id": "ent:bob"})
    template = payload["assertions"][0]
    payload["assertions"].extend(
        [
            dict(
                template,
                assertion_id="a",
                predicate="lab:kind",
                value={"kind": "term_ref", "term": "lab:scribe"},
            ),
            dict(
                template,
                assertion_id="b",
                predicate="lab:reports_to",
                value={"kind": "entity_ref", "entity_id": "ent:bob"},
            ),
        ]
    )
    payload["assertions"] = [deepcopy(item) for item in payload["assertions"]]
    x = fixture(current_override=profile, payload=deepcopy(payload), audience=audience)
    parent = x.repo.get_revision(x.request.space_id, x.request.expected_parent_revision_id)
    assertions = parent.graph_payload["assertions"]
    bodies = {a["assertion_id"]: a for a in assertions}
    request = VocabularyRequest(
        space_id=x.request.space_id,
        parent_revision_id=parent.revision.revision_id,
        publication_id="vocabulary:1",
        created_at=NOW + timedelta(hours=1),
        edits=(
            TermEdit(
                assertion_id="a",
                before_sha256=canonical_sha256(bodies["a"]),
                field="term",
                replacement="lab:clerk",
            ),
            TermEdit(
                assertion_id="b",
                before_sha256=canonical_sha256(bodies["b"]),
                field="relationship",
                replacement="lab:supervises",
                reverse=True,
            ),
        ),
    )
    return dict(
        request=request,
        domain=x.domain,
        profile=profile,
        graph=parent.graph_payload,
        positions={k: 2 if k == "b" else None for k in bodies},
        parent=parent.revision,
    )


def apply(graph, plan):
    changes = {x.assertion_id: json.loads(x.body_json) for x in plan.replacements}
    return graph | {"assertions": [changes.get(a["assertion_id"], a) for a in graph["assertions"]]}


@pytest.mark.parametrize("audience", [False, True])
def test_exact_inverse_and_deterministic_receipt_intent(audience):
    args = example(audience)
    original = deepcopy(args["graph"])
    plan = plan_vocabulary(**args)
    assert plan == plan_vocabulary(**args)
    assert original == args["graph"]
    assert plan.revision.opened == plan.revision.closed == 2
    assert [x.position for x in plan.replacements] == [None, 2]
    migrated = apply(original, plan)
    rows = {x["assertion_id"]: x for x in migrated["assertions"]}
    assert rows["a"]["value"]["term"] == "lab:clerk"
    assert rows["b"]["predicate"] == "lab:supervises"
    assert rows["b"]["subject_entity_id"] == "ent:bob"
    assert rows["b"]["value"]["entity_id"] == "ent:alice"
    assert [x["metadata"] for x in migrated["assertions"]] == [
        x["metadata"] for x in original["assertions"]
    ]
    inverse = plan.recovery(publication_id="vocabulary:2", created_at=NOW + timedelta(hours=2))
    with pytest.raises(PersistenceIntegrityError):
        plan_vocabulary(**(args | {"request": inverse}))
    restored = plan_vocabulary(
        **(args | {"request": inverse, "parent": plan.revision, "graph": migrated})
    )
    assert apply(migrated, restored) == original
    assert restored.revision.parent_revision_id == plan.revision.revision_id
    assert restored.intent != plan.intent


@pytest.mark.parametrize(
    "change",
    [
        "direction",
        "body",
        "profile",
        "missing",
        "duplicate",
        "literal",
        "order",
        "positions",
        "noop",
    ],
)
def test_reject_drift_and_non_vocabulary_edits(change):
    args = example()
    req = args["request"]
    a, b = req.edits
    if change == "direction":
        a = a.model_copy(update={"reverse": True})
    elif change == "body":
        a = a.model_copy(update={"before_sha256": "0" * 64})
    elif change == "profile":
        args["profile"].profile_revision = "alternate"
    elif change == "positions":
        del args["positions"]["b"]
    elif change == "literal":
        literal = next(x for x in args["graph"]["assertions"] if x["value"]["kind"] == "literal")
        a = a.model_copy(
            update={
                "assertion_id": literal["assertion_id"],
                "before_sha256": canonical_sha256(literal),
            }
        )
    elif change == "missing":
        b = b.model_copy(update={"assertion_id": "unknown"})
    elif change == "duplicate":
        b = a
    elif change == "order":
        a, b = b, a
    elif change == "noop":
        a = a.model_copy(update={"replacement": "lab:scribe"})
    args["request"] = req.model_copy(update={"edits": (a, b)})
    with pytest.raises((PersistenceIntegrityError, ValueError)):
        plan_vocabulary(**args)


def test_refuse_undeclared_relationship_and_dangling_support():
    args = example()
    request = args["request"]
    a, b = request.edits
    with pytest.raises(PersistenceIntegrityError):
        plan_vocabulary(
            **(
                args
                | {
                    "request": request.model_copy(
                        update={"edits": (a, b.model_copy(update={"replacement": "lab:unknown"}))}
                    )
                }
            )
        )
    args["graph"]["evidence"] = []
    with pytest.raises(PersistenceIntegrityError):
        plan_vocabulary(**args)


def test_lifecycle_requires_explicit_current_state_and_exact_witness():
    from dungeonmind.application.vnext.record_vocabulary import LifecycleEdit

    for audience in (True, False):
        args = example(audience)
        req = args["request"]
        row = next(a for a in args["graph"]["assertions"] if a["assertion_id"] == "a")
        edit = LifecycleEdit(
            assertion_id="a", before_sha256=canonical_sha256(row), replacement="retracted"
        )
        with pytest.raises(ValueError, match="maintenance operation"):
            VocabularyRequest(**{**req.model_dump(), "edits": (edit,)})
        payload = dict(req.model_dump(), schema_version="dm_record_lifecycle_v1")
        with pytest.raises(ValueError, match="maintenance operation"):
            VocabularyRequest(**payload)
        for invalid in (
            edit.model_copy(update={"replacement": "active"}),
            edit.model_copy(update={"before_sha256": "0" * 64}),
        ):
            args["request"] = VocabularyRequest(**{**payload, "edits": (invalid,)})
            with pytest.raises(PersistenceIntegrityError):
                plan_vocabulary(**args)
        args["request"] = VocabularyRequest(**{**payload, "edits": (edit,)})
        if not audience:
            with pytest.raises(PersistenceIntegrityError, match="explicit lifecycle"):
                plan_vocabulary(**args)
        else:
            plan = plan_vocabulary(**args)
            assert json.loads(plan.replacements[0].body_json) == {
                **row,
                "metadata": {**row["metadata"], "lifecycle": "retracted"},
            }
            assert row["metadata"]["lifecycle"] == "active"
