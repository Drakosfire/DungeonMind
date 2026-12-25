"""Find strings asserted about a selected subject at a publication event."""

from alembic import op

revision = "0045_record_string_history"
down_revision = "0044_record_support"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX native_string_history ON dungeonmind.knowledge_record_versions
            ((body->>'subject_entity_id') COLLATE "C", space_id, start_at)
            WHERE kind='assertions' AND body#>>'{value,kind}'='literal'
              AND jsonb_typeof(body#>'{value,value}')='string';
    """)


def downgrade() -> None:
    op.execute("DROP INDEX dungeonmind.native_string_history")
