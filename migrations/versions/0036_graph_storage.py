"""Register native graph storage under a separate owner-controlled authority."""

from alembic import op

revision = "0036_graph_storage"
down_revision = "0035_record_guard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_spaces IN SHARE ROW EXCLUSIVE MODE;
        CREATE TABLE dungeonmind.knowledge_graph_storage (
            space_id text PRIMARY KEY REFERENCES dungeonmind.knowledge_spaces(space_id),
            space_key text NOT NULL UNIQUE CHECK (
                space_key=encode(sha256(convert_to(space_id,'UTF8')),'hex')
            ),
            record_backed boolean NOT NULL DEFAULT false,
            CONSTRAINT graph_storage_format UNIQUE (space_id,record_backed),
            CONSTRAINT graph_storage_activation_pending CHECK (NOT record_backed)
        );

        INSERT INTO dungeonmind.knowledge_graph_storage(space_id, space_key)
            SELECT space_id, encode(sha256(convert_to(space_id,'UTF8')),'hex')
            FROM dungeonmind.knowledge_spaces;

        -- Keep deletion explicit. An ordinary writer may lock the space
        -- but cannot change its storage or remove a registered record space.
        CREATE FUNCTION dungeonmind.register_graph_storage() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        BEGIN
            IF current_user <> 'dungeonmind_deletion_guard'
                OR TG_RELID <> 'dungeonmind.knowledge_spaces'::regclass
                OR TG_LEVEL <> 'ROW' OR NOT (
                    (TG_NAME='register_graph_storage' AND TG_WHEN='AFTER'
                        AND TG_OP IN ('INSERT','UPDATE'))
                    OR (TG_NAME='release_graph_storage' AND TG_WHEN='BEFORE'
                        AND TG_OP IN ('UPDATE','DELETE'))
                ) THEN
                RAISE EXCEPTION 'invalid graph storage registrar';
            END IF;
            IF TG_OP='UPDATE' AND OLD.space_id=NEW.space_id THEN RETURN NEW; END IF;
            IF TG_WHEN='BEFORE' THEN
                DELETE FROM dungeonmind.knowledge_graph_storage
                    WHERE space_id=OLD.space_id AND NOT record_backed;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'missing snapshot storage or record space still active';
                END IF;
                IF TG_OP='DELETE' THEN RETURN OLD; END IF;
                RETURN NEW;
            END IF;
            INSERT INTO dungeonmind.knowledge_graph_storage(space_id, space_key)
                VALUES (NEW.space_id,encode(sha256(convert_to(NEW.space_id,'UTF8')),'hex'));
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.register_graph_storage() FROM PUBLIC;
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
                RAISE EXCEPTION 'unsafe graph storage registrar';
            END IF;
            IF EXISTS (
                SELECT FROM pg_class c, aclexplode(c.relacl) a
                WHERE c.oid='dungeonmind.knowledge_graph_storage'::regclass
                  AND a.grantee<>c.relowner
            ) OR EXISTS (
                SELECT FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f',p.proowner))) a
                WHERE p.oid='dungeonmind.register_graph_storage()'::regprocedure
                    AND a.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected graph storage privileges';
            END IF;
        END $check$;
        CREATE TRIGGER register_graph_storage AFTER INSERT OR UPDATE OF space_id
            ON dungeonmind.knowledge_spaces FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.register_graph_storage();
        CREATE TRIGGER release_graph_storage BEFORE DELETE OR UPDATE OF space_id
            ON dungeonmind.knowledge_spaces FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.register_graph_storage();
        GRANT INSERT(space_id,space_key), SELECT(space_id,record_backed), DELETE
            ON dungeonmind.knowledge_graph_storage
            TO dungeonmind_deletion_guard;
        GRANT CREATE ON SCHEMA dungeonmind TO dungeonmind_deletion_guard;
        ALTER FUNCTION dungeonmind.register_graph_storage() OWNER TO dungeonmind_deletion_guard;
        REVOKE CREATE ON SCHEMA dungeonmind FROM dungeonmind_deletion_guard;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_spaces, dungeonmind.knowledge_graph_storage
            IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_spaces s
                FULL JOIN dungeonmind.knowledge_graph_storage g USING(space_id)
                WHERE s.space_id IS NULL OR g.record_backed IS DISTINCT FROM false
            ) OR EXISTS (
                SELECT FROM dungeonmind.knowledge_revisions WHERE graph_payload IS NULL
            ) THEN
                RAISE EXCEPTION 'cannot discard missing or active graph storage';
            END IF;
        END $$;
        DROP TRIGGER release_graph_storage ON dungeonmind.knowledge_spaces;
        DROP TRIGGER register_graph_storage ON dungeonmind.knowledge_spaces;
        ALTER FUNCTION dungeonmind.register_graph_storage() OWNER TO CURRENT_USER;
        DROP FUNCTION dungeonmind.register_graph_storage() RESTRICT;
        DROP TABLE dungeonmind.knowledge_graph_storage RESTRICT;
    """)
