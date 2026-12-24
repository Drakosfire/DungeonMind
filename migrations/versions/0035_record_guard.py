"""Keep interval locking under the writer and ledger checks under the deletion guard."""

from alembic import op

revision = "0035_record_guard"
down_revision = "0034_record_checkpoints"
branch_labels = None
depends_on = None

# Freeze the two halves of the 0031 invoker function here. Downgrade puts
# them back together without dropping interval data or changing the trigger.
_LOCK = """
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'staged record versions are immutable';
            END IF;
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'record import requires read committed';
            END IF;
            -- Serialize with Core deletion. A separate query after a wait sees
            -- the winner's receipts even when the INSERT began before deletion.
            PERFORM 1 FROM dungeonmind.knowledge_spaces WHERE space_id=NEW.space_id
                FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'record import requires an existing space';
            END IF;
"""
_CHECK = """
            sk := NEW.space_key;
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_deletion_receipts d
                WHERE (d.space_key=sk OR d.receipt->>'space_key'=sk)
                  AND (d.space_key IS DISTINCT FROM d.receipt->>'space_key'
                    OR d.target_kind IS DISTINCT FROM d.receipt->>'target_kind'
                    OR d.target_key IS DISTINCT FROM d.receipt->>'target_key'
                    OR d.artifact_key IS DISTINCT FROM d.receipt->>'artifact_key'
                    OR d.target_kind='world')
            ) THEN
                RAISE EXCEPTION 'invalid record import space or deletion receipt';
            END IF;
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_deletion_receipts d
                WHERE d.space_key=sk AND (
                    (d.target_kind='entity' AND d.target_key IN (
                        encode(sha256(convert_to(NEW.body->>'entity_id','UTF8')),'hex'),
                        encode(sha256(convert_to(NEW.body->>'subject_entity_id','UTF8')),'hex'),
                        encode(sha256(convert_to(NEW.body#>>'{value,entity_id}','UTF8')),'hex')
                    )) OR (d.target_kind='assertion' AND d.target_key=encode(sha256(
                        convert_to(NEW.body->>'assertion_id','UTF8')),'hex'))
                    OR (d.target_kind='pdf_revision' AND (
                        d.target_key=encode(sha256(convert_to(
                            NEW.body->>'source_revision_id','UTF8')),'hex')
                        OR d.artifact_key=encode(sha256(convert_to(
                            NEW.body->>'source_artifact_id','UTF8')),'hex')
                        OR EXISTS (
                            SELECT FROM regexp_matches(NEW.body->>'source_locator',
                                'srev:[0-9a-f]{64}', 'g') AS token(parts)
                            WHERE d.target_key=encode(sha256(convert_to(
                                token.parts[1], 'UTF8')),'hex')
                        )
                    ))
                )
            ) THEN
                RAISE EXCEPTION 'deleted native record identity or reference';
            END IF;
"""


def _invoker(*, split: bool) -> None:
    declarations = "" if split else "DECLARE sk text;"
    checks = "" if split else _CHECK
    op.execute(f"""
        CREATE OR REPLACE FUNCTION dungeonmind.check_record_import() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        {declarations}
        BEGIN
            {_LOCK}
            {checks}
            RETURN NEW;
        END $$;
    """)


def upgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_record_versions IN ACCESS EXCLUSIVE MODE;
        DO $check$
        DECLARE guard oid := 'dungeonmind_deletion_guard'::regrole;
                ledger oid := 'dungeonmind.knowledge_deletion_receipts'::regclass;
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
              OR has_table_privilege(guard,ledger,'SELECT')
              OR EXISTS (
                SELECT FROM unnest(ARRAY['space_key','target_kind','target_key',
                                         'artifact_key','receipt']) k
                WHERE NOT has_column_privilege(guard,ledger,k,'SELECT')
              ) THEN
                RAISE EXCEPTION 'unsafe record guard owner or ledger privileges';
            END IF;
            IF NOT EXISTS (
                SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
                WHERE t.tgrelid='dungeonmind.knowledge_record_versions'::regclass
                  AND t.tgname='check_record_import' AND t.tgtype=23
                  AND t.tgenabled IN ('O','A') AND t.tgqual IS NULL
                  AND t.tgfoid='dungeonmind.check_record_import()'::regprocedure
                  AND NOT p.prosecdef
            ) THEN
                RAISE EXCEPTION 'missing record import lock trigger';
            END IF;
        END $check$;
    """)
    _invoker(split=True)
    op.execute(f"""
        CREATE FUNCTION dungeonmind.guard_record_identity() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        DECLARE sk text;
        BEGIN
            IF current_user <> 'dungeonmind_deletion_guard'
                OR TG_RELID <> 'dungeonmind.knowledge_record_versions'::regclass
                OR TG_NAME <> 'guard_record_identity' OR TG_OP <> 'INSERT'
                OR TG_LEVEL <> 'ROW' OR TG_WHEN <> 'AFTER' THEN
                RAISE EXCEPTION 'invalid record identity guard';
            END IF;
            {_CHECK}
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.guard_record_identity() FROM PUBLIC;
        DO $check$ BEGIN
            IF EXISTS (
                SELECT FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f',p.proowner))) a
                WHERE p.oid='dungeonmind.guard_record_identity()'::regprocedure
                    AND a.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected record guard privileges';
            END IF;
        END $check$;
        CREATE TRIGGER guard_record_identity AFTER INSERT
            ON dungeonmind.knowledge_record_versions FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.guard_record_identity();
        GRANT CREATE ON SCHEMA dungeonmind TO dungeonmind_deletion_guard;
        ALTER FUNCTION dungeonmind.guard_record_identity() OWNER TO dungeonmind_deletion_guard;
        REVOKE CREATE ON SCHEMA dungeonmind FROM dungeonmind_deletion_guard;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_record_versions IN ACCESS EXCLUSIVE MODE;
        DROP TRIGGER guard_record_identity ON dungeonmind.knowledge_record_versions;
        ALTER FUNCTION dungeonmind.guard_record_identity() OWNER TO CURRENT_USER;
        DROP FUNCTION dungeonmind.guard_record_identity() RESTRICT;
    """)
    _invoker(split=False)
