"""Internal ancestry audit for a retired creation. Never restore or reconcile a save."""

from __future__ import annotations

from typing import Any

from psycopg import Connection

from ...application.vnext.prospective import allocate_prospective_result_id
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...contracts.vnext.prospective import KnowledgeProspectivePublicationResult
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .record_append import _append_receipt, _endpoints
from .vnext_knowledge import _read_result_row


def _audit_retired_add(conn: Connection[Any], child: RecordRevision, step: int) -> None:
    """Require the original creation receipt and bindings even if no opened rows survive.

    The caller authenticates the header, event and complete residual graph. Removed
    endpoints cannot be rehashed. Never count this as verification of a transition.
    """
    space, rid = child.space_id, child.revision_id
    rows = conn.execute(
        """
        SELECT schema_version,space_id,publication_id,command_sha256,expected_parent_revision_id,
               published_revision_id,header_sha256,change_sha256,status,record_fingerprint
        FROM dungeonmind.knowledge_publication_receipts
        WHERE space_id=%s AND published_revision_id=%s LIMIT 2
        """,
        (space, rid),
    ).fetchall()
    if len(rows) != 1 or not child.opened:
        raise PersistenceIntegrityError("expected one retired append publication")
    if conn.execute(
        """SELECT 1 FROM dungeonmind.knowledge_native_source_admissions
           WHERE space_id=%s AND published_revision_id=%s""",
        (space, rid),
    ).fetchone():
        raise PersistenceIntegrityError("retired source introduction")
    row = rows[0]
    publication = row["publication_id"]
    intent = RecordPublicationIntent.from_plan(publication, child)
    expected = _append_receipt(intent, child).model_dump(mode="json")
    if row.pop("record_fingerprint") != canonical_sha256(expected) or row != expected:
        raise PersistenceIntegrityError("retired publication receipt drift")

    if child.closed:
        from .record_vocabulary import _audit_retired_vocabulary

        _audit_retired_vocabulary(conn, child, step, _append_receipt(intent, child))
        return

    from .record_world_copy import _COMPLETE, _audit_copy_transition

    if publication == _COMPLETE:
        opened, closed = _endpoints(conn, space, step, child.opened, 0)
        _audit_copy_transition(conn, child, publication, opened, closed)
        if len(opened) == child.opened:
            child.verify_change(expected_id=rid, opened=opened, closed=closed)
        # The deletion decision authenticates the exact surviving graph when
        # some copied rows and their original fingerprints have been removed.
        return

    binding = _read_result_row(conn, space, publication)
    if binding is None and child.opened == 1 and publication.startswith("pdf-region:"):
        from .record_pdf_region import _audit_pdf_region

        # Entity and assertion erasure cannot remove a region. Its complete
        # original transition must still authenticate, including the upload.
        opened, closed = _endpoints(conn, space, step, 1, 0)
        child.verify_change(expected_id=rid, opened=opened, closed=closed)
        _audit_pdf_region(conn, child, publication, step, retired=True)
        return
    if binding is None:
        raise PersistenceIntegrityError("missing retired creation result")
    fingerprint = binding.pop("record_fingerprint")
    binding["results"] = binding.pop("result_bindings")
    try:
        result = KnowledgeProspectivePublicationResult.model_validate(binding)
    except ValueError as exc:
        raise PersistenceIntegrityError("invalid retired creation result") from exc
    if (
        canonical_sha256(binding) != fingerprint
        or canonical_sha256(result.model_dump(mode="json")) != fingerprint
        or result.published_revision_id != rid
        or result.prospective_request_sha256 != child.command_sha256
        or len(result.results) != child.opened
    ):
        raise PersistenceIntegrityError("retired creation result drift")
    keys = set()
    for item in result.results:
        allocated = allocate_prospective_result_id(
            space_id=space,
            publication_id=publication,
            client_op_id=item.client_op_id,
            result_kind=item.result_kind,
        )
        if item.durable_id != allocated:
            raise PersistenceIntegrityError("retired creation allocation drift")
        keys.add(("entities" if item.result_kind == "entity" else "assertions", allocated))
    opened, closed = _endpoints(conn, space, step, len(keys), 0)
    if (
        len(keys) != child.opened
        or closed
        or not opened.keys() <= keys
        or any(position is not None for position, _ in opened.values())
    ):
        raise PersistenceIntegrityError("unexpected retired creation endpoints")
    if len(opened) == child.opened:
        child.verify_change(expected_id=rid, opened=opened, closed=closed)
