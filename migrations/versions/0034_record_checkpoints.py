"""Allow full-digest headers and retired append proofs behind the activation fence."""

from alembic import op

revision = "0034_record_checkpoints"
down_revision = "0033_admission_spans"
branch_labels = None
depends_on = None

# The 0032 snapshot shape remains unchanged while the fence is in place.
_SNAPSHOT = "graph_payload IS NOT NULL"
_CHECKPOINT = """(
    graph_payload IS NOT NULL OR (
        graph_payload_sha256 ~ '^[0-9a-f]{64}$'
        AND record_fingerprint ~ '^[0-9a-f]{64}$'
        AND revision_id ~ '^rev:[0-9a-f]{32}$'
        AND revision_payload @> jsonb_build_object(
            'schema_version',schema_version,'space_id',space_id,
            'parent_revision_id',parent_revision_id,'graph_schema',graph_schema,
            'revision_id',revision_id,'graph_payload_sha256',graph_payload_sha256)
    )
)"""


def _replace_checks(*, checkpoints: bool) -> None:
    v1 = _CHECKPOINT if checkpoints else _SNAPSHOT
    v2 = "TRUE" if checkpoints else "retired_payload_sha256 IS NULL"
    fence = "AND graph_payload IS NOT NULL" if checkpoints else ""
    op.execute(f"""
        ALTER TABLE dungeonmind.knowledge_revisions
            DROP CONSTRAINT native_revision_proof,
            DROP CONSTRAINT native_record_activation_pending,
            ADD CONSTRAINT native_record_activation_pending
                CHECK (schema_version <> 'dm_knowledge_revision_v2' {fence}),
            ADD CONSTRAINT native_revision_proof CHECK ((
                (schema_version='dm_knowledge_revision_v1'
                    AND {v1} AND graph_payload_sha256 IS NOT NULL)
                OR
                (schema_version='dm_knowledge_revision_v2'
                    AND graph_payload IS NULL AND graph_payload_sha256 IS NULL
                    AND {v2} AND parent_revision_id IS NOT NULL
                    AND parent_revision_id <> revision_id
                    AND record_fingerprint ~ '^[0-9a-f]{{64}}$'
                    AND revision_id='rev:' || left(record_fingerprint,32)
                    AND revision_payload @> jsonb_build_object(
                        'schema_version',schema_version, 'space_id',space_id,
                        'parent_revision_id',parent_revision_id, 'graph_schema',graph_schema)
                    AND jsonb_typeof(revision_payload->'command_sha256')='string'
                    AND jsonb_typeof(revision_payload->'change_sha256')='string'
                    AND revision_payload->>'change_sha256' ~ '^[0-9a-f]{{64}}$'
                    AND revision_payload->>'command_sha256' ~ '^[0-9a-f]{{64}}$')
            ) IS TRUE)
    """)


def upgrade() -> None:
    _replace_checks(checkpoints=True)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_revisions IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM dungeonmind.knowledge_revisions WHERE graph_payload IS NULL)
            THEN
                RAISE EXCEPTION 'cannot downgrade record-backed history';
            END IF;
        END $$;
    """)
    _replace_checks(checkpoints=False)
