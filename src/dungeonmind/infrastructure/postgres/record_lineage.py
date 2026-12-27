"""Retained publication links for a single authorized revision interval."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.errors import KnowledgeReadContextIntegrityError
from dungeonmind.application.vnext.record_revision import RecordRevision
from dungeonmind.contracts.semantic_profile import SemanticProfileRef
from dungeonmind.contracts.vnext.domain import DomainContractRef
from dungeonmind.contracts.vnext.knowledge import KnowledgeRevision
from dungeonmind.domain.errors import PersistenceIntegrityError

from .database import PostgresDatabase
from .record_append import _verify_record_header
from .record_head import _retained_metadata
from .vnext_knowledge import _verify_revision_header


@dataclass(frozen=True, slots=True)
class PublicationLink:
    space_id: str
    revision_id: str
    parent_revision_id: str | None
    domain_contract_ref: DomainContractRef
    semantic_profile_ref: SemanticProfileRef
    graph_payload_sha256: str | None
    record_header_sha256: str | None


def _link(header: KnowledgeRevision | RecordRevision) -> PublicationLink:
    return PublicationLink(
        header.space_id,
        header.revision_id,
        header.parent_revision_id,
        header.domain_contract_ref,
        header.semantic_profile_ref,
        header.graph_payload_sha256 if isinstance(header, KnowledgeRevision) else None,
        header.header_sha256 if isinstance(header, RecordRevision) else None,
    )


def read_retained_record_lineage_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    ancestor_revision_id: str,
    authorize: Callable[[Connection[Any], str, str, str], bool],
) -> tuple[PublicationLink, ...] | None:
    """Return both endpoints, newest first. Only snapshot storage delegates.

    The host authorizes the whole interval, including both endpoints.
    Header verification proves ancestry only. Fact admission and receipt
    verification remain separate.
    """
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorize(conn, space_id, revision_id, ancestor_revision_id) is not True:
            raise PermissionError("record lineage access denied")
        selected = _retained_metadata(conn, space_id, revision_id)
        if selected is None:
            return None
        tip, step, _ = selected
        links: list[PublicationLink] = []
        expected: str | None = revision_id
        child: KnowledgeRevision | RecordRevision | None = None
        if isinstance(tip, RecordRevision):
            # The native header already authenticates this exact publication event.
            links.append(_link(tip))
            if revision_id == ancestor_revision_id:
                return tuple(links)
            child, expected = tip, tip.parent_revision_id
            step -= 1
        rows = conn.execute(
            """
            SELECT e.event_kind, e.target_revision_id, e.previous_revision_id, e.occurred_at,
                   r.parent_revision_id, r.created_at, r.graph_schema, r.schema_version,
                   r.record_fingerprint, r.graph_payload_sha256, r.revision_payload,
                   r.retired_payload_sha256 IS NOT NULL AS retired
              FROM dungeonmind.knowledge_head_events e
              JOIN dungeonmind.knowledge_revisions r
                ON r.space_id=e.space_id AND r.revision_id=e.target_revision_id
             WHERE e.space_id=%s AND e.event_id BETWEEN (
                 SELECT event_id FROM dungeonmind.knowledge_head_events
                  WHERE space_id=%s AND target_revision_id=%s
             ) AND %s
             ORDER BY e.event_id DESC
            """,
            (space_id, space_id, ancestor_revision_id, step),
        )
        for row in rows:
            if row["retired"]:
                raise KnowledgeReadContextIntegrityError("retired graph lineage")
            rid = row["target_revision_id"]
            if (
                rid != expected
                or row["event_kind"] != "publish"
                or row["parent_revision_id"] != row["previous_revision_id"]
                or row["created_at"] != row["occurred_at"]
            ):
                raise PersistenceIntegrityError("inconsistent publication lineage")
            if rid == tip.revision_id:
                # A converted header still needs the publication clock check above.
                parent = tip
            elif row["schema_version"] == "dm_knowledge_revision_v1":
                parent = _verify_revision_header(row, space_id, rid)
            else:
                parent = _verify_record_header(row, space_id, rid)
            if isinstance(child, RecordRevision) and (
                child.graph_schema != parent.graph_schema
                or child.domain_contract_ref != parent.domain_contract_ref
                or child.semantic_profile_ref != parent.semantic_profile_ref
                or child.migration_origin_ref != parent.migration_origin_ref
            ):
                raise PersistenceIntegrityError("record append changed parent descriptors")
            links.append(_link(parent))
            child, expected = parent, parent.parent_revision_id
        if not links or links[-1].revision_id != ancestor_revision_id:
            raise KnowledgeReadContextIntegrityError("missing graph ancestor")
        return tuple(links)
