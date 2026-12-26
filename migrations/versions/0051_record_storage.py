"""Allow maintenance to select record storage without switching any World."""

from alembic import op

revision = "0051_record_storage"
down_revision = "0050_record_alias"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0036 owns registration and 0037 binds each revision to that choice.
    # Retain the snapshot default and all existing ownership and grants.
    op.execute("""
        ALTER TABLE dungeonmind.knowledge_graph_storage
            DROP CONSTRAINT graph_storage_activation_pending;
        ALTER TABLE dungeonmind.knowledge_revisions
            DROP CONSTRAINT native_record_activation_pending;
    """)


def downgrade() -> None:
    # Validating the original constraints under lock also prevents a concurrent
    # conversion from racing the downgrade. Never rewrite data to make it fit.
    op.execute("""
        ALTER TABLE dungeonmind.knowledge_graph_storage
            ADD CONSTRAINT graph_storage_activation_pending CHECK (NOT record_backed);
        ALTER TABLE dungeonmind.knowledge_revisions
            ADD CONSTRAINT native_record_activation_pending
            CHECK (schema_version <> 'dm_knowledge_revision_v2' AND graph_payload IS NOT NULL);
    """)
