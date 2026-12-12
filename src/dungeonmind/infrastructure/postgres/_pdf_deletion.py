"""Exact PDF scope, dependencies, and byte verification under the native writer lock."""

from typing import Any

from psycopg import Connection

from dungeonmind.application.vnext.deletion import DeletionRefused
from dungeonmind.application.vnext.native_source_admission import allocate_native_source_id
from dungeonmind.contracts.vnext.deletion import DeletionRequest
from dungeonmind.contracts.vnext.source import SourceArtifactV3, SourceRevisionV2
from dungeonmind.domain.errors import PersistenceIntegrityError


def check_pdf(
    conn: Connection[Any], request: DeletionRequest, *, lock: bool, host_blockers: dict[str, int]
) -> tuple[str, int]:
    """Match list_public_native_pdf_revisions and verify the exact immutable body."""
    row = conn.execute(
        """
        SELECT p.source_artifact, p.source_revision, p.admission_id,
               octet_length(p.body_bytes) AS n, encode(sha256(p.body_bytes),'hex') AS digest
        FROM dungeonmind.knowledge_native_pdf_sources p
        WHERE p.space_id=%s AND p.source_revision_id=%s
          AND p.source_artifact->>'status'='active'
          AND p.source_artifact->'visibility'->>'kind'='public'
          AND NOT EXISTS (
              SELECT 1 FROM dungeonmind.knowledge_native_source_withdrawals w
              WHERE w.space_id=p.space_id AND w.source_revision_id=p.source_revision_id
          )
    """
        + (" FOR UPDATE OF p" if lock else ""),
        (request.space_id, request.target_id),
    ).fetchone()
    if row is None:
        raise DeletionRefused("unavailable")
    artifact = SourceArtifactV3.model_validate(row["source_artifact"])
    revision = SourceRevisionV2.model_validate(row["source_revision"])
    for kind, identity in (
        ("artifact", artifact.source_artifact_id),
        ("revision", revision.source_revision_id),
    ):
        if identity != allocate_native_source_id(
            space_id=request.space_id,
            admission_id=row["admission_id"],
            identity_kind=kind,
            client_ref="source",
        ):
            raise PersistenceIntegrityError("PDF admission identity drift")
    if (
        artifact.current_revision_id != request.target_id
        or revision.source_revision_id != request.target_id
        or artifact.source_artifact_id != revision.source_artifact_id
        or revision.body_storage != "dungeonmind:native-pdf"
        or revision.content_sha256 != row["digest"]
    ):
        raise PersistenceIntegrityError("PDF source integrity failure")
    if request.content_sha256 != revision.content_sha256:
        raise DeletionRefused("stale_pdf")
    if artifact.foreign_refs:
        raise DeletionRefused("shared_source_bytes")
    _check_dependents(conn, request, artifact.source_artifact_id, host_blockers)
    return artifact.source_artifact_id, row["n"]


def _check_dependents(
    conn: Connection[Any], request: DeletionRequest, artifact: str, host_blockers: dict[str, int]
) -> None:
    # Count identities once across all snapshots, including residual records.
    # A registered region is evidence even before a fact is published.
    row = conn.execute(
        """
        WITH citations AS (
            SELECT admission_id FROM dungeonmind.knowledge_native_source_admissions
            WHERE space_id=%(space)s AND (
                origin->>'revision_id'=%(revision)s OR origin->>'object_id'=%(artifact)s
                OR source_artifact->'foreign_refs' ?| ARRAY[%(revision)s,%(artifact)s]
            )
        ), refs AS (
            SELECT r.revision_id, e->>'evidence_ref_id' AS evidence_id
            FROM dungeonmind.knowledge_revisions r
            CROSS JOIN LATERAL jsonb_array_elements(r.graph_payload->'evidence') e
            WHERE r.space_id=%(space)s AND (
                e->>'source_revision_id'=%(revision)s OR e->>'source_artifact_id'=%(artifact)s
                OR strpos(e->>'source_locator',%(revision)s)>0
            )
        ), graph_citations AS (
            SELECT r.revision_id, ref.evidence_id, a.kind, a.id
            FROM refs ref
            JOIN dungeonmind.knowledge_revisions r ON r.space_id=%(space)s
                AND r.revision_id=ref.revision_id
            CROSS JOIN LATERAL (
                SELECT 'assertion' AS kind, v->>'assertion_id' AS id,
                    v->'metadata'->'evidence_ref_ids' AS ids
                FROM jsonb_array_elements(r.graph_payload->'assertions') v
                UNION ALL
                SELECT 'alias', v->>'alias_id', v->'evidence_ref_ids'
                FROM jsonb_array_elements(r.graph_payload->'aliases') v
            ) a WHERE a.ids ? ref.evidence_id
        )
        SELECT (SELECT count(*) FROM citations) + (SELECT count(*) FROM graph_citations)
                AS dependent_citations,
            (SELECT count(DISTINCT revision_id) FROM refs) AS dependent_revisions,
            (SELECT count(DISTINCT evidence_id) FROM refs) AS graph_evidence,
            (SELECT count(*) FROM dungeonmind.knowledge_publication_receipts p
             WHERE p.space_id=%(space)s AND (
                p.published_revision_id IN (SELECT revision_id FROM refs)
                OR p.publication_id IN (SELECT admission_id FROM citations)
             )) AS publication_dependency
    """,
        {"space": request.space_id, "revision": request.target_id, "artifact": artifact},
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError("missing PDF dependency inventory")
    blockers = {key: count for key, count in row.items() if count}
    for code, count in host_blockers.items():
        blockers[code] = blockers.get(code, 0) + count
    if blockers:
        raise DeletionRefused(next(iter(blockers)), blockers=blockers)


def delete_pdf(conn: Connection[Any], request: DeletionRequest) -> None:
    # The current schema stores private bytea per admission. Never delete by
    # content hash, storage URI, filename, or unqualified source identity.
    result = conn.execute(
        """
        DELETE FROM dungeonmind.knowledge_native_pdf_sources
        WHERE space_id=%s AND source_revision_id=%s
          AND source_revision->>'content_sha256'=%s
          AND encode(sha256(body_bytes),'hex')=%s
    """,
        (request.space_id, request.target_id, request.content_sha256, request.content_sha256),
    )
    if result.rowcount != 1:
        raise PersistenceIntegrityError("PDF deletion no longer exact")
    conn.execute("""
        UPDATE dungeonmind.knowledge_native_source_authority
        SET epoch=epoch+1 WHERE singleton_id=1
    """)
