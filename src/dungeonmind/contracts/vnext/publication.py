"""Durable identity for one native vNext publication attempt."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from ..base import DungeonMindModel
from .common import NonBlankId, Sha256Hex


class KnowledgePublicationReceipt(DungeonMindModel):
    schema_version: Literal["dm_knowledge_publication_receipt_v1"] = (
        "dm_knowledge_publication_receipt_v1"
    )
    space_id: str = Field(min_length=1)
    publication_id: str = Field(min_length=1)
    command_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_parent_revision_id: str | None = None
    published_revision_id: str = Field(min_length=1)
    graph_payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["published"] = "published"


class KnowledgePublicationReceiptV2(DungeonMindModel):
    """Exact record transition. The header digest covers both counts and authority pins."""

    schema_version: Literal["dm_knowledge_publication_receipt_v2"]
    space_id: NonBlankId
    publication_id: NonBlankId
    command_sha256: Sha256Hex
    expected_parent_revision_id: NonBlankId
    published_revision_id: NonBlankId
    header_sha256: Sha256Hex
    change_sha256: Sha256Hex
    status: Literal["published"]
