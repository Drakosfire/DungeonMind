"""Select record storage only when first registering a specifically requested space."""

from alembic import op

revision = "0052_record_genesis"
down_revision = "0051_record_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The ordinary writer cannot update registration. Its request is scoped
    # to one space and is only observed during creation by the registrar.
    op.execute("""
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


def downgrade() -> None:
    # Existing registrations remain valid on 0051.
    op.execute("""
        DROP TRIGGER select_genesis_storage ON dungeonmind.knowledge_graph_storage;
        DROP FUNCTION dungeonmind.select_genesis_storage();
    """)
