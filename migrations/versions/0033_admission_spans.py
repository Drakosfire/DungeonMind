"""Find the complete proof set of one native source without scanning other admissions."""

from alembic import op

revision = "0033_admission_spans"
down_revision = "0032_record_proofs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX native_spans_by_admission
        ON dungeonmind.knowledge_native_source_spans (space_id, admission_id)
    """)


def downgrade() -> None:
    op.execute("DROP INDEX dungeonmind.native_spans_by_admission")
