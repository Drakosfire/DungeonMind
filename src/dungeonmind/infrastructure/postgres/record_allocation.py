"""Resolve an authorized entity operation to its original verified publication."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...contracts.vnext.prospective import KnowledgeProspectivePublicationResult
from ...contracts.vnext.publication import (
    KnowledgePublicationReceipt,
    KnowledgePublicationReceiptV2,
)
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_head import _retained_metadata
from .record_search_publication import _checked_allocation
from .vnext_knowledge import _read_receipt, _read_result_row


@dataclass(frozen=True, slots=True)
class RecordAllocationSelection:
    """Use the prepared client operation for recovery or also pin a known admitted entity."""

    space_id: str
    revision_id: str
    publication_id: str
    client_op_id: str
    entity_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecordAllocation:
    publication_receipt: KnowledgePublicationReceipt | KnowledgePublicationReceiptV2
    prospective_result: KnowledgeProspectivePublicationResult


@dataclass(frozen=True, slots=True)
class RecordAllocationLookup:
    """No publication means neither receipt nor result exists in a record-backed World."""

    publication: RecordAllocation | None


def read_record_allocation_if_active(
    database: PostgresDatabase,
    *,
    selection: RecordAllocationSelection,
    authorize: Callable[[Connection[Any], RecordAllocationSelection], bool],
) -> RecordAllocationLookup | None:
    """Verify correspondence at a retained revision. Only snapshots return None.

    This neither admits the allocated entity for display nor proves the caller's
    prepared meaning. Recheck the original intent and current access separately.
    """
    pin = selection
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, pin) is not True:
            raise PermissionError("record allocation access denied")
        if not pin.client_op_id.strip() or not pin.publication_id.strip():
            raise PersistenceIntegrityError("missing allocation identity")
        selected = _retained_metadata(conn, pin.space_id, pin.revision_id)
        if selected is None:
            return None
        _, event, _ = selected
        checked = _checked_allocation(conn, pin.space_id, event, pin.publication_id)
        if checked is None:
            if _read_result_row(conn, pin.space_id, pin.publication_id) is not None:
                raise PersistenceIntegrityError("orphaned record allocation")
            if pin.entity_id is not None:
                raise PersistenceIntegrityError("missing publication for selected entity")
            return RecordAllocationLookup(None)
        result, native = checked
        receipt = native or _read_receipt(conn, pin.space_id, pin.publication_id)
        if (
            receipt is None
            or receipt.space_id != pin.space_id
            or receipt.publication_id != pin.publication_id
            or receipt.published_revision_id != result.published_revision_id
            or result.space_id != pin.space_id
            or result.publication_id != pin.publication_id
            or not any(
                binding.client_op_id == pin.client_op_id
                and binding.result_kind == "entity"
                and (pin.entity_id is None or binding.durable_id == pin.entity_id)
                for binding in result.results
            )
        ):
            raise PersistenceIntegrityError(
                "publication does not bind the selected entity operation"
            )
        return RecordAllocationLookup(RecordAllocation(receipt, result))
