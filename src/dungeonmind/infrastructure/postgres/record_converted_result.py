"""Reopen a v1 prospective receipt and its result bindings after conversion."""

from collections.abc import Callable
from typing import Any

from psycopg import Connection

from ...contracts.vnext.prospective import KnowledgeProspectivePublication
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_head import _retained_metadata
from .record_search_publication import _publication
from .vnext_knowledge import _read_receipt


def read_converted_publication_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    publication_id: str,
    entity_id: str,
    authorize: Callable[[Connection[Any], str, str, str, str], bool],
) -> KnowledgeProspectivePublication | None:
    """Prove an already admitted entity's original allocation at a retained pin.

    Only snapshot storage returns None. This read is for correspondence,
    not a substitute for preparing, committing or retrying a change.
    """
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, space_id, revision_id, publication_id, entity_id) is not True:
            raise PermissionError("converted publication access denied")
        selected = _retained_metadata(conn, space_id, revision_id)
        if selected is None:
            return None
        # The original v1 receipt is immutable. Never coerce a record
        # publication into the earlier proof format.
        receipt = _read_receipt(conn, space_id, publication_id)
        if receipt is None:
            raise PersistenceIntegrityError("missing converted publication receipt")
        _, event, _ = selected
        result = _publication(conn, space_id, event, publication_id)
        if result is None or not any(
            binding.result_kind == "entity" and binding.durable_id == entity_id
            for binding in result.results
        ):
            raise PersistenceIntegrityError("converted publication does not bind selected entity")
        return KnowledgeProspectivePublication(
            publication_receipt=receipt, prospective_result=result
        )
