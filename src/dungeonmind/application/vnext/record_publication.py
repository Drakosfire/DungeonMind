"""Bind a previously prepared record transition to independently read publication data."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceiptV2
from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .errors import KnowledgePublicationIdempotencyConflictError
from .record_revision import RecordRevision, RecordVersions, record_revision_id


@dataclass(frozen=True, slots=True)
class RecordPublicationIntent:
    """Scalar pins captured before dispatch. They carry no publication status."""

    space_id: str
    publication_id: str
    command_sha256: str
    header_sha256: str

    @property
    def expected_published_revision_id(self) -> str:
        """For uncertain outcomes only. This address is never proof of a commit."""
        return record_revision_id(self.header_sha256)

    @classmethod
    def from_plan(cls, publication_id: str, revision: RecordRevision) -> RecordPublicationIntent:
        if not publication_id.strip():
            raise ValueError("blank publication ID")
        return cls(
            revision.space_id,
            publication_id,
            revision.command_sha256,
            revision.header_sha256,
        )

    def verify(
        self,
        *,
        receipt: KnowledgePublicationReceiptV2,
        revision: RecordRevision,
        read_change: Callable[[int, int], tuple[RecordVersions, RecordVersions]],
    ) -> None:
        """Verify an exact publication, even when a descendant is already current.

        The repository must authenticate the receipt row and resolve the event
        for this child in the same read snapshot as the endpoint queries.
        """
        self.verify_header(receipt=receipt, revision=revision)
        # Never use untrusted database counts as query limits.
        opened, closed = read_change(revision.opened, revision.closed)
        revision.verify_change(
            expected_id=receipt.published_revision_id, opened=opened, closed=closed,
        )

    def verify_header(
        self, *, receipt: KnowledgePublicationReceiptV2, revision: RecordRevision,
    ) -> None:
        """Check the identity of the receipt and revision header."""
        if (
            receipt.schema_version != "dm_knowledge_publication_receipt_v2"
            or receipt.status != "published"
            or receipt.space_id != self.space_id
            or receipt.publication_id != self.publication_id
        ):
            raise PersistenceIntegrityError("record publication identity mismatch")
        if (
            revision.space_id != receipt.space_id
            or revision.parent_revision_id != receipt.expected_parent_revision_id
            or revision.revision_id != receipt.published_revision_id
            or revision.command_sha256 != receipt.command_sha256
            or revision.change_sha256 != receipt.change_sha256
            or canonical_sha256(revision.model_dump(mode="json")) != receipt.header_sha256
        ):
            raise PersistenceIntegrityError("record publication header mismatch")
        if self.command_sha256 != receipt.command_sha256:
            raise KnowledgePublicationIdempotencyConflictError(
                space_id=self.space_id, publication_id=self.publication_id
            )
        if self.header_sha256 != receipt.header_sha256:
            raise PersistenceIntegrityError("record publication differs from prepared intent")
