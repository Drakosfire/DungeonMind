"""Index current literal candidates under an explicit Python Unicode policy."""

import json
import unicodedata

from alembic import op

revision = "0043_record_literal"
down_revision = "0042_record_endpoints"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Freeze the upgrading interpreter's tables in the function definition.
    # The index and its semantics travel together through pg_dump/restore.
    mapping = {c: c.casefold() for c in map(chr, range(0x110000)) if c.casefold() != c}
    strip = " || ".join(f"chr({i})" for i in range(0x110000) if chr(i).isspace())
    op.execute(f"""
        DO $check$
        BEGIN
            IF current_setting('server_encoding') <> 'UTF8' THEN
                RAISE EXCEPTION 'record literal index requires UTF8';
            END IF;
        END $check$;

        CREATE FUNCTION dungeonmind.record_literal_policy() RETURNS text
        LANGUAGE SQL IMMUTABLE PARALLEL SAFE SET search_path=pg_catalog
        AS $$ SELECT 'python-strip-casefold-v1/{unicodedata.unidata_version}'::text $$;

        CREATE FUNCTION dungeonmind.record_literal_key(predicate text, value text) RETURNS bytea
        LANGUAGE SQL IMMUTABLE PARALLEL SAFE STRICT SET search_path=pg_catalog
        AS $body$
            SELECT sha256(convert_to(predicate, 'UTF8')) ||
                   sha256(convert_to(CASE WHEN octet_length(v) = char_length(v)
                     THEN translate(v, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
                     ELSE coalesce((
                        SELECT string_agg(coalesce(
                            $mapping${json.dumps(mapping)}$mapping$::jsonb ->> ch,
                            ch), '' ORDER BY ord)
                        FROM unnest(string_to_array(v,NULL)) WITH ORDINALITY AS u(ch,ord)
                     ), '')
                   END, 'UTF8'))
            FROM (SELECT btrim(value, {strip}) AS v) AS trimmed
        $body$;

        CREATE INDEX native_current_literal ON dungeonmind.knowledge_record_versions
            (dungeonmind.record_literal_key(body->>'predicate', body#>>'{{value,value}}'), space_id)
            WHERE kind='assertions' AND end_at IS NULL
              AND body#>>'{{value,kind}}'='literal'
              AND jsonb_typeof(body#>'{{value,value}}')='string';
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX dungeonmind.native_current_literal;
        DROP FUNCTION dungeonmind.record_literal_key(text,text);
        DROP FUNCTION dungeonmind.record_literal_policy();
    """)
