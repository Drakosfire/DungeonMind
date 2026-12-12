"""Durable receipts for native PDF source revision purges."""

from alembic import op

revision = "0026_native_pdf_purge"
down_revision = "0025_native_span_terms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE dungeonmind.knowledge_native_pdf_purges (
            space_id text NOT NULL,
            purge_id text NOT NULL,
            source_artifact_id text NOT NULL,
            source_revision_id text NOT NULL,
            authority_version_before text NOT NULL
                CHECK (authority_version_before ~ '^[0-9a-f]{64}
                CHECK (source_authority_epoch_after > 0),
            receipt_payload jsonb NOT NULL,
            record_fingerprint text NOT NULL
                CHECK (record_fingerprint ~ '^[0-9a-f]{64}$'),
            PRIMARY KEY (space_id, purge_id),
            UNIQUE (space_id, source_revision_id),
            FOREIGN KEY (space_id)
                REFERENCES dungeonmind.knowledge_spaces(space_id)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM dungeonmind.knowledge_native_pdf_purges) THEN
                RAISE EXCEPTION 'cannot downgrade populated native PDF purge receipts';
            END IF;
        END
        $$;
    """)
    op.execute("DROP TABLE dungeonmind.knowledge_native_pdf_purges")
),
            command_sha256 text NOT NULL
                CHECK (command_sha256 ~ '^[0-9a-f]{64}
                CHECK (source_authority_epoch_after > 0),
            receipt_payload jsonb NOT NULL,
            record_fingerprint text NOT NULL
                CHECK (record_fingerprint ~ '^[0-9a-f]{64}$'),
            PRIMARY KEY (space_id, purge_id),
            UNIQUE (space_id, source_revision_id),
            FOREIGN KEY (space_id)
                REFERENCES dungeonmind.knowledge_spaces(space_id)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM dungeonmind.knowledge_native_pdf_purges) THEN
                RAISE EXCEPTION 'cannot downgrade populated native PDF purge receipts';
            END IF;
        END
        $$;
    """)
    op.execute("DROP TABLE dungeonmind.knowledge_native_pdf_purges")
),
            source_authority_epoch_after bigint NOT NULL
                CHECK (source_authority_epoch_after > 0),
            receipt_payload jsonb NOT NULL,
            record_fingerprint text NOT NULL
                CHECK (record_fingerprint ~ '^[0-9a-f]{64}$'),
            PRIMARY KEY (space_id, purge_id),
            UNIQUE (space_id, source_revision_id),
            FOREIGN KEY (space_id)
                REFERENCES dungeonmind.knowledge_spaces(space_id)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM dungeonmind.knowledge_native_pdf_purges) THEN
                RAISE EXCEPTION 'cannot downgrade populated native PDF purge receipts';
            END IF;
        END
        $$;
    """)
    op.execute("DROP TABLE dungeonmind.knowledge_native_pdf_purges")
