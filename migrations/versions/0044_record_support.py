"""Locate open spans and evidence users before withdrawing relationship support."""

from alembic import op

revision = "0044_record_support"
down_revision = "0043_record_literal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX native_current_source ON dungeonmind.knowledge_record_versions
            USING gin ((body->'source_artifact_id') jsonb_path_ops,
                       (body->'source_revision_id') jsonb_path_ops)
            WHERE kind='evidence' AND end_at IS NULL;
        CREATE INDEX native_current_support ON dungeonmind.knowledge_record_versions
            USING gin ((coalesce(body->'evidence_ref_ids','[]'::jsonb) ||
                        coalesce(body#>'{metadata,evidence_ref_ids}','[]'::jsonb))
                       jsonb_path_ops)
            WHERE kind IN ('entities','aliases','assertions') AND end_at IS NULL;
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX dungeonmind.native_current_support;
        DROP INDEX dungeonmind.native_current_source;
    """)
