"""Find current string candidates by Unicode word or punctuation overlap."""

import json
import unicodedata
from collections.abc import Callable

from alembic import op

revision = "0046_record_words"
down_revision = "0045_record_string_history"
branch_labels = None
depends_on = None


def _ranges(member: Callable[[str], bool]) -> str:
    """Freeze the upgrading interpreter's character classes, independent of SQL locale."""
    spans = []
    start = None
    for n in range(0x110001):
        if n < 0x110000 and member(chr(n)):
            if start is None:
                start = n
        elif start is not None:
            spans.append(f"[{start},{n})")
            start = None
    return "{" + ",".join(spans) + "}"


def upgrade() -> None:
    mapping = {c: c.casefold() for c in map(chr, range(0x110000)) if c.casefold() != c}
    word = _ranges(lambda c: c.isalnum() or c == "_")
    space = _ranges(str.isspace)
    op.execute(f"""
        CREATE FUNCTION dungeonmind.record_word_policy() RETURNS text
        LANGUAGE SQL IMMUTABLE PARALLEL SAFE SET search_path=pg_catalog
        AS $$ SELECT 'python-casefold-words-v1/{unicodedata.unidata_version}'::text $$;

        CREATE FUNCTION dungeonmind.record_word_keys(world text, predicate text, value text)
        RETURNS bytea[] LANGUAGE SQL IMMUTABLE PARALLEL SAFE STRICT SET search_path=pg_catalog
        AS $body$
            WITH folded AS (
                SELECT string_agg(coalesce($map${json.dumps(mapping)}$map$::jsonb ->> ch, ch),
                                  '' ORDER BY ord) AS v
                FROM unnest(string_to_array(value,NULL)) WITH ORDINALITY AS u(ch,ord)
            ), characters AS (
                SELECT ch, ord, ascii(ch) <@ '{word}'::int4multirange AS is_word,
                       ascii(ch) <@ '{space}'::int4multirange AS is_space
                FROM folded, unnest(string_to_array(v,NULL)) WITH ORDINALITY AS u(ch,ord)
            ), runs AS (
                SELECT *, count(*) FILTER (WHERE NOT is_word) OVER (ORDER BY ord) AS boundary
                FROM characters
            ), tokens AS (
                SELECT string_agg(ch,'' ORDER BY ord) AS token
                FROM runs WHERE NOT is_space GROUP BY boundary, is_word
            )
            SELECT ARRAY(
                SELECT DISTINCT sha256(sha256(convert_to(world,'UTF8')) ||
                                       sha256(convert_to(predicate,'UTF8')) ||
                                       convert_to(token,'UTF8')) AS key
                FROM tokens ORDER BY key
            )
        $body$;

        CREATE FUNCTION dungeonmind.record_string_words(world text, body jsonb)
        RETURNS bytea[] LANGUAGE SQL IMMUTABLE PARALLEL SAFE STRICT SET search_path=pg_catalog
        AS $body$
            SELECT CASE WHEN body#>>'{{value,kind}}'='literal'
                              AND jsonb_typeof(body#>'{{value,value}}')='string'
                        THEN dungeonmind.record_word_keys(
                            world, body->>'predicate', body#>>'{{value,value}}')
                        ELSE ARRAY[]::bytea[] END
        $body$;

        CREATE INDEX native_current_words ON dungeonmind.knowledge_record_versions
            USING gin (dungeonmind.record_string_words(space_id, body))
            WITH (fastupdate=off)
            WHERE kind='assertions' AND end_at IS NULL;
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX dungeonmind.native_current_words;
        DROP FUNCTION dungeonmind.record_string_words(text,jsonb);
        DROP FUNCTION dungeonmind.record_word_keys(text,text,text);
        DROP FUNCTION dungeonmind.record_word_policy();
    """)
