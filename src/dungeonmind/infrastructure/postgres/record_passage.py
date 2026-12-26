"""Open a selected native text witness before a statement exists."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.frozen_json import FrozenDict
from dungeonmind.application.vnext.native_source_access import (
    NativeTextSourceAccessContext,
    _AdmittedSupportMembership,
    list_admitted_native_text_sources,
)
from dungeonmind.application.vnext.read_context import KnowledgeReadContext
from dungeonmind.contracts.vnext.projection import ProjectionRequestV2

from .database import PostgresDatabase, _ScopedReadTransactions
from .record_assertion import RecordAssertionProjection, _retained_selection
from .record_head import RecordHead
from .record_neighborhood import _candidate_facts, _read_snapshot
from .vnext_sources import NativeSourceReadProjection, _PostgresNativeTextSourceView


@dataclass(frozen=True, slots=True)
class RecordPassageRead:
    head: RecordHead
    access: NativeTextSourceAccessContext[_AdmittedSupportMembership]


@contextmanager
def open_record_passage_if_active(
    database: PostgresDatabase,
    *,
    space_id: str,
    revision_id: str,
    evidence_ref_id: str,
    authorize: Callable[[Connection[Any], str, str, str], bool],
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
) -> Iterator[RecordPassageRead | None]:
    """Require independent source access, including for unreferenced evidence.

    Only snapshots delegate. Use the scoped view with the native source readers
    inside this transaction. Membership is neither a byte proof nor edit authority.
    """
    key = evidence_ref_id
    with _read_snapshot(database) as conn:
        if authorize(conn, space_id, revision_id, key) is not True:
            raise PermissionError("record passage access denied")
        result = _selected_passage(conn, space_id, revision_id, key, project, source_projection)
        yield None if result is None else result[0]


def _selected_passage(
    conn: Connection[Any],
    space_id: str,
    revision_id: str,
    key: str,
    project: Callable[[RecordHead], RecordAssertionProjection],
    source_projection: NativeSourceReadProjection,
    *,
    related: frozenset[str] = frozenset(),
) -> tuple[RecordPassageRead, RecordAssertionProjection] | None:
    """Resolve one authorized selection inside the caller's snapshot or writer locks."""
    selected = _retained_selection(conn, space_id, revision_id, project, source_projection)
    if selected is None:
        return None
    revision, event, head, projection = selected
    keys = related | {key}
    facts = _candidate_facts(
        conn,
        head,
        [],
        audience=isinstance(projection.request, ProjectionRequestV2),
        event=event,
        extra_evidence=keys,
    )
    view = _PostgresNativeTextSourceView(
        _ScopedReadTransactions(conn), space_id, head.source_epoch, source_projection
    )
    context = KnowledgeReadContext(
        parsed=facts,
        request=projection.request,
        domain_contract=projection.domain_contract,
        semantic_profile=projection.semantic_profile,
        domain_policy=projection.domain_policy,
        source_reader=view,
    )
    domain = context.domain_contract
    access = NativeTextSourceAccessContext(
        space_id=space_id,
        revision_id=revision_id,
        parsed=_AdmittedSupportMembership(revision, FrozenDict(facts.evidence)),
        source_view=view,
        audience_labels=frozenset(context.request.audience_labels),
        declared_visibility_labels=frozenset(domain.visibility_labels),
        source_annotation_schemas=frozenset(domain.source_annotation_schemas),
    )
    catalog = list_admitted_native_text_sources(access, evidence_ref_ids=tuple(keys))
    if (
        not catalog.complete
        or len(catalog.sources) != 1
        or catalog.sources[0].evidence_ref_ids != tuple(sorted(keys))
        or catalog.source_authority_epoch != head.source_epoch
    ):
        raise PermissionError("record passage unavailable")
    return RecordPassageRead(head, access), projection
