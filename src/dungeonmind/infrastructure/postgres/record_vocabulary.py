"""Operator-only publication of exact, reversible vocabulary changes."""

from typing import Any

from psycopg import Connection

from ...application.vnext.profile_transition import Profile
from ...application.vnext.record_publication import RecordPublicationIntent
from ...application.vnext.record_revision import RecordRevision
from ...application.vnext.record_vocabulary import (
    LifecycleEdit,
    TermEdit,
    VocabularyPlan,
    VocabularyRequest,
    _replace,
    plan_vocabulary,
)
from ...contracts.vnext.domain import DomainContractDescriptor
from ...contracts.vnext.knowledge import KnowledgeRevision
from ...contracts.vnext.publication import KnowledgePublicationReceiptV2
from ...domain.canonical import canonical_sha256, sha256_text
from ...domain.errors import PersistenceIntegrityError
from .database import PostgresDatabase
from .record_append import RecordAppend, RecordTransition, _commit_record_change, read_record_append
from .record_export import _verify_suffix
from .record_head import _registered_header
from .record_import import _export_import, _read_imported_revision


def _owner(conn: Connection[Any]) -> None:
    if not conn.execute("""
        SELECT 1 FROM pg_class WHERE oid='dungeonmind.knowledge_record_versions'::regclass
        AND relowner=current_user::regrole
    """).fetchone():
        raise PermissionError("record vocabulary maintenance requires the table owner")


def _prepare(
    conn: Connection[Any],
    request: VocabularyRequest,
    domain: DomainContractDescriptor,
    profile: Profile,
) -> VocabularyPlan:
    space = request.space_id
    parent, step = _registered_header(conn, space, request.parent_revision_id)
    if isinstance(parent, RecordRevision):
        _verify_suffix(conn, space, parent, step)
    elif _read_imported_revision(conn, space, parent.revision_id) is None:
        raise PersistenceIntegrityError("missing vocabulary ancestor")
    positions = {
        row["record_id"]: row["position_override"]
        for row in conn.execute(
            """
        SELECT record_id,position_override FROM dungeonmind.knowledge_record_versions
        WHERE space_id=%s AND kind='assertions' AND end_at IS NULL
    """,
            (space,),
        )
    }
    return plan_vocabulary(
        request=request,
        parent=parent,
        domain=domain,
        profile=profile,
        graph=_export_import(conn, space, step),
        positions=positions,
    )


def prepare_vocabulary(
    database: PostgresDatabase,
    *,
    request: VocabularyRequest,
    domain: DomainContractDescriptor,
    profile: Profile,
) -> VocabularyPlan:
    with database.transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        _owner(conn)
        return _prepare(conn, request, domain, profile)


def _audit_vocabulary(
    conn: Connection[Any], transition: RecordTransition
) -> KnowledgePublicationReceiptV2:
    """Reconstruct the command using both historical intervals, even after rollback."""
    rev = transition.revision
    if (
        not transition.closed
        or transition.closed.keys() != transition.opened.keys()
        or rev.operation_ids
        not in (
            ("vocabulary:v1:" + rev.command_sha256,),
            ("lifecycle:v1:" + rev.command_sha256,),
        )
    ):
        raise PersistenceIntegrityError("unsupported record replacement")
    edits = _surviving_pairs(conn, rev, transition.event_id)
    if len(edits) != rev.closed:
        raise PersistenceIntegrityError("incomplete vocabulary pairs")
    request = VocabularyRequest(
        schema_version=(
            "dm_record_lifecycle_v1"
            if rev.operation_ids[0].startswith("lifecycle:")
            else "dm_record_vocabulary_v1"
        ),
        space_id=rev.space_id,
        parent_revision_id=rev.parent_revision_id,
        publication_id=transition.receipt.publication_id,
        created_at=rev.created_at,
        edits=tuple(edits),
    )
    if canonical_sha256(request.model_dump(mode="json")) != rev.command_sha256:
        raise PersistenceIntegrityError("vocabulary command mismatch")
    return transition.receipt


def _surviving_pairs(
    conn: Connection[Any], rev: RecordRevision, step: int
) -> list[TermEdit | LifecycleEdit]:
    edits: list[TermEdit | LifecycleEdit] = []
    for row in conn.execute(
        """
        SELECT a.record_id,a.body AS old,b.body AS new
        FROM dungeonmind.knowledge_record_versions a
        JOIN dungeonmind.knowledge_record_versions b
          ON a.space_id=b.space_id AND a.kind=b.kind AND a.record_id=b.record_id
          AND a.end_at=b.start_at AND a.position_override IS NOT DISTINCT FROM b.position_override
        WHERE a.space_id=%s AND a.kind='assertions' AND a.end_at=%s
        ORDER BY a.record_id COLLATE "C"
    """,
        (rev.space_id, step),
    ):
        old, new = row["old"], row["new"]
        if rev.operation_ids[0].startswith("lifecycle:"):
            edit: LifecycleEdit | TermEdit = LifecycleEdit(
                assertion_id=row["record_id"],
                before_sha256=canonical_sha256(old),
                replacement=new["metadata"]["lifecycle"],
            )
        else:
            term = old["value"]["kind"] == "term_ref"
            edit = TermEdit(
                assertion_id=row["record_id"],
                before_sha256=canonical_sha256(old),
                field="term" if term else "relationship",
                replacement=new["value"]["term"] if term else new["predicate"],
                reverse=old["subject_entity_id"] != new["subject_entity_id"],
            )
        _replace(old, edit, None)
        if old != new:
            raise PersistenceIntegrityError("vocabulary pair changed additional facts")
        edits.append(edit)
    return edits


def _audit_retired_vocabulary(
    conn: Connection[Any], child: RecordRevision, step: int, receipt: KnowledgePublicationReceiptV2
) -> None:
    """Only inside the retirement audit, after checking the original receipt.

    A deletion removes both intervals for a dependent assertion. Require exact
    surviving pairs and rely on the authenticated checkpoint residuals for
    erasures. Never produce a publication proof from this audit.
    """
    from .record_append import _endpoints

    opened, closed = _endpoints(conn, child.space_id, step, child.opened, child.closed)
    if (
        child.opened != child.closed
        or child.operation_ids
        not in (
            ("vocabulary:v1:" + child.command_sha256,),
            ("lifecycle:v1:" + child.command_sha256,),
        )
        or len(opened) > child.opened
        or opened.keys() != closed.keys()
        or any(kind != "assertions" for kind, _ in opened)
    ):
        raise PersistenceIntegrityError("invalid retired vocabulary endpoints")
    if len(opened) == child.opened:
        child.verify_change(expected_id=child.revision_id, opened=opened, closed=closed)
        _audit_vocabulary(conn, RecordTransition(receipt, child, opened, closed, step))
    elif len(_surviving_pairs(conn, child, step)) != len(opened):
        raise PersistenceIntegrityError("invalid retired vocabulary pairs")


def publish_vocabulary(
    database: PostgresDatabase,
    *,
    request: VocabularyRequest,
    domain: DomainContractDescriptor,
    profile: Profile,
    intent: RecordPublicationIntent,
) -> KnowledgePublicationReceiptV2:
    if (
        request.space_id != intent.space_id
        or request.publication_id != intent.publication_id
        or canonical_sha256(request.model_dump(mode="json")) != intent.command_sha256
    ):
        raise PersistenceIntegrityError("unreviewed vocabulary request")

    def prepare(conn: Connection[Any], parent: KnowledgeRevision | RecordRevision) -> RecordAppend:
        plan = _prepare(conn, request, domain, profile)
        rows = tuple(("assertions", r.assertion_id, r.body_json) for r in plan.replacements)
        return RecordAppend(plan.revision, rows, lambda *_: None)

    def replace(conn: Connection[Any], change: RecordAppend, step: int) -> None:
        space = request.space_id
        positions = {
            row["record_id"]: row["position_override"]
            for row in conn.execute(
                """
            UPDATE dungeonmind.knowledge_record_versions SET end_at=%s
            WHERE space_id=%s AND end_at IS NULL AND kind='assertions' AND record_id=ANY(%s)
            RETURNING record_id,position_override
        """,
                (step, space, [e.assertion_id for e in request.edits]),
            )
        }
        if len(positions) != change.revision.closed:
            raise PersistenceIntegrityError("incomplete vocabulary closure")
        key = sha256_text(space)
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO dungeonmind.knowledge_record_versions
                (space_id,space_key,kind,record_id,start_at,position_override,body)
                VALUES (%s,%s,'assertions',%s,%s,%s,%s::jsonb)
            """,
                [(space, key, k, step, positions[k], body) for _, k, body in change.rows],
            )

    def verify(conn: Connection[Any], transition: RecordTransition) -> None:
        _audit_vocabulary(conn, transition)

    _commit_record_change(
        database,
        intent=intent,
        check_access=_owner,
        expected_parent_revision_id=request.parent_revision_id,
        plan_locked=prepare,
        replace_assertions=replace,
        verify_locked_transition=verify,
    )
    receipt = read_record_append(
        database, intent=intent, check_access=_owner, verify_companion=_audit_vocabulary
    )
    if receipt is None:
        raise PersistenceIntegrityError("missing vocabulary receipt")
    return receipt
