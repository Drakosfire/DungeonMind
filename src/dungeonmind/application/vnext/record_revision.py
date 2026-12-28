"""Identity of a native record transition from an already verified parent.

The revision ID is computed from the header. It is never an input to the
change digest. Historical snapshot identities keep their original algorithm.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from pydantic import AwareDatetime, Field, field_validator

from dungeonmind.contracts.base import DungeonMindModel
from dungeonmind.contracts.semantic_profile import SemanticProfileRef
from dungeonmind.contracts.vnext.common import NonBlankId, Sha256Hex
from dungeonmind.contracts.vnext.domain import DomainContractRef
from dungeonmind.contracts.vnext.knowledge import MigrationOriginRef
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .records import ParsedAssertion, ParsedEntity, ParsedEvidenceRef, ParsedIdentityAlias
from .revision_ids import REVISION_ID_HEX_LENGTH, REVISION_ID_PREFIX

# (collection, durable ID) -> (historical order override, canonical row digest).
RecordVersions = Mapping[tuple[str, str], tuple[int | None, str]]


def change_digest(*, opened: RecordVersions, closed: RecordVersions) -> str:
    """Commit to both sides of replacements and distinguish insertion from removal."""
    return canonical_sha256(
        {
            "schema": "dm_record_change_v1",
            "opened": sorted(opened.items()),
            "closed": sorted(closed.items()),
        }
    )


def record_revision_id(header_sha256: str) -> str:
    """The expected native address of a complete record header digest."""
    return f"{REVISION_ID_PREFIX}:{header_sha256[:REVISION_ID_HEX_LENGTH]}"


class RecordRevision(DungeonMindModel):
    """Internal native child header. Its address excludes physical database positions."""

    schema_version: Literal["dm_knowledge_revision_v2"] = "dm_knowledge_revision_v2"
    space_id: NonBlankId
    parent_revision_id: NonBlankId
    operation_ids: tuple[NonBlankId, ...] = Field(min_length=1)
    created_at: AwareDatetime
    graph_schema: NonBlankId
    domain_contract_ref: DomainContractRef
    semantic_profile_ref: SemanticProfileRef
    migration_origin_ref: MigrationOriginRef | None
    command_sha256: Sha256Hex
    change_sha256: Sha256Hex
    opened: int = Field(ge=0, strict=True)
    closed: int = Field(ge=0, strict=True)

    @field_validator("operation_ids")
    @classmethod
    def _unique_operations(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("duplicate record operation")
        return value

    @property
    def header_sha256(self) -> str:
        return canonical_sha256(self.model_dump(mode="json"))

    @property
    def revision_id(self) -> str:
        return record_revision_id(self.header_sha256)

    def verify_change(
        self, *, expected_id: str, opened: RecordVersions, closed: RecordVersions
    ) -> None:
        """Use the caller's independently pinned ID and both observed endpoint sets."""
        if self.revision_id != expected_id:
            raise PersistenceIntegrityError("record revision identity mismatch")
        if (
            self.opened != len(opened)
            or self.closed != len(closed)
            or self.change_sha256 != change_digest(opened=opened, closed=closed)
        ):
            raise PersistenceIntegrityError("record revision change mismatch")


_ParsedRecordRows = tuple[
    dict[str, ParsedEntity], dict[str, ParsedAssertion],
    dict[str, ParsedIdentityAlias], dict[str, ParsedEvidenceRef],
]


@dataclass(frozen=True, slots=True)
class RecordGraphRead:
    """A verified full export for parsing only. Never a publication envelope."""

    revision: RecordRevision
    graph_payload_sha256: str
    _payload_json: str
    _load_parsed_rows: Callable[[RecordGraphRead], _ParsedRecordRows] | None = field(
        default=None, repr=False, compare=False,
    )


class RecordGraphRequired(PersistenceIntegrityError):
    """A v2 pin cannot be represented by the v1 snapshot contract."""

    def __init__(self, space_id: str, revision_id: str) -> None:
        super().__init__("record revision requires a record-aware reader")
        self.space_id = space_id
        self.revision_id = revision_id
