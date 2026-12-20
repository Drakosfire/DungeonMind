"""One permanent outcome per operation and per purge, including older receipt writers."""

from alembic import op

revision = "0029_deletion_decision"
down_revision = "0028_world_identity_claim"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_deletion_receipts IN SHARE ROW EXCLUSIVE MODE;
        ALTER TABLE dungeonmind.knowledge_deletion_receipts
            ADD CONSTRAINT receipt_purge_identity CHECK (
                jsonb_typeof(receipt #> '{receipt,purge_id}') IS NOT DISTINCT FROM 'string'
                AND purge_id IS NOT DISTINCT FROM (receipt #>> '{receipt,purge_id}')
            );
        CREATE TABLE dungeonmind.deletion_decision (
            operation_id uuid PRIMARY KEY,
            purge_id text NOT NULL UNIQUE,
            committed boolean NOT NULL DEFAULT false,
            cancellation jsonb,
            fingerprint text,
            CHECK (
                (committed AND cancellation IS NULL AND fingerprint IS NULL)
                OR (NOT committed AND cancellation IS NOT NULL AND fingerprint IS NOT NULL
                    AND fingerprint ~ '^[0-9a-f]{64}$'
                    AND cancellation @> jsonb_build_object(
                        'schema_version','dm_deletion_cancellation_v1',
                        'operation_id',operation_id::text,'purge_id',purge_id)
                    AND jsonb_typeof(cancellation->'request_sha256') IS NOT DISTINCT FROM 'string'
                    AND jsonb_typeof(cancellation->'preview_sha256') IS NOT DISTINCT FROM 'string'
                    AND cancellation->>'request_sha256' ~ '^[0-9a-f]{64}$'
                    AND cancellation->>'preview_sha256' ~ '^[0-9a-f]{64}$')
            )
        );
        INSERT INTO dungeonmind.deletion_decision(operation_id,purge_id,committed)
            SELECT operation_id,purge_id,true FROM dungeonmind.knowledge_deletion_receipts;
        CREATE TRIGGER protect_deletion_decision BEFORE UPDATE OR DELETE
            ON dungeonmind.deletion_decision FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.protect_deletion_receipt();

        -- AFTER INSERT excludes even writers that do not consult cancellation
        -- state. A uniqueness collision rolls back the entire native change.
        CREATE FUNCTION dungeonmind.commit_deletion_decision() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        BEGIN
            IF current_user <> 'dungeonmind_deletion_guard'
                OR TG_RELID <> 'dungeonmind.knowledge_deletion_receipts'::regclass
                OR TG_NAME <> 'commit_deletion_decision' OR TG_OP <> 'INSERT'
                OR TG_LEVEL <> 'ROW' OR TG_WHEN <> 'AFTER' THEN
                RAISE EXCEPTION 'invalid deletion decision guard';
            END IF;
            INSERT INTO dungeonmind.deletion_decision(operation_id,purge_id,committed)
                VALUES (NEW.operation_id,NEW.purge_id,true);
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.commit_deletion_decision() FROM PUBLIC;
        DO $check$
        DECLARE guard oid := 'dungeonmind_deletion_guard'::regrole;
        BEGIN
            IF EXISTS (
                SELECT FROM pg_roles WHERE oid=guard AND
                (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
                 OR rolbypassrls OR rolinherit OR rolname=current_user)
            ) OR EXISTS (
                SELECT FROM pg_auth_members WHERE member=guard
                    OR (roleid=guard AND member<>current_user::regrole)
            ) OR has_schema_privilege(guard,'dungeonmind','CREATE')
              OR NOT has_schema_privilege(guard,'dungeonmind','USAGE') THEN
                RAISE EXCEPTION 'unsafe deletion guard owner';
            END IF;
            IF EXISTS (
                SELECT FROM pg_class c, aclexplode(c.relacl) a
                WHERE c.oid='dungeonmind.deletion_decision'::regclass AND a.grantee<>c.relowner
            ) OR EXISTS (
                SELECT FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f',p.proowner))) a
                WHERE p.oid='dungeonmind.commit_deletion_decision()'::regprocedure
                    AND a.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected deletion decision privileges';
            END IF;
        END $check$;
        CREATE TRIGGER commit_deletion_decision AFTER INSERT
            ON dungeonmind.knowledge_deletion_receipts FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.commit_deletion_decision();
        GRANT INSERT(operation_id,purge_id,committed) ON dungeonmind.deletion_decision
            TO dungeonmind_deletion_guard;
        GRANT CREATE ON SCHEMA dungeonmind TO dungeonmind_deletion_guard;
        ALTER FUNCTION dungeonmind.commit_deletion_decision() OWNER TO dungeonmind_deletion_guard;
        REVOKE CREATE ON SCHEMA dungeonmind FROM dungeonmind_deletion_guard;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_deletion_receipts, dungeonmind.deletion_decision
            IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM dungeonmind.deletion_decision)
                OR EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts) THEN
                RAISE EXCEPTION 'cannot downgrade permanent deletion decisions';
            END IF;
        END $$;
        DROP TRIGGER commit_deletion_decision ON dungeonmind.knowledge_deletion_receipts;
        ALTER FUNCTION dungeonmind.commit_deletion_decision() OWNER TO CURRENT_USER;
        DROP FUNCTION dungeonmind.commit_deletion_decision();
        DROP TABLE dungeonmind.deletion_decision;
        ALTER TABLE dungeonmind.knowledge_deletion_receipts DROP CONSTRAINT receipt_purge_identity;
    """)
