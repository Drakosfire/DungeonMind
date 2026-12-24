"""Index existing native publication positions without renumbering history."""

from alembic import op

revision = "0030_native_revision_positions"
down_revision = "0029_deletion_decision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Never infer order from timestamps or manufacture events for missing history.
    # Block publishers while checking the chain and installing its keys.
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_revisions, dungeonmind.knowledge_heads,
                   dungeonmind.knowledge_head_events IN SHARE ROW EXCLUSIVE MODE;
        DO $check$
        BEGIN
            IF EXISTS (
                WITH ordered AS (
                    SELECT space_id, event_id, event_kind, previous_revision_id,
                           target_revision_id,
                           lag(target_revision_id) OVER chain AS prior,
                           lead(event_id) OVER chain AS following
                    FROM dungeonmind.knowledge_head_events
                    WINDOW chain AS (PARTITION BY space_id ORDER BY event_id)
                )
                SELECT FROM ordered e
                FULL JOIN dungeonmind.knowledge_revisions r
                  ON r.space_id=e.space_id AND r.revision_id=e.target_revision_id
                LEFT JOIN dungeonmind.knowledge_heads h ON h.space_id=e.space_id
                WHERE e.event_id IS NULL OR r.revision_id IS NULL
                   OR e.event_kind <> 'publish'
                   OR e.previous_revision_id IS DISTINCT FROM e.prior
                   OR r.parent_revision_id IS DISTINCT FROM e.prior
                   OR (e.following IS NULL AND (
                          h.head_revision_id IS DISTINCT FROM e.target_revision_id
                          OR r.retired_payload_sha256 IS NOT NULL
                   ))
            ) THEN
                RAISE EXCEPTION 'native publication history cannot be assigned exact positions';
            END IF;
        END $check$;

        ALTER TABLE dungeonmind.knowledge_head_events
            ADD CONSTRAINT native_position_per_revision UNIQUE (space_id, target_revision_id),
            ADD CONSTRAINT native_position_per_parent
                UNIQUE NULLS NOT DISTINCT (space_id, previous_revision_id),
            ADD CONSTRAINT native_space_position UNIQUE (space_id, event_id);
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE dungeonmind.knowledge_head_events
            DROP CONSTRAINT native_space_position,
            DROP CONSTRAINT native_position_per_parent,
            DROP CONSTRAINT native_position_per_revision;
    """)
