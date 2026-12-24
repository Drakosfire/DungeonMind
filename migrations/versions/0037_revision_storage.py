"""Require every revision to use its space's registered storage format."""

from alembic import op

revision = "0037_revision_storage"
down_revision = "0036_graph_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # All existing bodies are required by 0034. A constant default avoids
    # rewriting their heap. Validate both constraints against existing rows.
    op.execute("""
        ALTER TABLE dungeonmind.knowledge_revisions
            ADD COLUMN record_backed boolean NOT NULL DEFAULT false,
            ADD CONSTRAINT native_revision_storage_shape CHECK (
                record_backed = (graph_payload IS NULL)
            ),
            ADD CONSTRAINT native_revision_storage FOREIGN KEY (space_id,record_backed)
                REFERENCES dungeonmind.knowledge_graph_storage(space_id,record_backed)
                DEFERRABLE INITIALLY DEFERRED;

        CREATE FUNCTION dungeonmind.revision_storage_format() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            NEW.record_backed := NEW.graph_payload IS NULL;
            RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.revision_storage_format() FROM PUBLIC;
        CREATE TRIGGER revision_storage_format
            BEFORE INSERT OR UPDATE OF graph_payload, record_backed
            ON dungeonmind.knowledge_revisions FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.revision_storage_format();
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_revisions, dungeonmind.knowledge_graph_storage
            IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_graph_storage WHERE record_backed
            ) OR EXISTS (
                SELECT FROM dungeonmind.knowledge_revisions
                WHERE record_backed OR graph_payload IS NULL
            ) THEN
                RAISE EXCEPTION 'cannot remove storage constraint from a record-backed World';
            END IF;
        END $$;
        DROP TRIGGER revision_storage_format ON dungeonmind.knowledge_revisions;
        DROP FUNCTION dungeonmind.revision_storage_format() RESTRICT;
        ALTER TABLE dungeonmind.knowledge_revisions
            DROP CONSTRAINT native_revision_storage,
            DROP CONSTRAINT native_revision_storage_shape,
            DROP COLUMN record_backed RESTRICT;
    """)
