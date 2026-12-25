"""Find assertion search candidates at current and historical events."""

import unicodedata

from alembic import op

revision = "0048_record_search"
down_revision = "0047_record_entity_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Core tokens are [a-z0-9]+ after Python lower(), independent of DB
    # locale. Check the only non-ASCII lowerings into that alphabet before
    # installing an immutable index. The dot after İ ends its token.
    alphabet = set("abcdefghijklmnopqrstuvwxyz0123456789")
    special = {
        c: c.lower() for c in map(chr, range(128, 0x110000)) if alphabet.intersection(c.lower())
    }
    if special != {"İ": "i\u0307", "\u212a": "k"}:
        raise RuntimeError("unsupported Unicode search token mapping")
    op.execute(f"""
        CREATE FUNCTION dungeonmind.record_search_policy() RETURNS text
        LANGUAGE SQL IMMUTABLE PARALLEL SAFE SET search_path=pg_catalog
        AS $$ SELECT 'python-lower-ascii-v1/{unicodedata.unidata_version}'::text $$;
    """)
    op.execute("""
        CREATE FUNCTION dungeonmind.record_search_keys(world text, body jsonb)
        RETURNS bytea[] LANGUAGE SQL IMMUTABLE PARALLEL SAFE STRICT SET search_path=pg_catalog
        AS $body$
            WITH terms AS (
                SELECT 'p' || (body->>'predicate') AS term
                UNION ALL
                SELECT 't' || (body#>>'{value,term}') WHERE body#>>'{value,kind}'='term_ref'
                UNION ALL
                SELECT 'w' || match[1]
                FROM regexp_matches(
                    translate(replace(body#>>'{value,value}', 'İ', 'i '),
                              'ABCDEFGHIJKLMNOPQRSTUVWXYZ\u212a','abcdefghijklmnopqrstuvwxyzk')
                        COLLATE "C", '[a-z0-9]+', 'g'
                ) AS m(match)
                WHERE body#>>'{value,kind}'='literal'
                  AND jsonb_typeof(body#>'{value,value}')='string'
            )
            SELECT ARRAY(
                SELECT DISTINCT sha256(sha256(convert_to(world,'UTF8')) ||
                                       convert_to(term,'UTF8')) AS key
                FROM terms WHERE term IS NOT NULL ORDER BY key
            )
        $body$;

        CREATE INDEX native_assertion_search ON dungeonmind.knowledge_record_versions
            USING gin (dungeonmind.record_search_keys(space_id, body))
            WITH (fastupdate=off) WHERE kind='assertions';
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX dungeonmind.native_assertion_search;
        DROP FUNCTION dungeonmind.record_search_keys(text,jsonb);
        DROP FUNCTION dungeonmind.record_search_policy();
    """)
