"""Prove an empty native initialization before binding a record-backed World."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from ...application.vnext.authority import revision_from_command
from ...application.vnext.materialization import (
    NATIVE_AUDIENCE_GRAPH_SCHEMA,
    NATIVE_VNEXT_GRAPH_SCHEMA,
    encode_native_graph_payload,
)
from ...contracts.vnext.knowledge import KnowledgeRevision, PublishKnowledgeRevisionCommand
from ...contracts.vnext.publication import KnowledgePublicationReceipt
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import _header
from .record_head import _registered_header
from .record_neighborhood import _read_snapshot
from .relational_history import _lineage
from .vnext_knowledge import _read_receipt


@dataclass(frozen=True, slots=True)
class GenesisSelection:
    space_id: str
    initialization_id: str
    head_revision_id: str
    # Without a reviewed child, the entire history must still be source-only.
    published_revision_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecordGenesis:
    revision: KnowledgeRevision
    receipt: KnowledgePublicationReceipt


def read_record_genesis(
    database: PostgresDatabase,
    *,
    selection: GenesisSelection,
    authorize: Callable[[Connection[Any], GenesisSelection], bool],
) -> RecordGenesis:
    """Verify ancestry at binding time. This does not authorize the reviewed edit.

    Check the retained event chain and the exact empty initialization command
    without loading the graphs of any subsequent source or semantic revision.
    """
    pin = selection
    if not isinstance(pin.head_revision_id, str) or not pin.head_revision_id.strip():
        raise PersistenceIntegrityError("initialization requires a pinned head")
    with _read_snapshot(database) as conn:
        if authorize(conn, pin) is not True:
            raise PermissionError("initialization verification denied")
        return _verify_initialization(conn, pin)


def _verify_initialization(conn: Connection[Any], pin: GenesisSelection) -> RecordGenesis:
    """Requires a stable read snapshot or the publication lock for this space."""
    space = pin.space_id
    _registered_header(conn, space, pin.head_revision_id)
    positions = _lineage(conn, space)
    first, rid = positions[0]
    receipt = _read_receipt(conn, space, pin.initialization_id)
    root, step = _header(conn, space, rid)
    if (
        receipt is None
        or receipt.published_revision_id != rid
        or receipt.expected_parent_revision_id is not None
        or not isinstance(root, KnowledgeRevision)
        or step != first
        or root.graph_schema not in {NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA}
        or conn.execute(
            """SELECT 1 FROM dungeonmind.knowledge_record_versions
               WHERE space_id=%s AND start_at<=%s LIMIT 1""",
            (space, first),
        ).fetchone()
    ):
        raise PersistenceIntegrityError("missing or nonempty native genesis")
    command = PublishKnowledgeRevisionCommand(
        space_id=space,
        operation_ids=[pin.initialization_id],
        graph_schema=root.graph_schema,
        graph_payload=encode_native_graph_payload(
            entities={}, assertions={}, aliases={}, evidence={}
        ),
        domain_contract_ref=root.domain_contract_ref,
        semantic_profile_ref=root.semantic_profile_ref,
        created_at=root.created_at,
    )
    if (
        revision_from_command(command) != root
        or receipt.graph_payload_sha256 != root.graph_payload_sha256
        or receipt.command_sha256 != canonical_sha256(command.model_dump(mode="json"))
    ):
        raise PersistenceIntegrityError("initialization receipt differs from empty genesis")
    if pin.published_revision_id is not None:
        if not any(child == pin.published_revision_id for _, child in positions[1:]):
            raise PersistenceIntegrityError("publication does not descend from genesis")
    elif conn.execute(
        """SELECT 1 FROM dungeonmind.knowledge_record_versions
           WHERE space_id=%s AND kind<>'evidence' LIMIT 1""",
        (space,),
    ).fetchone():
        raise PersistenceIntegrityError("initialization requires source-only history")
    for position, child in positions[1:]:
        revision, event = _header(conn, space, child)
        if (
            event != position
            or revision.migration_origin_ref is not None
            or revision.graph_schema
            not in {NATIVE_VNEXT_GRAPH_SCHEMA, NATIVE_AUDIENCE_GRAPH_SCHEMA}
        ):
            raise PersistenceIntegrityError("unexpected native initialization history")
    return RecordGenesis(root, receipt)
