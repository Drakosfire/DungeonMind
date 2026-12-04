"""Store derived literal terms for exact native source spans."""

from alembic import op

revision = "0025_native_span_terms"
down_revision = "0024_selective_read_projection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE dungeonmind.knowledge_native_span_terms (
            space_id text NOT NULL,
            admission_id text NOT NULL,
            span_id text NOT NULL,
            policy text NOT NULL,
            binding_sha256 text NOT NULL CHECK (binding_sha256 ~ '^[0-9a-f]{64}$'),
            terms text[] NOT NULL,
            fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
            PRIMARY KEY (space_id, span_id),
            FOREIGN KEY (space_id, admission_id)
                REFERENCES dungeonmind.knowledge_native_source_admissions(space_id, admission_id)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE dungeonmind.knowledge_native_span_terms")
