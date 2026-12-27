"""Make versioned records the only active native Graph storage."""

from alembic import op

revision = "0054_record_only_storage"
down_revision = "0053_direct_record_retirement"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The earlier operator cutover may already have installed the constraint.
    # Replace and validate it atomically under the same lock used for the default.
    op.execute("""
        SET LOCAL lock_timeout = '5s';
        SET LOCAL statement_timeout = '30s';
        SET LOCAL row_security = off;

        ALTER TABLE dungeonmind.knowledge_graph_storage
            DROP CONSTRAINT IF EXISTS graph_storage_record_only,
            ALTER COLUMN record_backed SET DEFAULT true,
            ADD CONSTRAINT graph_storage_record_only CHECK (record_backed);

        DROP TRIGGER IF EXISTS select_genesis_storage ON dungeonmind.knowledge_graph_storage;
        DROP FUNCTION IF EXISTS dungeonmind.select_genesis_storage();
    """)


def downgrade() -> None:
    # Restore 0053's registration behavior without changing any stored Graphs.
    op.execute("""
        ALTER TABLE dungeonmind.knowledge_graph_storage
            DROP CONSTRAINT graph_storage_record_only,
            ALTER COLUMN record_backed SET DEFAULT false;

        CREATE FUNCTION dungeonmind.select_genesis_storage() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NEW.space_key = current_setting('dungeonmind.record_genesis_key', true)
                AND current_user = 'dungeonmind_deletion_guard' THEN
                NEW.record_backed := true;
            END IF;
            RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.select_genesis_storage() FROM PUBLIC;
        CREATE TRIGGER select_genesis_storage
            BEFORE INSERT ON dungeonmind.knowledge_graph_storage
            FOR EACH ROW EXECUTE FUNCTION dungeonmind.select_genesis_storage();
    """)
