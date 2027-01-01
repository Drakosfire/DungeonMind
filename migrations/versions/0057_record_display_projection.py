"""Retain compact Graph display facts for new assertion versions."""

from alembic import op

revision = "0057_record_display_projection"
down_revision = "0056_record_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        SET LOCAL lock_timeout='5s';

        CREATE TABLE dungeonmind.knowledge_assertion_display_versions (
            space_id text NOT NULL,
            kind text COLLATE "C" NOT NULL DEFAULT 'assertions' CHECK (kind = 'assertions'),
            record_id text COLLATE "C" NOT NULL,
            start_at bigint NOT NULL,
            projection_version smallint NOT NULL DEFAULT 1 CHECK (projection_version = 1),
            projection jsonb NOT NULL CHECK (jsonb_typeof(projection) = 'object'),
            literal_text text,
            PRIMARY KEY (space_id, record_id, start_at),
            FOREIGN KEY (space_id, kind, record_id, start_at)
                REFERENCES dungeonmind.knowledge_record_versions
                    (space_id, kind, record_id, start_at)
        );

        ALTER TABLE dungeonmind.knowledge_assertion_display_versions ENABLE ROW LEVEL SECURITY;
        REVOKE ALL ON TABLE dungeonmind.knowledge_assertion_display_versions FROM PUBLIC;

        CREATE FUNCTION dungeonmind.build_assertion_display_projection_v1(body jsonb)
        RETURNS jsonb LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT SET search_path = pg_catalog
        AS $projection$
            SELECT jsonb_build_object(
                'schema_version', body->'schema_version',
                'subject_entity_id', body->'subject_entity_id',
                'predicate', body->'predicate',
                'value', CASE body#>>'{value,kind}'
                    WHEN 'literal' THEN jsonb_build_object('kind', 'literal')
                    ELSE body->'value'
                END,
                'metadata', (meta - 'domain_metadata' - 'temporal_scope') || jsonb_build_object(
                    'domain_metadata', COALESCE((
                        SELECT jsonb_agg(
                            CASE entry->>'schema'
                                WHEN 'dungeonmind.support:independent_evidence_v1' THEN entry
                                ELSE entry - 'payload' END
                            ORDER BY position
                        )
                        FROM jsonb_array_elements(meta->'domain_metadata')
                            WITH ORDINALITY AS items(entry, position)
                    ), '[]'::jsonb),
                    'temporal_scope', CASE WHEN meta#>>'{temporal_scope,kind}' = 'domain_ref'
                                           THEN (meta->'temporal_scope') - 'payload'
                                           ELSE meta->'temporal_scope' END
                )
            )
            FROM (SELECT body->'metadata' AS meta) AS assertion;
        $projection$;

        CREATE FUNCTION dungeonmind.store_assertion_display_projection()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $projection$
        BEGIN
            IF TG_RELID <> 'dungeonmind.knowledge_record_versions'::regclass
                OR TG_NAME <> 'store_assertion_display_projection'
                OR TG_OP <> 'INSERT' OR TG_LEVEL <> 'ROW' OR TG_WHEN <> 'AFTER'
                OR NEW.kind <> 'assertions' THEN
                RAISE EXCEPTION 'invalid assertion display projection source';
            END IF;

            INSERT INTO dungeonmind.knowledge_assertion_display_versions
                (space_id, record_id, start_at, projection, literal_text)
            VALUES (
                NEW.space_id, NEW.record_id, NEW.start_at,
                dungeonmind.build_assertion_display_projection_v1(NEW.body),
                CASE WHEN NEW.body#>>'{value,kind}' = 'literal'
                    AND jsonb_typeof(NEW.body#>'{value,value}') = 'string'
                    THEN NEW.body#>>'{value,value}' END
            );
            RETURN NULL;
        END;
        $projection$;

        CREATE FUNCTION dungeonmind.remove_assertion_display_projection()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $projection$
        BEGIN
            IF TG_RELID <> 'dungeonmind.knowledge_record_versions'::regclass
                OR TG_NAME <> 'remove_assertion_display_projection'
                OR TG_OP <> 'DELETE' OR TG_LEVEL <> 'ROW' OR TG_WHEN <> 'BEFORE'
                OR OLD.kind <> 'assertions' THEN
                RAISE EXCEPTION 'invalid assertion display projection removal';
            END IF;

            DELETE FROM dungeonmind.knowledge_assertion_display_versions
            WHERE space_id=OLD.space_id AND record_id=OLD.record_id AND start_at=OLD.start_at;
            RETURN OLD;
        END;
        $projection$;

        REVOKE ALL ON FUNCTION dungeonmind.build_assertion_display_projection_v1(jsonb) FROM PUBLIC;
        REVOKE ALL ON FUNCTION dungeonmind.store_assertion_display_projection() FROM PUBLIC;
        REVOKE ALL ON FUNCTION dungeonmind.remove_assertion_display_projection() FROM PUBLIC;
        CREATE TRIGGER store_assertion_display_projection
            AFTER INSERT ON dungeonmind.knowledge_record_versions FOR EACH ROW
            WHEN (NEW.kind = 'assertions')
            EXECUTE FUNCTION dungeonmind.store_assertion_display_projection();
        CREATE TRIGGER remove_assertion_display_projection
            BEFORE DELETE ON dungeonmind.knowledge_record_versions FOR EACH ROW
            WHEN (OLD.kind = 'assertions')
            EXECUTE FUNCTION dungeonmind.remove_assertion_display_projection();
    """)


def downgrade() -> None:
    op.execute("""
        SET LOCAL lock_timeout='5s';
        DROP TRIGGER remove_assertion_display_projection ON dungeonmind.knowledge_record_versions;
        DROP TRIGGER store_assertion_display_projection ON dungeonmind.knowledge_record_versions;
        DROP FUNCTION dungeonmind.remove_assertion_display_projection();
        DROP FUNCTION dungeonmind.store_assertion_display_projection();
        DROP FUNCTION dungeonmind.build_assertion_display_projection_v1(jsonb);
        DROP TABLE dungeonmind.knowledge_assertion_display_versions;
    """)
