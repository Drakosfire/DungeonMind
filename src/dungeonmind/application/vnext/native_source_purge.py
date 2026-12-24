"""Application boundary for permanent purge of one retained native PDF revision."""

from __future__ import annotations

from typing import Protocol

from dungeonmind.contracts.vnext.native_source_purge import (
    NativePdfSourcePurgeCommandV1,
    NativePdfSourcePurgePreviewV1,
    NativePdfSourcePurgeReceiptV1,
)


class NativePdfSourcePurgeNotFoundError(RuntimeError):
    """The exact retained PDF revision is absent or not eligible for permanent purge."""


class NativePdfSourcePurgeBlockedError(RuntimeError):
    """Durable graph/publication dependencies prevent physical PDF purge."""

    def __init__(self, preview: NativePdfSourcePurgePreviewV1) -> None:
        super().__init__("native PDF source revision purge is blocked by durable dependencies")
        self.preview = preview


class NativePdfSourcePurgeVersionConflictError(RuntimeError):
    """The exact preview version changed before confirmed purge."""


class NativePdfSourcePurgeIdempotencyConflictError(RuntimeError):
    """The purge identity is durably bound to different meaning."""


class NativePdfSourcePurgeRepository(Protocol):
    def preview_native_pdf_source_purge(
        self,
        space_id: str,
        source_revision_id: str,
    ) -> NativePdfSourcePurgePreviewV1 | None: ...

    def purge_native_pdf_source(
        self,
        command: NativePdfSourcePurgeCommandV1,
    ) -> NativePdfSourcePurgeReceiptV1: ...

    def recover_native_pdf_source_purge(
        self,
        space_id: str,
        purge_id: str,
    ) -> NativePdfSourcePurgeReceiptV1 | None: ...


def preview_native_pdf_source_purge(
    repository: NativePdfSourcePurgeRepository,
    *,
    space_id: str,
    source_revision_id: str,
) -> NativePdfSourcePurgePreviewV1 | None:
    return repository.preview_native_pdf_source_purge(space_id, source_revision_id)


def purge_native_pdf_source(
    repository: NativePdfSourcePurgeRepository,
    *,
    command: NativePdfSourcePurgeCommandV1,
) -> NativePdfSourcePurgeReceiptV1:
    return repository.purge_native_pdf_source(command)


def recover_native_pdf_source_purge(
    repository: NativePdfSourcePurgeRepository,
    *,
    space_id: str,
    purge_id: str,
) -> NativePdfSourcePurgeReceiptV1 | None:
    return repository.recover_native_pdf_source_purge(space_id, purge_id)
