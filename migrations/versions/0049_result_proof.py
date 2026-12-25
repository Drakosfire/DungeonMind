"""Retain a checked binding proof when converting legacy prospective results."""

from alembic import op

revision = "0049_result_proof"
down_revision = "0048_record_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE dungeonmind.knowledge_prospective_publication_results
        ADD COLUMN conversion_sha256 text CHECK (conversion_sha256 ~ '^[0-9a-f]{64}$')
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_prospective_publication_results IN ACCESS EXCLUSIVE MODE;
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM dungeonmind.knowledge_prospective_publication_results
                     WHERE conversion_sha256 IS NOT NULL) THEN
            RAISE EXCEPTION 'reverse record conversion before removing result proofs';
          END IF;
        END $$;
        ALTER TABLE dungeonmind.knowledge_prospective_publication_results
        DROP COLUMN conversion_sha256
    """)
