"""Disjoint record and snapshot proofs. Activation remains fenced in PostgreSQL."""

from alembic import op

revision = "0032_record_proofs"
down_revision = "0031_native_record_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE dungeonmind.knowledge_revisions
            ADD CONSTRAINT native_record_activation_pending
                CHECK (schema_version <> 'dm_knowledge_revision_v2'),
            ADD CONSTRAINT native_revision_proof CHECK ((
                (schema_version='dm_knowledge_revision_v1'
                    AND graph_payload IS NOT NULL AND graph_payload_sha256 IS NOT NULL)
                OR
                (schema_version='dm_knowledge_revision_v2'
                    AND graph_payload IS NULL AND graph_payload_sha256 IS NULL
                    AND retired_payload_sha256 IS NULL AND parent_revision_id IS NOT NULL
                    AND parent_revision_id <> revision_id
                    AND record_fingerprint ~ '^[0-9a-f]{64}$'
                    AND revision_id='rev:' || left(record_fingerprint,32)
                    AND revision_payload @> jsonb_build_object(
                        'schema_version',schema_version, 'space_id',space_id,
                        'parent_revision_id',parent_revision_id, 'graph_schema',graph_schema)
                    AND jsonb_typeof(revision_payload->'command_sha256')='string'
                    AND jsonb_typeof(revision_payload->'change_sha256')='string'
                    AND revision_payload->>'change_sha256' ~ '^[0-9a-f]{64}$'
                    AND revision_payload->>'command_sha256' ~ '^[0-9a-f]{64}$')
            ) IS TRUE),
            ALTER COLUMN graph_payload DROP NOT NULL,
            ALTER COLUMN graph_payload_sha256 DROP NOT NULL,
            ADD CONSTRAINT native_revision_format UNIQUE (space_id,revision_id,schema_version);

        ALTER TABLE dungeonmind.knowledge_publication_receipts
            ADD COLUMN revision_schema text NOT NULL DEFAULT 'dm_knowledge_revision_v1',
            ADD COLUMN header_sha256 text,
            ADD COLUMN change_sha256 text,
            ADD CONSTRAINT native_publication_proof CHECK ((
                (schema_version='dm_knowledge_publication_receipt_v1'
                    AND revision_schema='dm_knowledge_revision_v1'
                    AND graph_payload_sha256 IS NOT NULL
                    AND header_sha256 IS NULL AND change_sha256 IS NULL)
                OR
                (schema_version='dm_knowledge_publication_receipt_v2'
                    AND revision_schema='dm_knowledge_revision_v2'
                    AND graph_payload_sha256 IS NULL AND expected_parent_revision_id IS NOT NULL
                    AND expected_parent_revision_id <> published_revision_id
                    AND command_sha256 ~ '^[0-9a-f]{64}$'
                    AND header_sha256 ~ '^[0-9a-f]{64}$'
                    AND change_sha256 ~ '^[0-9a-f]{64}$'
                    AND published_revision_id='rev:' || left(header_sha256,32))
            ) IS TRUE),
            ALTER COLUMN graph_payload_sha256 DROP NOT NULL,
            ADD CONSTRAINT native_receipt_revision_format
                FOREIGN KEY (space_id,published_revision_id,revision_schema)
                REFERENCES dungeonmind.knowledge_revisions (space_id,revision_id,schema_version),
            ADD CONSTRAINT native_publication_format
                UNIQUE (space_id,publication_id,schema_version,published_revision_id);

        ALTER TABLE dungeonmind.knowledge_native_source_admissions
            DROP CONSTRAINT knowledge_native_source_admissions_schema_version_check,
            ADD COLUMN publication_schema text NOT NULL
                DEFAULT 'dm_knowledge_publication_receipt_v1',
            ADD CONSTRAINT native_admission_proof CHECK ((
                (schema_version='dm_native_source_admission_receipt_v1'
                    AND publication_schema='dm_knowledge_publication_receipt_v1')
                OR
                (schema_version='dm_native_source_admission_receipt_v2'
                    AND publication_schema='dm_knowledge_publication_receipt_v2'
                    AND receipt_payload @> jsonb_build_object(
                        'schema_version',schema_version,
                        'source_authority_epoch',source_authority_epoch,
                        'source_artifact_id',source_artifact_id,
                        'source_revision_id',source_revision_id,
                        'origin',origin,
                        'publication_receipt',jsonb_build_object(
                            'schema_version',publication_schema,
                            'space_id',space_id, 'publication_id',admission_id,
                            'published_revision_id',published_revision_id,
                            'command_sha256',command_sha256, 'status','published')))
            ) IS TRUE),
            ADD CONSTRAINT native_admission_publication_format
                FOREIGN KEY (space_id,admission_id,publication_schema,published_revision_id)
                REFERENCES dungeonmind.knowledge_publication_receipts
                    (space_id,publication_id,schema_version,published_revision_id);
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_revisions, dungeonmind.knowledge_publication_receipts,
            dungeonmind.knowledge_native_source_admissions IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM dungeonmind.knowledge_revisions
                       WHERE schema_version='dm_knowledge_revision_v2') THEN
                RAISE EXCEPTION 'cannot downgrade persisted record publications';
            END IF;
        END $$;
        ALTER TABLE dungeonmind.knowledge_native_source_admissions
            DROP CONSTRAINT native_admission_publication_format,
            DROP CONSTRAINT native_admission_proof,
            DROP COLUMN publication_schema,
            ADD CONSTRAINT knowledge_native_source_admissions_schema_version_check
                CHECK (schema_version='dm_native_source_admission_receipt_v1');
        ALTER TABLE dungeonmind.knowledge_publication_receipts
            DROP CONSTRAINT native_publication_format,
            DROP CONSTRAINT native_receipt_revision_format,
            DROP CONSTRAINT native_publication_proof,
            ALTER COLUMN graph_payload_sha256 SET NOT NULL,
            DROP COLUMN revision_schema, DROP COLUMN header_sha256, DROP COLUMN change_sha256;
        ALTER TABLE dungeonmind.knowledge_revisions
            DROP CONSTRAINT native_revision_format,
            DROP CONSTRAINT native_revision_proof,
            DROP CONSTRAINT native_record_activation_pending,
            ALTER COLUMN graph_payload SET NOT NULL,
            ALTER COLUMN graph_payload_sha256 SET NOT NULL;
    """)
