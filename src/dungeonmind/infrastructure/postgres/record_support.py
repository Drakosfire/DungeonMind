"""Internal exclusivity check. The caller must authorize and verify the original records."""

from typing import Any

from psycopg import Connection

_SPANS = """
    SELECT record_id FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind='evidence' AND end_at IS NULL
      AND (body->'source_artifact_id') @> to_jsonb(%(artifact)s::text)
      AND (body->'source_revision_id') @> to_jsonb(%(revision)s::text)
    LIMIT 2
"""

_USERS = """
    SELECT kind,record_id FROM dungeonmind.knowledge_record_versions
    WHERE space_id=%(space)s AND kind IN ('entities','aliases','assertions') AND end_at IS NULL
      AND (coalesce(body->'evidence_ref_ids','[]'::jsonb) ||
           coalesce(body#>'{metadata,evidence_ref_ids}','[]'::jsonb))
          @> jsonb_build_array(%(reference)s::text)
    LIMIT 2
"""


def _exclusive_record_support(
    conn: Connection[Any],
    *,
    space_id: str,
    source_artifact_id: str,
    source_revision_id: str,
    evidence_ref_id: str,
    assertion_id: str,
) -> bool:
    """Require exactly one open evidence record and one open user of that record.

    Only use under a stable World head. Check all users, including hidden ones.
    This does not prove the edge's identity, admission or unchanged contents.
    """
    spans = conn.execute(
        _SPANS, {"space": space_id, "artifact": source_artifact_id, "revision": source_revision_id}
    ).fetchall()
    if spans != [{"record_id": evidence_ref_id}]:
        return False
    users = conn.execute(_USERS, {"space": space_id, "reference": evidence_ref_id}).fetchall()
    return users == [{"kind": "assertions", "record_id": assertion_id}]
