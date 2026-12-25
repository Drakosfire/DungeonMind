"""Logged native intervals for isolated conversion. Snapshots remain authoritative."""

from alembic import op

revision = "0031_native_record_versions"
down_revision = "0030_native_revision_positions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE EXTENSION IF NOT EXISTS btree_gist;
        CREATE TABLE dungeonmind.knowledge_record_versions (
            space_id text NOT NULL,
            space_key text NOT NULL CHECK (
                space_key = encode(sha256(convert_to(space_id,'UTF8')),'hex')
            ),
            kind text COLLATE "C" NOT NULL
                CHECK (kind IN ('entities','aliases','assertions','evidence')),
            record_id text COLLATE "C" NOT NULL CHECK (btrim(record_id) <> ''),
            start_at bigint NOT NULL,
            end_at bigint CHECK (end_at > start_at),
            position_override bigint CHECK (position_override >= 0),
            body jsonb NOT NULL,
            PRIMARY KEY (space_id, kind, record_id, start_at),
            CHECK (jsonb_typeof(body) = 'object' AND body @> jsonb_build_object(
                CASE kind WHEN 'entities' THEN 'entity_id' WHEN 'aliases' THEN 'alias_id'
                    WHEN 'assertions' THEN 'assertion_id' ELSE 'evidence_ref_id' END,
                record_id
            )),
            -- World purge deletes events before inserting its receipt. At commit
            -- that receipt must have invalidated every staged interval.
            FOREIGN KEY (space_id, start_at)
                REFERENCES dungeonmind.knowledge_head_events (space_id, event_id)
                DEFERRABLE INITIALLY DEFERRED,
            FOREIGN KEY (space_id, end_at)
                REFERENCES dungeonmind.knowledge_head_events (space_id, event_id)
                DEFERRABLE INITIALLY DEFERRED,
            EXCLUDE USING gist (
                space_id WITH =, kind WITH =, record_id WITH =,
                int8range(start_at, end_at, '[)') WITH &&
            )
        );
        CREATE UNIQUE INDEX native_record_current ON dungeonmind.knowledge_record_versions
            (space_id, kind, record_id) WHERE end_at IS NULL;
        CREATE INDEX native_record_opened ON dungeonmind.knowledge_record_versions
            (space_id, start_at);
        CREATE INDEX native_record_closed ON dungeonmind.knowledge_record_versions
            (space_id, end_at) WHERE end_at IS NOT NULL;
        CREATE INDEX native_record_purge ON dungeonmind.knowledge_record_versions (space_key);

        -- Import only. No definer privileges or application role grants.
        CREATE FUNCTION dungeonmind.check_record_import() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        DECLARE sk text;
        BEGIN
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
            RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.check_record_import() FROM PUBLIC;
        CREATE TRIGGER check_record_import BEFORE INSERT OR UPDATE
            ON dungeonmind.knowledge_record_versions FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.check_record_import();

        -- Until cutover, these rows are disposable. Invalidate the entire
        -- affected space in the same transaction, including older deleters.
        CREATE FUNCTION dungeonmind.discard_record_import() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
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
            DELETE FROM dungeonmind.knowledge_record_versions WHERE space_key=NEW.space_key;
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.discard_record_import() FROM PUBLIC;
        CREATE TRIGGER discard_record_import AFTER INSERT
            ON dungeonmind.knowledge_deletion_receipts FOR EACH ROW
            EXECUTE FUNCTION dungeonmind.discard_record_import();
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
                WHERE c.oid='dungeonmind.knowledge_record_versions'::regclass
                    AND a.grantee<>c.relowner
            ) OR EXISTS (
                SELECT FROM pg_proc p, aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                WHERE p.oid='dungeonmind.discard_record_import()'::regprocedure
                    AND a.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected native record privileges';
            END IF;
        END $check$;
        GRANT DELETE, SELECT(space_key) ON dungeonmind.knowledge_record_versions
            TO dungeonmind_deletion_guard;
        GRANT CREATE ON SCHEMA dungeonmind TO dungeonmind_deletion_guard;
        ALTER FUNCTION dungeonmind.discard_record_import() OWNER TO dungeonmind_deletion_guard;
        REVOKE CREATE ON SCHEMA dungeonmind FROM dungeonmind_deletion_guard;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_record_versions IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM dungeonmind.knowledge_record_versions) THEN
                RAISE EXCEPTION 'cannot downgrade populated native record versions';
            END IF;
        END $$;
        DROP TRIGGER discard_record_import ON dungeonmind.knowledge_deletion_receipts;
        ALTER FUNCTION dungeonmind.discard_record_import() OWNER TO CURRENT_USER;
        DROP FUNCTION dungeonmind.discard_record_import();
        DROP TABLE dungeonmind.knowledge_record_versions;
        DROP FUNCTION dungeonmind.check_record_import();
    """)
