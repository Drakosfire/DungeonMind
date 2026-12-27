"""Retire record registrations without inserting a temporary snapshot registration."""

from alembic import op

revision = "0053_direct_record_retirement"
down_revision = "0052_record_genesis"
branch_labels = None
depends_on = None


def _register_function(*, direct: bool) -> None:
    release_trigger = (
        "TG_NAME IN ('release_graph_storage','release_record_graph_storage')"
        if direct
        else "TG_NAME='release_graph_storage'"
    )
    unregister = (
        """
                IF TG_NAME='release_record_graph_storage' AND TG_OP='DELETE'
                    AND EXISTS (
                        SELECT FROM dungeonmind.knowledge_graph_storage
                        WHERE space_id=OLD.space_id AND record_backed
                    ) THEN
                    PERFORM dungeonmind.release_record_world(OLD.space_id);
                    DELETE FROM dungeonmind.knowledge_graph_storage WHERE space_id=OLD.space_id;
                ELSE
                    DELETE FROM dungeonmind.knowledge_graph_storage
                        WHERE space_id=OLD.space_id AND NOT record_backed;
                END IF;
        """
        if direct
        else """
                DELETE FROM dungeonmind.knowledge_graph_storage
                    WHERE space_id=OLD.space_id AND NOT record_backed;
        """
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION dungeonmind.register_graph_storage() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        BEGIN
            IF current_user <> 'dungeonmind_deletion_guard'
                OR TG_RELID <> 'dungeonmind.knowledge_spaces'::regclass
                OR TG_LEVEL <> 'ROW' OR NOT (
                    (TG_NAME='register_graph_storage' AND TG_WHEN='AFTER'
                        AND TG_OP IN ('INSERT','UPDATE'))
                    OR ({release_trigger} AND TG_WHEN='BEFORE'
                        AND TG_OP IN ('UPDATE','DELETE'))
                ) THEN
                RAISE EXCEPTION 'invalid graph storage registrar';
            END IF;
            IF TG_OP='UPDATE' AND OLD.space_id=NEW.space_id THEN RETURN NEW; END IF;
            IF TG_WHEN='BEFORE' THEN
                {unregister}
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
    """)


def _release_function(*, direct: bool) -> None:
    # Existing Core hosts still call this check before deleting the space.
    unregister = (
        """
            IF NOT EXISTS (
                SELECT FROM dungeonmind.knowledge_graph_storage
                WHERE space_id=world_id AND record_backed
            ) THEN
                RAISE EXCEPTION 'missing record registration';
            END IF;
        """
        if direct
        else """
            DELETE FROM dungeonmind.knowledge_graph_storage
                WHERE space_id=world_id AND record_backed;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'missing record registration';
            END IF;
            INSERT INTO dungeonmind.knowledge_graph_storage(space_id,space_key)
                VALUES (world_id,key);
        """
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION dungeonmind.release_record_world(world_id text) RETURNS void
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
            {unregister}
        END $$;
    """)


def upgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_spaces, dungeonmind.knowledge_graph_storage
            IN SHARE ROW EXCLUSIVE MODE;
        DROP TRIGGER release_graph_storage ON dungeonmind.knowledge_spaces;
    """)
    _register_function(direct=True)
    _release_function(direct=True)
    # Evaluate EXECUTE privilege as the DELETE caller, before the registrar
    # enters its security-definer role. The deferred retirement guard still
    # requires the original permanent claims and receipt at commit.
    op.execute("""
        CREATE TRIGGER release_graph_storage BEFORE DELETE OR UPDATE OF space_id
            ON dungeonmind.knowledge_spaces FOR EACH ROW
            WHEN (NOT has_function_privilege(
                current_user,'dungeonmind.release_record_world(text)','EXECUTE'
            ))
            EXECUTE FUNCTION dungeonmind.register_graph_storage();
        CREATE TRIGGER release_record_graph_storage BEFORE DELETE OR UPDATE OF space_id
            ON dungeonmind.knowledge_spaces FOR EACH ROW
            WHEN (has_function_privilege(
                current_user,'dungeonmind.release_record_world(text)','EXECUTE'
            ))
            EXECUTE FUNCTION dungeonmind.register_graph_storage();
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_spaces, dungeonmind.knowledge_graph_storage
            IN SHARE ROW EXCLUSIVE MODE;
        DROP TRIGGER release_record_graph_storage ON dungeonmind.knowledge_spaces;
        DROP TRIGGER release_graph_storage ON dungeonmind.knowledge_spaces;
    """)
    _register_function(direct=False)
    _release_function(direct=False)
    op.execute("""
        CREATE TRIGGER release_graph_storage BEFORE DELETE OR UPDATE OF space_id
            ON dungeonmind.knowledge_spaces FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.register_graph_storage();
    """)
