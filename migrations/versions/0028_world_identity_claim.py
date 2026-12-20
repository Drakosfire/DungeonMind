"""Serialize first space creation against permanent World retirement."""

from alembic import op

revision = "0028_world_identity_claim"
down_revision = "0027_deletion_guard_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A snapshot check cannot see a concurrent retirement of an absent key.
    # Both writers must compete on one unique index, including older clients.
    op.execute("""
        LOCK TABLE dungeonmind.worlds, dungeonmind.knowledge_spaces,
                   dungeonmind.knowledge_deletion_receipts
            IN SHARE ROW EXCLUSIVE MODE;
        CREATE TABLE dungeonmind.world_identity_claim (
            space_key text NOT NULL,
            legacy boolean NOT NULL,
            retired boolean NOT NULL,
            PRIMARY KEY (space_key, legacy)
        );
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
              OR NOT has_schema_privilege(guard,'dungeonmind','USAGE')
              OR NOT EXISTS (
                SELECT FROM pg_proc WHERE oid='dungeonmind.prevent_deleted_identity()'::regprocedure
                    AND proowner=guard AND prosecdef
            ) THEN
                RAISE EXCEPTION 'unsafe deletion guard owner';
            END IF;
            IF EXISTS (
                SELECT FROM pg_class c, aclexplode(c.relacl) a
                WHERE c.oid='dungeonmind.world_identity_claim'::regclass AND a.grantee<>c.relowner
            ) THEN
                RAISE EXCEPTION 'unexpected World identity grants';
            END IF;
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_deletion_receipts
                WHERE space_key IS DISTINCT FROM receipt->>'space_key'
                   OR target_kind IS DISTINCT FROM receipt->>'target_kind'
                   OR target_key IS DISTINCT FROM receipt->>'target_key'
                   OR (target_kind='world' AND target_key<>space_key)
            ) THEN
                RAISE EXCEPTION 'deletion receipt identity drift';
            END IF;
        END $check$;

        INSERT INTO dungeonmind.world_identity_claim
        SELECT encode(sha256(convert_to(space_id,'UTF8')),'hex'), false, false
        FROM dungeonmind.knowledge_spaces
        UNION ALL
        SELECT encode(sha256(convert_to(world_id,'UTF8')),'hex'), true, false
        FROM dungeonmind.worlds
        UNION ALL
        SELECT space_key, legacy, true FROM dungeonmind.knowledge_deletion_receipts
        CROSS JOIN (VALUES (true), (false)) AS namespaces(legacy)
        WHERE target_kind='world';

        CREATE FUNCTION dungeonmind.claim_space_identity() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        DECLARE
            is_legacy boolean := TG_TABLE_NAME='worlds';
            previous_id text;
            next_id text;
        BEGIN
            IF current_user <> 'dungeonmind_deletion_guard' OR TG_TABLE_SCHEMA <> 'dungeonmind'
                OR TG_LEVEL <> 'ROW' OR TG_WHEN <> 'AFTER' OR TG_NAME <> 'space_identity'
                OR TG_TABLE_NAME NOT IN
                    ('worlds','knowledge_spaces','knowledge_deletion_receipts') THEN
                RAISE EXCEPTION 'invalid space identity guard';
            END IF;
            IF TG_TABLE_NAME='knowledge_deletion_receipts' THEN
                IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'invalid receipt operation'; END IF;
                IF NEW.space_key IS DISTINCT FROM NEW.receipt->>'space_key'
                    OR NEW.target_kind IS DISTINCT FROM NEW.receipt->>'target_kind'
                    OR NEW.target_key IS DISTINCT FROM NEW.receipt->>'target_key'
                    OR (NEW.target_kind='world' AND NEW.target_key<>NEW.space_key) THEN
                    RAISE EXCEPTION 'deletion receipt identity drift';
                END IF;
                IF NEW.target_kind='world' THEN
                    -- Live legacy and native records may coexist. Retirement
                    -- excludes both namespaces in the same statement.
                    INSERT INTO dungeonmind.world_identity_claim VALUES
                        (NEW.space_key, false, true), (NEW.space_key, true, true);
                END IF;
                RETURN NULL;
            END IF;
            IF is_legacy THEN
                previous_id := OLD.world_id;
                next_id := NEW.world_id;
            ELSE
                previous_id := OLD.space_id;
                next_id := NEW.space_id;
            END IF;
            IF TG_OP='UPDATE' AND previous_id=next_id THEN RETURN NULL; END IF;
            IF TG_OP IN ('UPDATE','DELETE') THEN
                DELETE FROM dungeonmind.world_identity_claim WHERE NOT retired
                    AND legacy=is_legacy
                    AND space_key=encode(sha256(convert_to(previous_id,'UTF8')),'hex');
                IF NOT FOUND THEN RAISE EXCEPTION 'missing live space claim'; END IF;
            END IF;
            IF TG_OP<>'DELETE' THEN
                INSERT INTO dungeonmind.world_identity_claim VALUES
                    (encode(sha256(convert_to(next_id,'UTF8')),'hex'), is_legacy, false);
            END IF;
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.claim_space_identity() FROM PUBLIC;
        DO $check$ BEGIN
            IF EXISTS (
                SELECT FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f',p.proowner))) a
                WHERE p.oid='dungeonmind.claim_space_identity()'::regprocedure
                    AND a.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected space identity guard execute grant';
            END IF;
        END $check$;

        CREATE TRIGGER space_identity AFTER INSERT OR UPDATE OR DELETE
            ON dungeonmind.knowledge_spaces
            FOR EACH ROW EXECUTE FUNCTION dungeonmind.claim_space_identity();
        CREATE TRIGGER space_identity AFTER INSERT OR UPDATE OR DELETE
            ON dungeonmind.worlds
            FOR EACH ROW EXECUTE FUNCTION dungeonmind.claim_space_identity();
        CREATE TRIGGER space_identity AFTER INSERT ON dungeonmind.knowledge_deletion_receipts
            FOR EACH ROW EXECUTE FUNCTION dungeonmind.claim_space_identity();
        GRANT SELECT, INSERT, DELETE ON dungeonmind.world_identity_claim
            TO dungeonmind_deletion_guard;
        GRANT CREATE ON SCHEMA dungeonmind TO dungeonmind_deletion_guard;
        ALTER FUNCTION dungeonmind.claim_space_identity() OWNER TO dungeonmind_deletion_guard;
        REVOKE CREATE ON SCHEMA dungeonmind FROM dungeonmind_deletion_guard;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.worlds, dungeonmind.knowledge_spaces,
                   dungeonmind.knowledge_deletion_receipts
            IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts)
                OR EXISTS (SELECT FROM dungeonmind.world_identity_claim WHERE retired) THEN
                RAISE EXCEPTION 'cannot downgrade permanent deletion authority';
            END IF;
        END $$;
        DROP TRIGGER space_identity ON dungeonmind.worlds;
        DROP TRIGGER space_identity ON dungeonmind.knowledge_spaces;
        DROP TRIGGER space_identity ON dungeonmind.knowledge_deletion_receipts;
        ALTER FUNCTION dungeonmind.claim_space_identity() OWNER TO CURRENT_USER;
        DROP FUNCTION dungeonmind.claim_space_identity();
        DROP TABLE dungeonmind.world_identity_claim;
    """)
