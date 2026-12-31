"""Plan a reviewed, reversible vocabulary change on an authenticated record head.

The domain owner selects the meaning of each replacement. This module has no
term aliases, role inference, publication or database authority. A plan is
valid only for the exact parent and must be rebuilt under the writer lock.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Self

from pydantic import AwareDatetime, Field, StrictBool, model_validator

from ...contracts.base import DungeonMindModel
from ...contracts.vnext.common import NonBlankId, QualifiedTerm, Sha256Hex
from ...contracts.vnext.domain import DomainContractDescriptor, parse_semantic_profile_descriptor
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...domain.canonical import canonical_json, canonical_sha256, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .builder import _decode_graph_records, _validated_records
from .materialization import _validate_assertion_vocabulary, decode_native_graph_payload
from .profile_transition import Profile, _profile_ref
from .record_publication import RecordPublicationIntent
from .record_revision import RecordRevision, change_digest


class TermEdit(DungeonMindModel):
    assertion_id: NonBlankId
    before_sha256: Sha256Hex
    field: Literal["relationship", "term"]
    replacement: QualifiedTerm
    reverse: StrictBool = False


class LifecycleEdit(DungeonMindModel):
    assertion_id: NonBlankId
    before_sha256: Sha256Hex
    field: Literal["lifecycle"] = "lifecycle"
    replacement: Literal["active", "retracted"]


class VocabularyRequest(DungeonMindModel):
    schema_version: Literal["dm_record_vocabulary_v1", "dm_record_lifecycle_v1"] = (
        "dm_record_vocabulary_v1"
    )
    space_id: NonBlankId
    parent_revision_id: NonBlankId
    publication_id: NonBlankId
    created_at: AwareDatetime
    edits: tuple[TermEdit | LifecycleEdit, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        lifecycle = self.schema_version == "dm_record_lifecycle_v1"
        if any(isinstance(edit, LifecycleEdit) != lifecycle for edit in self.edits):
            raise ValueError("edit does not match maintenance operation")
        ids = [edit.assertion_id for edit in self.edits]
        if ids != sorted(set(ids)):
            raise ValueError("expected unique edits in assertion ID order")
        return self


@dataclass(frozen=True, slots=True)
class Replacement:
    assertion_id: str
    position: int | None
    body_json: str
    inverse: TermEdit | LifecycleEdit


@dataclass(frozen=True, slots=True)
class VocabularyPlan:
    revision: RecordRevision
    intent: RecordPublicationIntent
    replacements: tuple[Replacement, ...]

    def recovery(self, *, publication_id: str, created_at: datetime) -> VocabularyRequest:
        """Only an exact-head follow-up can undo this change."""
        if publication_id == self.intent.publication_id:
            raise ValueError("recovery requires a new publication ID")
        return VocabularyRequest(
            schema_version=(
                "dm_record_lifecycle_v1"
                if isinstance(self.replacements[0].inverse, LifecycleEdit)
                else "dm_record_vocabulary_v1"
            ),
            space_id=self.revision.space_id,
            parent_revision_id=self.revision.revision_id,
            publication_id=publication_id,
            created_at=created_at,
            edits=tuple(item.inverse for item in self.replacements),
        )


def _replace(
    row: dict[str, Any], edit: TermEdit | LifecycleEdit, position: int | None
) -> Replacement:
    if canonical_sha256(row) != edit.before_sha256 or row["assertion_id"] != edit.assertion_id:
        raise PersistenceIntegrityError("stale vocabulary witness")
    if isinstance(edit, LifecycleEdit):
        previous_state = row["metadata"].get("lifecycle")
        if previous_state not in ("active", "retracted") or previous_state == edit.replacement:
            raise PersistenceIntegrityError("expected a different explicit lifecycle")
        row["metadata"] = {**row["metadata"], "lifecycle": edit.replacement}
        body = canonical_json(row)
        return Replacement(
            edit.assertion_id,
            position,
            body,
            LifecycleEdit(
                assertion_id=edit.assertion_id,
                before_sha256=sha256_text(body),
                replacement=previous_state,
            ),
        )
    value = row["value"]
    if edit.field == "term" and value["kind"] == "term_ref" and not edit.reverse:
        previous = value["term"]
        row["value"] = {**value, "term": edit.replacement}
    elif edit.field == "relationship" and value["kind"] == "entity_ref":
        previous = row["predicate"]
        row["predicate"] = edit.replacement
        if edit.reverse:
            row["value"] = {**value, "entity_id": row["subject_entity_id"]}
            row["subject_entity_id"] = value["entity_id"]
    else:
        raise PersistenceIntegrityError("incompatible vocabulary edit")
    if previous == edit.replacement:
        raise PersistenceIntegrityError("expected a different term")
    body = canonical_json(row)
    return Replacement(
        edit.assertion_id,
        position,
        body,
        TermEdit(
            assertion_id=edit.assertion_id,
            before_sha256=sha256_text(body),
            field=edit.field,
            replacement=previous,
            reverse=edit.reverse,
        ),
    )


def plan_vocabulary(
    *,
    request: VocabularyRequest,
    parent: KnowledgeRevision | RecordRevision,
    domain: DomainContractDescriptor,
    profile: Profile,
    graph: dict[str, Any],
    positions: Mapping[str, int | None],
) -> VocabularyPlan:
    """Use original record bodies including omitted defaults and ordering overrides."""
    request = VocabularyRequest.model_validate(request.model_dump(mode="json"))
    domain = DomainContractDescriptor.model_validate(domain.model_dump(mode="json"))
    profile = parse_semantic_profile_descriptor(profile.model_dump(mode="json"))
    ref = parent.domain_contract_ref
    if (
        (parent.space_id, parent.revision_id) != (request.space_id, request.parent_revision_id)
        or (domain.domain_id, domain.domain_revision) != (ref.domain_id, ref.domain_revision)
        or canonical_sha256(domain.model_dump(mode="json")) != ref.descriptor_sha256
        or _profile_ref(profile) != parent.semantic_profile_ref
    ):
        raise PersistenceIntegrityError("vocabulary parent authority mismatch")
    if set(graph) != {"entities", "assertions", "aliases", "evidence"}:
        raise PersistenceIntegrityError("invalid record collections")
    copied = [dict(row) for row in graph["assertions"]]
    selected = {row["assertion_id"]: row for row in copied}
    if len(selected) != len(copied) or selected.keys() != positions.keys():
        raise PersistenceIntegrityError("assertion positions do not match")
    replacements = []
    closed = {}
    opened = {}
    for edit in request.edits:
        key = edit.assertion_id
        if key not in selected:
            raise PersistenceIntegrityError("missing vocabulary assertion")
        position = positions[key]
        replacement = _replace(selected[key], edit, position)
        closed["assertions", key] = (position, edit.before_sha256)
        opened["assertions", key] = (position, replacement.inverse.before_sha256)
        replacements.append(replacement)
    schema = parent.graph_schema
    content = decode_native_graph_payload({**graph, "assertions": copied}, graph_schema=schema)
    entities, assertions, aliases, evidence = _decode_graph_records(
        schema, content.entities, content.assertions, content.aliases, content.evidence
    )
    _validated_records(entities=entities, assertions=assertions, aliases=aliases, evidence=evidence)
    _validate_assertion_vocabulary(
        assertions.values(), domain_contract=domain, semantic_profile=profile
    )
    digest = canonical_sha256(request.model_dump(mode="json"))
    revision = RecordRevision(
        space_id=parent.space_id,
        parent_revision_id=parent.revision_id,
        operation_ids=(
            (
                "lifecycle:v1:"
                if request.schema_version == "dm_record_lifecycle_v1"
                else "vocabulary:v1:"
            )
            + digest,
        ),
        created_at=request.created_at,
        graph_schema=schema,
        domain_contract_ref=ref,
        semantic_profile_ref=parent.semantic_profile_ref,
        migration_origin_ref=parent.migration_origin_ref,
        command_sha256=digest,
        change_sha256=change_digest(opened=opened, closed=closed),
        opened=len(opened),
        closed=len(closed),
    )
    return VocabularyPlan(
        revision,
        RecordPublicationIntent.from_plan(request.publication_id, revision),
        tuple(replacements),
    )
