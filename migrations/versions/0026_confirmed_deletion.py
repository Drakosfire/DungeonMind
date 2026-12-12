"""Irreversible native deletion receipts, retired payloads and identity fences."""

from alembic import op

revision = "0026_confirmed_deletion"
down_revision = "0025_native_span_terms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE dungeonmind.knowledge_deletion_receipts (
            operation_id uuid PRIMARY KEY,
            purge_id text NOT NULL UNIQUE,
            space_key text NOT NULL,
            target_kind text NOT NULL
                CHECK (target_kind IN ('world','entity','assertion','pdf_revision')),
            target_key text NOT NULL,
            allocation_key text UNIQUE,
            artifact_key text,
            receipt jsonb NOT NULL,
            fingerprint text NOT NULL,
            UNIQUE (space_key, target_kind, target_key)
        );
        CREATE INDEX deletion_original_allocation
        ON dungeonmind.knowledge_deletion_receipts ((receipt->>'allocation_key'));
        CREATE INDEX deletion_original_space
        ON dungeonmind.knowledge_deletion_receipts ((receipt->>'space_key'));
        CREATE FUNCTION dungeonmind.protect_deletion_receipt()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'permanent deletion receipts are append-only';
        END $$;
        CREATE TRIGGER protect_deletion_receipt BEFORE UPDATE OR DELETE
        ON dungeonmind.knowledge_deletion_receipts
        FOR EACH ROW EXECUTE FUNCTION dungeonmind.protect_deletion_receipt();
        ALTER TABLE dungeonmind.knowledge_revisions
            ADD COLUMN retired_payload_sha256 text
                CHECK (retired_payload_sha256 ~ '^[0-9a-f]{64}$');
    """)
    # Protect even older writers and implicit space creation. A conflict on
    # knowledge_spaces must resolve before checking a previously deleted ID.
    op.execute("""
        CREATE FUNCTION dungeonmind.prevent_deleted_identity()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE sk text := encode(sha256(convert_to(NEW.space_id,'UTF8')),'hex');
        BEGIN
            -- A damaged lookup column must not hide the fence. Check both
            -- space identities before filtering by any target kind or key.
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_deletion_receipts d
                WHERE (d.space_key=sk OR d.receipt->>'space_key'=sk)
                  AND (d.space_key IS DISTINCT FROM d.receipt->>'space_key'
                    OR d.target_kind IS DISTINCT FROM d.receipt->>'target_kind'
                    OR d.target_key IS DISTINCT FROM d.receipt->>'target_key')
            ) THEN
                RAISE EXCEPTION 'deletion receipt identity drift';
            END IF;
            IF TG_TABLE_NAME = 'knowledge_spaces' THEN
                IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts
                           WHERE space_key=sk AND target_kind='world') THEN
                    RAISE EXCEPTION 'deleted space identity';
                END IF;
            ELSIF TG_TABLE_NAME = 'knowledge_space_provisioning_receipts' THEN
                IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts
                           WHERE allocation_key=encode(
                               sha256(convert_to(NEW.allocation_id,'UTF8')),'hex')
                              OR receipt->>'allocation_key'=encode(
                               sha256(convert_to(NEW.allocation_id,'UTF8')),'hex')) THEN
                    RAISE EXCEPTION 'deleted allocation identity';
                END IF;
            ELSIF TG_TABLE_NAME IN ('knowledge_native_pdf_sources',
                                   'knowledge_native_source_admissions') THEN
                IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts d
                           WHERE d.space_key=sk AND d.target_kind='pdf_revision'
                           AND d.target_key=encode(
                               sha256(convert_to(NEW.source_revision_id,'UTF8')),'hex')) THEN
                    RAISE EXCEPTION 'deleted PDF admission';
                END IF;
                IF TG_TABLE_NAME='knowledge_native_source_admissions' THEN
                    IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts d
                               WHERE d.space_key=sk AND d.target_kind='pdf_revision'
                               AND (d.target_key=encode(sha256(convert_to(
                                   NEW.origin->>'revision_id','UTF8')),'hex')
                                   OR d.artifact_key IS DISTINCT FROM d.receipt->>'artifact_key'
                                   OR d.artifact_key=encode(sha256(convert_to(
                                   NEW.origin->>'object_id','UTF8')),'hex')
                                   OR EXISTS (
                                       SELECT FROM jsonb_array_elements_text(
                                           NEW.source_artifact->'foreign_refs') f
                                       WHERE encode(sha256(convert_to(f,'UTF8')),'hex')
                                           IN (d.target_key,d.artifact_key)
                                   ))) THEN
                        RAISE EXCEPTION 'deleted PDF origin';
                    END IF;
                END IF;
            ELSIF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts
                          WHERE space_key=sk) THEN
                IF EXISTS (
                    SELECT FROM (
                        SELECT 'entity' AS kind, e->>'entity_id' AS id
                        FROM jsonb_array_elements(NEW.graph_payload->'entities') e
                        UNION ALL
                        SELECT 'entity', alias_row->>'entity_id'
                        FROM jsonb_array_elements(NEW.graph_payload->'aliases') alias_row
                        UNION ALL
                        SELECT 'entity', a->>'subject_entity_id'
                        FROM jsonb_array_elements(NEW.graph_payload->'assertions') a
                        UNION ALL
                        SELECT 'entity', a->'value'->>'entity_id'
                        FROM jsonb_array_elements(NEW.graph_payload->'assertions') a
                        WHERE a->'value'->>'kind'='entity_ref'
                        UNION ALL
                        SELECT 'assertion', a->>'assertion_id'
                        FROM jsonb_array_elements(NEW.graph_payload->'assertions') a
                    ) ids JOIN dungeonmind.knowledge_deletion_receipts d
                    ON d.space_key=sk AND d.target_kind=ids.kind
                    AND d.target_key=encode(sha256(convert_to(ids.id,'UTF8')),'hex')
                ) THEN
                    RAISE EXCEPTION 'deleted graph identity';
                END IF;
                IF EXISTS (
                    SELECT FROM jsonb_array_elements(NEW.graph_payload->'evidence') e
                    JOIN dungeonmind.knowledge_deletion_receipts d
                    ON d.space_key=sk AND d.target_kind='pdf_revision'
                    AND (d.target_key=encode(sha256(convert_to(
                         e->>'source_revision_id','UTF8')),'hex')
                        OR d.artifact_key IS DISTINCT FROM d.receipt->>'artifact_key'
                        OR d.artifact_key=encode(sha256(convert_to(
                         e->>'source_artifact_id','UTF8')),'hex')
                        OR EXISTS (
                            SELECT FROM regexp_matches(e->>'source_locator',
                                'srev:[0-9a-f]{64}', 'g') AS token(parts)
                            WHERE d.target_key=encode(sha256(convert_to(
                                token.parts[1], 'UTF8')),'hex')
                        ))
                ) THEN
                    RAISE EXCEPTION 'deleted PDF evidence';
                END IF;
            END IF;
            RETURN NEW;
        END $$;
    """)
    for table in (
        "knowledge_native_pdf_sources",
        "knowledge_native_source_admissions",
        "knowledge_spaces",
        "knowledge_space_provisioning_receipts",
        "knowledge_revisions",
    ):
        op.execute(f"""
            CREATE TRIGGER deleted_identity AFTER INSERT ON dungeonmind.{table}
            FOR EACH ROW EXECUTE FUNCTION dungeonmind.prevent_deleted_identity()
        """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_deletion_receipts IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts)
                OR EXISTS (SELECT FROM dungeonmind.knowledge_revisions
                           WHERE retired_payload_sha256 IS NOT NULL) THEN
                RAISE EXCEPTION 'cannot downgrade permanent deletion authority';
            END IF;
        END $$;
        DROP TRIGGER deleted_identity ON dungeonmind.knowledge_revisions;
        DROP TRIGGER deleted_identity ON dungeonmind.knowledge_spaces;
        DROP TRIGGER deleted_identity ON dungeonmind.knowledge_native_pdf_sources;
        DROP TRIGGER deleted_identity ON dungeonmind.knowledge_native_source_admissions;
        DROP TRIGGER deleted_identity ON dungeonmind.knowledge_space_provisioning_receipts;
        DROP FUNCTION dungeonmind.prevent_deleted_identity();
        ALTER TABLE dungeonmind.knowledge_revisions DROP COLUMN retired_payload_sha256;
        DROP TABLE dungeonmind.knowledge_deletion_receipts;
        DROP FUNCTION dungeonmind.protect_deletion_receipt();
    """)
