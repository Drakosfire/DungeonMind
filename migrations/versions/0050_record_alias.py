"""Find current aliases and fallback display IDs with the same Unicode policy as literal names."""

from alembic import op

revision = "0050_record_alias"
down_revision = "0049_result_proof"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX native_current_alias_name ON dungeonmind.knowledge_record_versions
            (dungeonmind.record_literal_key('identity',
                CASE WHEN kind='entities' THEN record_id ELSE body->>'alias_text' END),space_id)
            WHERE kind IN ('aliases','entities') AND end_at IS NULL
    """)


def downgrade() -> None:
    op.execute("DROP INDEX dungeonmind.native_current_alias_name")
