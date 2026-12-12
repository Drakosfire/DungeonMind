"""Durable preview/commit/recovery contract for one native PDF source revision purge."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from ..base import DungeonMindModel
from .common import NonBlankId, Sha256Hex


class NativePdfSourcePurgePreviewV1(DungeonMindModel):
    schema_version: Literal["dm_native_pdf_source_purge_preview_v1"] = (
        "dm_native_pdf_source_purge_preview_v1"
    )
    space_id: NonBlankId
    source_artifact_id: NonBlankId
    source_revision_id: NonBlankId
    content_sha256: Sha256Hex
    source_authority_epoch: int = Field(strict=True, ge=0)
    head_revision_id: NonBlankId
    authority_version: Sha256Hex
    source_bytes: int = Field(strict=True, gt=0)
    shared_revision_count: int = Field(strict=True, ge=0)
    shared_source_bytes: int = Field(strict=True, ge=0)
    dependent_graph_evidence_count: int = Field(strict=True, ge=0)
    dependent_citation_count: int = Field(strict=True, ge=0)
    dependent_revision_count: int = Field(strict=True, ge=0)
    dependent_publication_count: int = Field(strict=True, ge=0)

    @property
    def blocked(self) -> bool:
        return any(
            (
                self.dependent_graph_evidence_count,
                self.dependent_citation_count,
                self.dependent_revision_count,
                self.dependent_publication_count,
            )
        )


class NativePdfSourcePurgeCommandV1(DungeonMindModel):
    schema_version: Literal["dm_native_pdf_source_purge_command_v1"] = (
        "dm_native_pdf_source_purge_command_v1"
    )
    purge_id: NonBlankId
    space_id: NonBlankId
    source_revision_id: NonBlankId
    expected_authority_version: Sha256Hex
    expected_content_sha256: Sha256Hex
    confirmed_by: NonBlankId
    confirmed_at: datetime


class NativePdfSourcePurgeReceiptV1(DungeonMindModel):
    schema_version: Literal["dm_native_pdf_source_purge_receipt_v1"] = (
        "dm_native_pdf_source_purge_receipt_v1"
    )
    purge_id: NonBlankId
    space_id: NonBlankId
    source_artifact_id: NonBlankId
    source_revision_id: NonBlankId
    content_sha256: Sha256Hex
    authority_version_before: Sha256Hex
    source_authority_epoch_after: int = Field(strict=True, gt=0)
    deleted_source_bytes: int = Field(strict=True, gt=0)
    protected_shared_revision_count: int = Field(strict=True, ge=0)
    protected_shared_source_bytes: int = Field(strict=True, ge=0)
    confirmed_by: NonBlankId
    confirmed_at: datetime
