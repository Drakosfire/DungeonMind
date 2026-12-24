"""Bind record-backed PDF erasure to a surviving, unchanged graph head."""

from alembic import op

revision = "0040_record_pdf_receipt"
down_revision = "0039_checkpoint_receipt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_deletion_receipts IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF 2 <> (
                SELECT count(*) FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
                WHERE t.tgrelid='dungeonmind.knowledge_deletion_receipts'::regclass
                  AND t.tgtype=5 AND t.tgenabled='O' AND t.tgqual IS NOT NULL AND (
                    (t.tgname='discard_record_import'
                     AND t.tgfoid='dungeonmind.discard_record_import()'::regprocedure
                     AND p.proowner='dungeonmind_deletion_guard'::regrole AND p.prosecdef)
                    OR (t.tgname='check_checkpoint_receipt'
                     AND t.tgfoid='dungeonmind.check_checkpoint_receipt()'::regprocedure
                     AND NOT p.prosecdef))
            ) THEN
                RAISE EXCEPTION 'missing or unsafe record receipt guards';
            END IF;
        END $$;

        ALTER TABLE dungeonmind.knowledge_deletion_receipts
            ADD COLUMN pdf_head_revision_id text,
            ADD CONSTRAINT native_record_pdf_receipt CHECK (
                pdf_head_revision_id IS NULL OR (
                    checkpoint_parent_revision_id IS NULL
                    AND pdf_head_revision_id ~ '^rev:[0-9a-f]{32}$'
                    AND target_kind='pdf_revision' AND allocation_key IS NULL
                    AND artifact_key ~ '^[0-9a-f]{64}$' AND target_key ~ '^[0-9a-f]{64}$'
                    AND fingerprint ~ '^[0-9a-f]{64}$'
                    AND receipt @> jsonb_build_object(
                        'target_kind',target_kind,'target_key',target_key,'space_key',space_key,
                        'allocation_key',NULL,'artifact_key',artifact_key)
                    AND receipt #>> '{receipt,result_revision_id}'=pdf_head_revision_id
                ) IS TRUE
            );

        CREATE FUNCTION dungeonmind.check_record_pdf_receipt() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        DECLARE world text;
        BEGIN
            IF NOT has_function_privilege(current_user,
                    'dungeonmind.check_record_pdf_receipt()','EXECUTE')
               OR NOT has_table_privilege(current_user,
                    'dungeonmind.knowledge_native_pdf_sources','DELETE') THEN
                RAISE EXCEPTION 'PDF receipt permission required'
                    USING ERRCODE='insufficient_privilege';
            END IF;
            SELECT g.space_id INTO world
            FROM dungeonmind.knowledge_graph_storage g
            JOIN dungeonmind.knowledge_heads h USING(space_id)
            JOIN dungeonmind.knowledge_revisions r
              ON r.space_id=g.space_id AND r.revision_id=h.head_revision_id
            JOIN dungeonmind.knowledge_head_events e
              ON e.space_id=g.space_id AND e.target_revision_id=r.revision_id
            WHERE g.space_key=NEW.space_key AND g.record_backed AND r.record_backed
              AND r.revision_id=NEW.pdf_head_revision_id AND r.retired_payload_sha256 IS NULL
              AND e.previous_revision_id IS NOT DISTINCT FROM r.parent_revision_id
              AND e.event_kind='publish' AND e.occurred_at=r.created_at
              AND h.updated_at=r.created_at
            FOR UPDATE OF h,r;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'missing or inconsistent PDF receipt head';
            END IF;
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_native_pdf_sources p
                WHERE p.space_id=world AND (
                    NEW.target_key=encode(sha256(convert_to(p.source_revision_id,'UTF8')),'hex')
                    OR NEW.artifact_key=encode(sha256(convert_to(
                        p.source_artifact->>'source_artifact_id','UTF8')),'hex'))
            ) THEN
                RAISE EXCEPTION 'PDF identity still present';
            END IF;
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.check_record_pdf_receipt() FROM PUBLIC;
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM pg_proc p, aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                WHERE p.oid='dungeonmind.check_record_pdf_receipt()'::regprocedure
                  AND a.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected PDF receipt privileges';
            END IF;
        END $$;
        CREATE TRIGGER check_record_pdf_receipt AFTER INSERT
            ON dungeonmind.knowledge_deletion_receipts FOR EACH ROW
            WHEN (NEW.pdf_head_revision_id IS NOT NULL)
            EXECUTE FUNCTION dungeonmind.check_record_pdf_receipt();
        CREATE OR REPLACE TRIGGER discard_record_import AFTER INSERT
            ON dungeonmind.knowledge_deletion_receipts FOR EACH ROW
            WHEN (NEW.checkpoint_parent_revision_id IS NULL AND NEW.pdf_head_revision_id IS NULL)
            EXECUTE FUNCTION dungeonmind.discard_record_import();
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_deletion_receipts IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_deletion_receipts
                WHERE pdf_head_revision_id IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'cannot discard record PDF receipt history';
            END IF;
        END $$;
        CREATE OR REPLACE TRIGGER discard_record_import AFTER INSERT
            ON dungeonmind.knowledge_deletion_receipts FOR EACH ROW
            WHEN (NEW.checkpoint_parent_revision_id IS NULL)
            EXECUTE FUNCTION dungeonmind.discard_record_import();
        DROP TRIGGER check_record_pdf_receipt ON dungeonmind.knowledge_deletion_receipts;
        DROP FUNCTION dungeonmind.check_record_pdf_receipt() RESTRICT;
        ALTER TABLE dungeonmind.knowledge_deletion_receipts
            DROP CONSTRAINT native_record_pdf_receipt,
            DROP COLUMN pdf_head_revision_id RESTRICT;
    """)
