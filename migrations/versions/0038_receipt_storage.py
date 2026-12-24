"""Keep legacy deletion receipts from discarding authoritative records."""

from alembic import op

revision = "0038_receipt_storage"
down_revision = "0037_revision_storage"
branch_labels = None
depends_on = None


_LOCK = """
    LOCK TABLE dungeonmind.knowledge_deletion_receipts, dungeonmind.knowledge_graph_storage
        IN SHARE ROW EXCLUSIVE MODE;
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
                                  'record_backed','UPDATE') THEN
            RAISE EXCEPTION 'unsafe storage guard';
        END IF;
        IF NOT EXISTS (
            SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
            WHERE t.tgrelid='dungeonmind.knowledge_deletion_receipts'::regclass
              AND t.tgname='discard_record_import' AND t.tgtype=5
              AND t.tgenabled IN ('O','A') AND t.tgqual IS NULL
              AND t.tgfoid='dungeonmind.discard_record_import()'::regprocedure
              AND p.proowner=guard AND p.prosecdef
              AND NOT EXISTS (
                  SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                  WHERE a.grantee<>guard
              )
        ) THEN
            RAISE EXCEPTION 'missing or unsafe record discard guard';
        END IF;
    END $check$;
"""


def _replace(storage_check: str) -> None:
    # Retain the trigger identity, owner and restricted function ACL from 0031.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION dungeonmind.discard_record_import() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        DECLARE active boolean;
        BEGIN
            IF current_user <> 'dungeonmind_deletion_guard'
                OR TG_RELID <> 'dungeonmind.knowledge_deletion_receipts'::regclass
                OR TG_NAME <> 'discard_record_import' OR TG_OP <> 'INSERT'
                OR TG_LEVEL <> 'ROW' OR TG_WHEN <> 'AFTER' THEN
                RAISE EXCEPTION 'invalid record discard guard';
            END IF;
            IF NEW.space_key IS DISTINCT FROM NEW.receipt->>'space_key' THEN
                RAISE EXCEPTION 'deletion receipt identity drift';
            END IF;
            {storage_check}
            DELETE FROM dungeonmind.knowledge_record_versions WHERE space_key=NEW.space_key;
            RETURN NULL;
        END $$;
    """)


def upgrade() -> None:
    op.execute(_LOCK)
    # A row lock requires UPDATE on at least one column. The key is bound
    # to the ID by a CHECK. The guard cannot change the storage format.
    op.execute("""
        GRANT SELECT(space_key), UPDATE(space_key) ON dungeonmind.knowledge_graph_storage
            TO dungeonmind_deletion_guard;
    """)
    _replace("""
        SELECT record_backed INTO active FROM dungeonmind.knowledge_graph_storage
            WHERE space_key=NEW.space_key FOR SHARE;
        IF active THEN
            RAISE EXCEPTION 'legacy receipt cannot discard record-backed history';
        END IF;
        IF NOT FOUND THEN
            -- A World purge removes the registration before its receipt.
            -- Never run the unqualified discard on a missed registration.
            IF NEW.target_kind='world' THEN
                -- The existing unique World identity claim also serializes
                -- absent reservations under repeatable read.
                DELETE FROM dungeonmind.knowledge_record_versions
                    WHERE space_key=NEW.space_key AND NOT EXISTS (
                        SELECT FROM dungeonmind.knowledge_graph_storage
                        WHERE space_key=NEW.space_key
                    );
            ELSIF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'missing storage requires read committed';
            END IF;
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_record_versions WHERE space_key=NEW.space_key
            ) THEN
                RAISE EXCEPTION 'missing storage for deletion receipt';
            END IF;
            RETURN NULL;
        END IF;
    """)


def downgrade() -> None:
    op.execute(_LOCK)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_graph_storage WHERE record_backed
            ) OR EXISTS (
                SELECT FROM dungeonmind.knowledge_revisions WHERE graph_payload IS NULL
            ) THEN
                RAISE EXCEPTION 'cannot restore legacy discard with record-backed history';
            END IF;
        END $$;
        REVOKE SELECT(space_key), UPDATE(space_key) ON dungeonmind.knowledge_graph_storage
            FROM dungeonmind_deletion_guard;
    """)
    _replace("")
