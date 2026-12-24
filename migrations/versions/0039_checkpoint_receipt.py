"""Route explicitly parented checkpoint receipts through a restricted structural check."""

from alembic import op

revision = "0039_checkpoint_receipt"
down_revision = "0038_receipt_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_deletion_receipts IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
                WHERE t.tgrelid='dungeonmind.knowledge_deletion_receipts'::regclass
                  AND t.tgname='discard_record_import' AND t.tgtype=5
                  AND t.tgenabled='O' AND t.tgqual IS NULL
                  AND t.tgfoid='dungeonmind.discard_record_import()'::regprocedure
                  AND p.proowner='dungeonmind_deletion_guard'::regrole AND p.prosecdef
            ) THEN
                RAISE EXCEPTION 'missing or unsafe record discard guard';
            END IF;
        END $$;

        ALTER TABLE dungeonmind.knowledge_deletion_receipts
            ADD COLUMN checkpoint_parent_revision_id text,
            ADD CONSTRAINT native_checkpoint_receipt CHECK (
                checkpoint_parent_revision_id IS NULL OR (
                    checkpoint_parent_revision_id ~ '^rev:[0-9a-f]{32}$'
                    AND target_kind IN ('entity','assertion')
                    AND allocation_key IS NULL AND artifact_key IS NULL
                    AND target_key ~ '^[0-9a-f]{64}$' AND fingerprint ~ '^[0-9a-f]{64}$'
                    AND receipt @> jsonb_build_object(
                        'target_kind',target_kind,'target_key',target_key,'space_key',space_key,
                        'allocation_key',NULL,'artifact_key',NULL)
                    AND receipt #>> '{receipt,result_revision_id}' ~ '^rev:[0-9a-f]{32}$'
                ) IS TRUE
            );

        CREATE FUNCTION dungeonmind.check_checkpoint_receipt() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        BEGIN
            -- PostgreSQL checks EXECUTE when installing a trigger. Check it
            -- again for the actual writer, even with table-wide INSERT.
            IF NOT has_function_privilege(current_user,
                    'dungeonmind.check_checkpoint_receipt()','EXECUTE') THEN
                RAISE EXCEPTION 'checkpoint receipt permission required'
                    USING ERRCODE='insufficient_privilege';
            END IF;
            PERFORM 1
            FROM dungeonmind.knowledge_graph_storage g
            JOIN dungeonmind.knowledge_heads h USING(space_id)
            JOIN dungeonmind.knowledge_revisions r
              ON r.space_id=g.space_id AND r.revision_id=h.head_revision_id
            JOIN dungeonmind.knowledge_revisions p
              ON p.space_id=g.space_id AND p.revision_id=r.parent_revision_id
            JOIN dungeonmind.knowledge_head_events e
              ON e.space_id=g.space_id AND e.target_revision_id=r.revision_id
            WHERE g.space_key=NEW.space_key AND g.record_backed
              AND r.record_backed AND p.record_backed
              AND r.revision_id=NEW.receipt #>> '{receipt,result_revision_id}'
              AND p.revision_id=NEW.checkpoint_parent_revision_id
              AND p.retired_payload_sha256=r.graph_payload_sha256
              AND r.retired_payload_sha256 IS NULL
              AND r.schema_version='dm_knowledge_revision_v1'
              AND e.previous_revision_id=p.revision_id AND e.event_kind='publish'
              AND e.occurred_at=r.created_at AND h.updated_at=r.created_at
              AND jsonb_array_length(r.revision_payload->'operation_ids')=3
              AND r.revision_payload #>> '{operation_ids,0}' =
                    'permanent-delete:' || NEW.operation_id::text
              AND r.revision_payload #>> '{operation_ids,1}' ~ '^record-decision:v1:[0-9a-f]{64}$'
              AND r.revision_payload #>> '{operation_ids,2}' ~ '^record-residuals:v1:[0-9a-f]{64}$'
            FOR UPDATE OF h,p,r;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'missing or inconsistent deletion checkpoint';
            END IF;
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.check_checkpoint_receipt() FROM PUBLIC;
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM pg_proc p, aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                WHERE p.oid='dungeonmind.check_checkpoint_receipt()'::regprocedure
                  AND a.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected checkpoint receipt privileges';
            END IF;
        END $$;
        CREATE TRIGGER check_checkpoint_receipt AFTER INSERT
            ON dungeonmind.knowledge_deletion_receipts FOR EACH ROW
            WHEN (NEW.checkpoint_parent_revision_id IS NOT NULL)
            EXECUTE FUNCTION dungeonmind.check_checkpoint_receipt();
        CREATE OR REPLACE TRIGGER discard_record_import AFTER INSERT
            ON dungeonmind.knowledge_deletion_receipts FOR EACH ROW
            WHEN (NEW.checkpoint_parent_revision_id IS NULL)
            EXECUTE FUNCTION dungeonmind.discard_record_import();
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_deletion_receipts IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_deletion_receipts
                WHERE checkpoint_parent_revision_id IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'cannot discard checkpoint receipt history';
            END IF;
        END $$;
        CREATE OR REPLACE TRIGGER discard_record_import AFTER INSERT
            ON dungeonmind.knowledge_deletion_receipts FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.discard_record_import();
        DROP TRIGGER check_checkpoint_receipt ON dungeonmind.knowledge_deletion_receipts;
        DROP FUNCTION dungeonmind.check_checkpoint_receipt() RESTRICT;
        ALTER TABLE dungeonmind.knowledge_deletion_receipts
            DROP CONSTRAINT native_checkpoint_receipt,
            DROP COLUMN checkpoint_parent_revision_id RESTRICT;
    """)
