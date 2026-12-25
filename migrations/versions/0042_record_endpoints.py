"""Find current assertion candidates from either endpoint of a relationship."""

from alembic import op

revision = "0042_record_endpoints"
down_revision = "0041_record_world_release"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Endpoint first keeps a generic plan from scanning an entire World by
    # space_id and applying the requested target IDs only as a filter.
    op.execute("""
        CREATE INDEX native_current_subject ON dungeonmind.knowledge_record_versions
            ((body->>'subject_entity_id') COLLATE "C", space_id)
            WHERE kind='assertions' AND end_at IS NULL;
        CREATE INDEX native_current_target ON dungeonmind.knowledge_record_versions
            ((body#>>'{value,entity_id}') COLLATE "C", space_id)
            WHERE kind='assertions' AND end_at IS NULL
              AND body#>>'{value,kind}'='entity_ref';
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX dungeonmind.native_current_target;
        DROP INDEX dungeonmind.native_current_subject;
    """)
