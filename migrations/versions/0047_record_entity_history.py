"""Locate a pinned entity's assertions, incoming relationships and aliases."""

from alembic import op

revision = "0047_record_entity_history"
down_revision = "0046_record_words"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Closed versions remain visible to historical reads. Keep the selected
    # identifier first so a generic plan can constrain the index by endpoint.
    op.execute("""
        CREATE INDEX native_subject_history ON dungeonmind.knowledge_record_versions
            ((body->>'subject_entity_id') COLLATE "C", space_id, start_at)
            WHERE kind='assertions';
        CREATE INDEX native_target_history ON dungeonmind.knowledge_record_versions
            ((body#>>'{value,entity_id}') COLLATE "C", space_id, start_at)
            WHERE kind='assertions' AND body#>>'{value,kind}'='entity_ref';
        CREATE INDEX native_alias_history ON dungeonmind.knowledge_record_versions
            ((body->>'entity_id') COLLATE "C", space_id, start_at)
            WHERE kind='aliases';
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX dungeonmind.native_alias_history;
        DROP INDEX dungeonmind.native_target_history;
        DROP INDEX dungeonmind.native_subject_history;
    """)
