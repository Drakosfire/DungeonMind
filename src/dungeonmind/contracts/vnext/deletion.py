"""Transport-neutral owner and exact-intent contracts for native deletion."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field, field_validator, model_validator

from ..base import DungeonMindModel
from .common import NonBlankId, Sha256Hex

PurgeId = Annotated[str, Field(pattern=r"^purge:[a-f0-9]{64}$")]
DeletionAction = Literal["preview", "confirm", "receipt", "decision", "cancel"]


class DeletionRequest(DungeonMindModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, revalidate_instances="always"
    )

    operation_id: str
    owner_subject: NonBlankId
    managed_world_id: NonBlankId
    space_id: NonBlankId
    catalog_revision: int = Field(gt=0)
    binding_version: int = Field(gt=0)
    inventory_sha256: Sha256Hex
    expected_revision_id: NonBlankId | None = None
    absent_provisioning_id: NonBlankId | None = None
    target_kind: Literal["world", "entity", "assertion", "pdf_revision"]
    target_id: NonBlankId
    content_sha256: Sha256Hex | None = None

    def wire(self) -> dict[str, str | int]:
        return self.model_dump(mode="json", exclude_none=True)

    @field_validator("operation_id")
    @classmethod
    def _uuid(cls, value: str) -> str:
        if str(UUID(value)) != value:
            raise ValueError("canonical operation UUID required")
        return value

    @field_validator(
        "owner_subject",
        "managed_world_id",
        "space_id",
        "target_id",
        "expected_revision_id",
        "absent_provisioning_id",
    )
    @classmethod
    def _exact(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value.strip() != value or any(ord(c) < 32 for c in value):
            raise ValueError("exact identifier required")
        return value

    @field_validator("owner_subject")
    @classmethod
    def _subject(cls, value: str) -> str:
        if " " in value:
            raise ValueError("exact owner subject required")
        return value

    @model_validator(mode="after")
    def _world(self) -> Self:
        reserved = self.absent_provisioning_id is not None
        if reserved != (self.expected_revision_id is None) or (
            reserved and self.target_kind != "world"
        ):
            raise ValueError("expected an exact revision or an absent World reservation")
        if (self.target_kind == "pdf_revision") != (self.content_sha256 is not None):
            raise ValueError("only PDF revisions require a content digest")
        if self.target_kind == "world" and self.target_id != self.space_id:
            raise ValueError("World target must equal the bound native space")
        return self


class DeletionScope(DungeonMindModel):
    """Trusted host evidence held through commit. Never accept this from the browser.

    For recovery after local cleanup the durable host fence can authorize only a
    receipt or decision read. An absent receipt never grants permission to start a new write.
    """

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, revalidate_instances="always"
    )

    actor_subject: NonBlankId
    owner_subject: NonBlankId
    managed_world_id: NonBlankId
    space_id: NonBlankId
    catalog_revision: int = Field(gt=0)
    binding_version: int = Field(gt=0)
    inventory_sha256: Sha256Hex
    absent_provisioning_id: NonBlankId | None = None
    dependent_citations: int | None = Field(default=None, ge=0)
    dependent_publications: int | None = Field(default=None, ge=0)
    shared_byte_references: int | None = Field(default=None, ge=0)
    cancellation_authorized: bool = False
    exclusive: bool
    mode: Literal["active", "recovery"]
    fenced_request_sha256: Sha256Hex | None = None
    confirmed_purge_id: PurgeId | None = None
    confirmed_preview_sha256: Sha256Hex | None = None


class DeletionCounts(DungeonMindModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    entities: int = Field(ge=0)
    assertions: int = Field(ge=0)
    aliases: int = Field(ge=0)
    evidence: int = Field(ge=0)
    revisions: int = Field(ge=0)
    receipts: int = Field(ge=0)
    publications: int = Field(ge=0)
    native_sources: int = Field(ge=0)
    pdf_bytes: int = Field(ge=0)
    pdf_sources: int = Field(ge=0)
    affected_rows: int = Field(ge=0)


class DeletionReceipt(DungeonMindModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["dm_deletion_receipt_v1"] = "dm_deletion_receipt_v1"
    request_sha256: Sha256Hex
    preview_sha256: Sha256Hex
    purge_id: PurgeId
    counts: DeletionCounts
    protected_shared: DeletionCounts
    result_revision_id: NonBlankId | None
