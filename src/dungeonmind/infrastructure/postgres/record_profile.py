"""Header-only publication after an explicit additive profile review."""

from collections.abc import Callable
from typing import Any

from psycopg import Connection

from ...application.vnext.authority import commit_expected_parent
from ...application.vnext.record_revision import RecordRevision
from ...application.vnext.records import StoredKnowledgeRevision
from ...contracts.vnext.knowledge import PublishKnowledgeRevisionCommand
from ...domain.canonical import canonical_sha256
from ...domain.errors import PersistenceIntegrityError
from .record_append import _header
from .record_export import _verify_suffix
from .record_head import _registered_header
from .record_import import _read_imported_revision, _record_graph
from .record_initialization import _insert_initial_header
from .vnext_knowledge import (
    PostgresKnowledgeRevisionRepository,
    _advance_head,
    _read_head,
    _read_revision,
)


class PostgresRecordProfileRepository(PostgresKnowledgeRevisionRepository):
    """For transition_knowledge_semantic_profile only. Keep its unchanged v1 receipt."""

    def _commit_stage(
        self,
        conn: Connection[Any],
        command: PublishKnowledgeRevisionCommand,
        insert: Callable[[StoredKnowledgeRevision], None],
        *,
        stage: str,
        publication_id: str,
    ) -> StoredKnowledgeRevision:
        space = command.space_id
        rid = command.parent_revision_id
        if stage != "profile" or not rid or command.operation_ids != [publication_id]:
            raise PersistenceIntegrityError("invalid profile publication")
        # publish_publication holds the space lock across verification, CAS and receipt.
        parent = _registered_header(conn, space, rid)
        if (
            parent.graph_schema != command.graph_schema
            or parent.domain_contract_ref != command.domain_contract_ref
            or parent.migration_origin_ref != command.migration_origin_ref
            or parent.semantic_profile_ref.profile_id != command.semantic_profile_ref.profile_id
            or parent.semantic_profile_ref.profile_revision
            == command.semantic_profile_ref.profile_revision
        ):
            raise PersistenceIntegrityError("invalid profile transition descriptors")
        if isinstance(parent, RecordRevision):
            _verify_suffix(conn, space, parent)
            _, step = _header(conn, space, rid)
            digest = canonical_sha256(_record_graph(conn, parent, step))
        else:
            imported = _read_imported_revision(conn, space, rid)
            if imported is None:
                raise PersistenceIntegrityError("missing profile parent")
            digest = imported[0].graph_payload_sha256
        if canonical_sha256(command.graph_payload) != digest:
            raise PersistenceIntegrityError("profile transition changed graph")
        return commit_expected_parent(
            command,
            read_head=lambda: _read_head(conn, space),
            read_parent_schema=lambda key: parent.graph_schema if key == rid else None,
            read_revision=lambda key: _read_revision(conn, space, key),
            insert_revision=lambda value: _insert_initial_header(conn, value),
            advance_head=lambda head, event: _advance_head(conn, head, event),
        )
