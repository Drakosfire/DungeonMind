"""Read-only check of an authenticated deletion link against protected PostgreSQL ledgers."""

from typing import Any
from uuid import UUID

from psycopg import Connection

from ...application.vnext.record_checkpoint import verify_checkpoint_link
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...domain.canonical import sha256_text
from ...domain.errors import PersistenceIntegrityError
from .vnext_deletion import _committed_receipt, _decision_row


def _verify_checkpoint_decision(
    conn: Connection[Any], parent: KnowledgeRevision | RecordRevision, child: KnowledgeRevision
) -> None:
    """Require a committed receipt without retaining the original deleted target.

    The caller verifies both headers and the current residual inventory in
    this same snapshot. This audit cannot supply a host confirmation or replay.
    """
    operation = child.operation_ids[0].removeprefix("permanent-delete:")
    try:
        if str(UUID(operation)) != operation:
            raise ValueError
    except ValueError as exc:
        raise PersistenceIntegrityError("invalid checkpoint operation") from exc
    # Only the immutable operation ID is available after restart. The full
    # join still requires agreement on both unique operation and purge IDs.
    row = _decision_row(conn, operation, None)
    if (
        row is None
        or row["committed"] is not True
        or str(row["operation_id"]) != operation
        or row["space_key"] != sha256_text(child.space_id)
        or row["allocation_key"] is not None
        or row["artifact_key"] is not None
    ):
        raise PersistenceIntegrityError("missing or mismatched checkpoint decision")
    try:
        receipt = _committed_receipt(row)
    except ValueError as exc:
        raise PersistenceIntegrityError("invalid checkpoint receipt") from exc
    if receipt.purge_id != row["purge_id"]:
        raise PersistenceIntegrityError("checkpoint purge identity drift")
    verify_checkpoint_link(
        parent=parent,
        child=child,
        operation_id=operation,
        target_kind=row["target_kind"],
        target_key=row["target_key"],
        receipt=receipt,
    )
