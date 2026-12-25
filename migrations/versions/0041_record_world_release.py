"""Permit a record registration to disappear only with permanent World retirement."""

from alembic import op

revision = "0041_record_world_release"
down_revision = "0040_record_pdf_receipt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_spaces, dungeonmind.knowledge_graph_storage,
            dungeonmind.knowledge_deletion_receipts IN SHARE ROW EXCLUSIVE MODE;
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
              OR has_column_privilege(guard,'dungeonmind.knowledge_graph_storage',
                                      'record_backed','UPDATE')
              OR has_any_column_privilege(guard,'dungeonmind.knowledge_deletion_receipts','INSERT')
              OR NOT EXISTS (
                SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
                WHERE t.tgrelid='dungeonmind.knowledge_spaces'::regclass
                  AND t.tgname='release_graph_storage' AND t.tgenabled='O'
                  AND t.tgfoid='dungeonmind.register_graph_storage()'::regprocedure
                  AND p.proowner=guard AND p.prosecdef
              ) THEN
                RAISE EXCEPTION 'unsafe World release guard';
            END IF;
        END $check$;

        CREATE FUNCTION dungeonmind.require_world_retirement() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp
        SET row_security=off AS $$
        BEGIN
            IF current_user <> 'dungeonmind_deletion_guard'
                OR TG_RELID <> 'dungeonmind.knowledge_graph_storage'::regclass
                OR TG_NAME <> 'require_world_retirement' OR TG_OP <> 'DELETE'
                OR TG_LEVEL <> 'ROW' OR TG_WHEN <> 'AFTER' THEN
                RAISE EXCEPTION 'invalid World retirement guard';
            END IF;
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_graph_storage WHERE space_key=OLD.space_key
            ) OR 2 <> (
                SELECT count(*) FROM dungeonmind.world_identity_claim
                WHERE space_key=OLD.space_key AND retired
            ) OR NOT EXISTS (
                SELECT FROM dungeonmind.knowledge_deletion_receipts
                WHERE space_key=OLD.space_key AND target_kind='world' AND target_key=OLD.space_key
                  AND receipt @> jsonb_build_object('space_key',OLD.space_key,
                      'target_kind','world','target_key',OLD.space_key)
            ) THEN
                RAISE EXCEPTION 'incomplete permanent World retirement';
            END IF;
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.require_world_retirement() FROM PUBLIC;
        CREATE CONSTRAINT TRIGGER require_world_retirement
            AFTER DELETE ON dungeonmind.knowledge_graph_storage
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (OLD.record_backed)
            EXECUTE FUNCTION dungeonmind.require_world_retirement();

        CREATE FUNCTION dungeonmind.release_record_world(world_id text) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp
        SET row_security=off AS $$
        DECLARE key text := encode(sha256(convert_to(world_id,'UTF8')),'hex');
        BEGIN
            IF current_user <> 'dungeonmind_deletion_guard'
                OR current_setting('session_replication_role')='replica'
                OR NOT EXISTS (
                    SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
                    WHERE t.tgrelid='dungeonmind.knowledge_graph_storage'::regclass
                      AND t.tgname='require_world_retirement' AND t.tgenabled IN ('O','A')
                      AND t.tgtype=9 AND t.tgdeferrable AND t.tginitdeferred
                      AND t.tgfoid='dungeonmind.require_world_retirement()'::regprocedure
                      AND p.prosecdef AND p.proowner=current_user::regrole
                ) THEN
                RAISE EXCEPTION 'missing World retirement guard';
            END IF;
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_record_versions WHERE space_key=key
            ) THEN
                RAISE EXCEPTION 'World still contains record versions';
            END IF;
            DELETE FROM dungeonmind.knowledge_graph_storage
                WHERE space_id=world_id AND record_backed;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'missing record registration';
            END IF;
            -- The existing space DELETE trigger consumes this empty registration.
            -- The deferred check above forbids committing this intermediate state.
            INSERT INTO dungeonmind.knowledge_graph_storage(space_id,space_key)
                VALUES (world_id,key);
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.release_record_world(text) FROM PUBLIC;
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM pg_proc p, aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                WHERE p.oid IN ('dungeonmind.require_world_retirement()'::regprocedure,
                                'dungeonmind.release_record_world(text)'::regprocedure)
                  AND a.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected World release grants';
            END IF;
        END $$;
        GRANT CREATE ON SCHEMA dungeonmind TO dungeonmind_deletion_guard;
        ALTER FUNCTION dungeonmind.require_world_retirement() OWNER TO dungeonmind_deletion_guard;
        ALTER FUNCTION dungeonmind.release_record_world(text) OWNER TO dungeonmind_deletion_guard;
        REVOKE CREATE ON SCHEMA dungeonmind FROM dungeonmind_deletion_guard;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_graph_storage IN ACCESS EXCLUSIVE MODE;
        DROP TRIGGER require_world_retirement ON dungeonmind.knowledge_graph_storage;
        ALTER FUNCTION dungeonmind.release_record_world(text) OWNER TO CURRENT_USER;
        ALTER FUNCTION dungeonmind.require_world_retirement() OWNER TO CURRENT_USER;
        DROP FUNCTION dungeonmind.release_record_world(text) RESTRICT;
        DROP FUNCTION dungeonmind.require_world_retirement() RESTRICT;
    """)
