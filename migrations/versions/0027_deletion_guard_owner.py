"""Run only the native INSERT guard with a dedicated receipt reader's privileges."""

from alembic import op

revision = "0027_deletion_guard_owner"
down_revision = "0026_confirmed_deletion"
branch_labels = None
depends_on = None

_TABLES = (
    "knowledge_spaces",
    "knowledge_space_provisioning_receipts",
    "knowledge_revisions",
    "knowledge_native_source_admissions",
    "knowledge_native_pdf_sources",
)


def upgrade() -> None:
    # Deployment owns cluster roles. Do not create one, silently elevate the
    # migration login, or inherit an unexpectedly broad grant on the ledger.
    op.execute("""
        DO $check$
        DECLARE
            guard oid := 'dungeonmind_deletion_guard'::regrole;
            ledger oid := 'dungeonmind.knowledge_deletion_receipts'::regclass;
        BEGIN
            IF EXISTS (
                SELECT FROM pg_roles WHERE oid=guard AND
                (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
                 OR rolbypassrls OR rolinherit OR rolname=current_user)
            ) OR EXISTS (
                SELECT FROM pg_auth_members WHERE member=guard
                    OR (roleid=guard AND member<>current_user::regrole)
            ) OR has_schema_privilege(guard, 'dungeonmind', 'CREATE') THEN
                RAISE EXCEPTION 'unsafe deletion guard owner';
            END IF;
            IF EXISTS (
                SELECT FROM pg_class c, aclexplode(c.relacl) acl
                WHERE c.oid=ledger AND acl.grantee<>c.relowner
            ) OR EXISTS (
                SELECT FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid,
                    aclexplode(a.attacl) acl
                WHERE c.oid=ledger AND acl.grantee<>c.relowner
            ) OR EXISTS (
                SELECT FROM pg_class WHERE oid=ledger AND (relowner=guard OR relrowsecurity)
            ) THEN
                RAISE EXCEPTION 'unexpected deletion receipt privileges or row security';
            END IF;
        END $check$;
    """)

    # Bind a fresh function OID to exactly these five tables. RESTRICT also
    # refuses unexpected dependents of the old publicly executable function.
    for table in _TABLES:
        op.execute(f"DROP TRIGGER deleted_identity ON dungeonmind.{table}")
    op.execute("DROP FUNCTION dungeonmind.prevent_deleted_identity() RESTRICT")

    # Keep the 0026 identity tests frozen here, with a trusted execution
    # context and a binding check before inspecting any trigger arguments.
    op.execute("""
        CREATE FUNCTION dungeonmind.prevent_deleted_identity()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        SET row_security = off
        AS $$
        DECLARE sk text;
        BEGIN
            -- An owner-stripped restore must not run as the restore login.
            -- Empty downgrades revert to the 0026 caller's own permissions.
            IF current_user <> 'dungeonmind_deletion_guard' AND (
                SELECT prosecdef FROM pg_proc
                WHERE oid='dungeonmind.prevent_deleted_identity()'::regprocedure
            ) THEN
                RAISE EXCEPTION 'unexpected deletion guard owner';
            END IF;
            IF TG_TABLE_SCHEMA <> 'dungeonmind' OR TG_OP <> 'INSERT'
                OR TG_LEVEL <> 'ROW' OR TG_WHEN <> 'AFTER' OR TG_NAME <> 'deleted_identity'
                OR TG_TABLE_NAME NOT IN (
                    'knowledge_spaces', 'knowledge_space_provisioning_receipts',
                    'knowledge_revisions', 'knowledge_native_source_admissions',
                    'knowledge_native_pdf_sources'
                ) THEN
                RAISE EXCEPTION 'invalid deletion guard binding';
            END IF;
            sk := encode(sha256(convert_to(NEW.space_id,'UTF8')),'hex');
            -- A damaged lookup column must not hide the fence. Check both
            -- space identities before filtering by any target kind or key.
            IF EXISTS (
                SELECT FROM dungeonmind.knowledge_deletion_receipts d
                WHERE (d.space_key=sk OR d.receipt->>'space_key'=sk)
                  AND (d.space_key IS DISTINCT FROM d.receipt->>'space_key'
                    OR d.target_kind IS DISTINCT FROM d.receipt->>'target_kind'
                    OR d.target_key IS DISTINCT FROM d.receipt->>'target_key')
            ) THEN
                RAISE EXCEPTION 'deletion receipt identity drift';
            END IF;
            IF TG_TABLE_NAME = 'knowledge_spaces' THEN
                IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts
                           WHERE space_key=sk AND target_kind='world') THEN
                    RAISE EXCEPTION 'deleted space identity';
                END IF;
            ELSIF TG_TABLE_NAME = 'knowledge_space_provisioning_receipts' THEN
                IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts
                           WHERE allocation_key=encode(
                               sha256(convert_to(NEW.allocation_id,'UTF8')),'hex')
                              OR receipt->>'allocation_key'=encode(
                               sha256(convert_to(NEW.allocation_id,'UTF8')),'hex')) THEN
                    RAISE EXCEPTION 'deleted allocation identity';
                END IF;
            ELSIF TG_TABLE_NAME IN ('knowledge_native_pdf_sources',
                                   'knowledge_native_source_admissions') THEN
                IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts d
                           WHERE d.space_key=sk AND d.target_kind='pdf_revision'
                           AND d.target_key=encode(
                               sha256(convert_to(NEW.source_revision_id,'UTF8')),'hex')) THEN
                    RAISE EXCEPTION 'deleted PDF admission';
                END IF;
                IF TG_TABLE_NAME='knowledge_native_source_admissions' THEN
                    IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts d
                               WHERE d.space_key=sk AND d.target_kind='pdf_revision'
                               AND (d.target_key=encode(sha256(convert_to(
                                   NEW.origin->>'revision_id','UTF8')),'hex')
                                   OR d.artifact_key IS DISTINCT FROM d.receipt->>'artifact_key'
                                   OR d.artifact_key=encode(sha256(convert_to(
                                   NEW.origin->>'object_id','UTF8')),'hex')
                                   OR EXISTS (
                                       SELECT FROM jsonb_array_elements_text(
                                           NEW.source_artifact->'foreign_refs') f
                                       WHERE encode(sha256(convert_to(f,'UTF8')),'hex')
                                           IN (d.target_key,d.artifact_key)
                                   ))) THEN
                        RAISE EXCEPTION 'deleted PDF origin';
                    END IF;
                END IF;
            ELSIF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts
                          WHERE space_key=sk) THEN
                IF EXISTS (
                    SELECT FROM (
                        SELECT 'entity' AS kind, e->>'entity_id' AS id
                        FROM jsonb_array_elements(NEW.graph_payload->'entities') e
                        UNION ALL
                        SELECT 'entity', alias_row->>'entity_id'
                        FROM jsonb_array_elements(NEW.graph_payload->'aliases') alias_row
                        UNION ALL
                        SELECT 'entity', a->>'subject_entity_id'
                        FROM jsonb_array_elements(NEW.graph_payload->'assertions') a
                        UNION ALL
                        SELECT 'entity', a->'value'->>'entity_id'
                        FROM jsonb_array_elements(NEW.graph_payload->'assertions') a
                        WHERE a->'value'->>'kind'='entity_ref'
                        UNION ALL
                        SELECT 'assertion', a->>'assertion_id'
                        FROM jsonb_array_elements(NEW.graph_payload->'assertions') a
                    ) ids JOIN dungeonmind.knowledge_deletion_receipts d
                    ON d.space_key=sk AND d.target_kind=ids.kind
                    AND d.target_key=encode(sha256(convert_to(ids.id,'UTF8')),'hex')
                ) THEN
                    RAISE EXCEPTION 'deleted graph identity';
                END IF;
                IF EXISTS (
                    SELECT FROM jsonb_array_elements(NEW.graph_payload->'evidence') e
                    JOIN dungeonmind.knowledge_deletion_receipts d
                    ON d.space_key=sk AND d.target_kind='pdf_revision'
                    AND (d.target_key=encode(sha256(convert_to(
                         e->>'source_revision_id','UTF8')),'hex')
                        OR d.artifact_key IS DISTINCT FROM d.receipt->>'artifact_key'
                        OR d.artifact_key=encode(sha256(convert_to(
                         e->>'source_artifact_id','UTF8')),'hex')
                        OR EXISTS (
                            SELECT FROM regexp_matches(e->>'source_locator',
                                'srev:[0-9a-f]{64}', 'g') AS token(parts)
                            WHERE d.target_key=encode(sha256(convert_to(
                                token.parts[1], 'UTF8')),'hex')
                        ))
                ) THEN
                    RAISE EXCEPTION 'deleted PDF evidence';
                END IF;
            END IF;
            RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.prevent_deleted_identity() FROM PUBLIC;
        DO $check$ BEGIN
            IF EXISTS (
                SELECT FROM pg_proc p,
                    aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) acl
                WHERE p.oid='dungeonmind.prevent_deleted_identity()'::regprocedure
                    AND acl.grantee<>p.proowner
            ) THEN
                RAISE EXCEPTION 'unexpected deletion guard execute grant';
            END IF;
        END $check$;
    """)
    for table in _TABLES:
        op.execute(f"""
            CREATE TRIGGER deleted_identity AFTER INSERT ON dungeonmind.{table}
            FOR EACH ROW EXECUTE FUNCTION dungeonmind.prevent_deleted_identity()
        """)

    # A non-superuser transferring ownership needs CREATE for the recipient.
    # Remove that privilege within this transaction, before any writer can run.
    op.execute("""
        GRANT USAGE, CREATE ON SCHEMA dungeonmind TO dungeonmind_deletion_guard;
        GRANT SELECT (space_key, target_kind, target_key, allocation_key, artifact_key, receipt)
            ON dungeonmind.knowledge_deletion_receipts TO dungeonmind_deletion_guard;
        ALTER FUNCTION dungeonmind.prevent_deleted_identity() OWNER TO dungeonmind_deletion_guard;
        REVOKE CREATE ON SCHEMA dungeonmind FROM dungeonmind_deletion_guard;

        -- GRANT can succeed with a warning and leave partial privileges.
        DO $check$
        DECLARE
            guard oid := 'dungeonmind_deletion_guard'::regrole;
            ledger oid := 'dungeonmind.knowledge_deletion_receipts'::regclass;
        BEGIN
            IF NOT has_schema_privilege(guard, 'dungeonmind', 'USAGE')
                OR has_schema_privilege(guard, 'dungeonmind', 'CREATE')
                OR has_any_column_privilege(guard, ledger, 'INSERT, UPDATE, REFERENCES')
                OR has_table_privilege(guard, ledger, 'DELETE, TRUNCATE, TRIGGER')
                OR EXISTS (
                    SELECT FROM pg_attribute a
                    WHERE a.attrelid=ledger AND a.attnum>0 AND NOT a.attisdropped
                    AND has_column_privilege(guard, ledger, a.attnum, 'SELECT')
                        IS DISTINCT FROM (a.attname IN (
                            'space_key', 'target_kind', 'target_key',
                            'allocation_key', 'artifact_key', 'receipt'
                        ))
                ) THEN
                RAISE EXCEPTION 'unexpected effective deletion guard privileges';
            END IF;
        END $check$;
    """)


def downgrade() -> None:
    # Only for drained, empty-ledger migration round trips. Never serve 0026 alone.
    op.execute("""
        LOCK TABLE dungeonmind.knowledge_deletion_receipts IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM dungeonmind.knowledge_deletion_receipts)
                OR EXISTS (SELECT FROM dungeonmind.knowledge_revisions
                           WHERE retired_payload_sha256 IS NOT NULL) THEN
                RAISE EXCEPTION 'cannot downgrade permanent deletion authority';
            END IF;
        END $$;
        ALTER FUNCTION dungeonmind.prevent_deleted_identity() SECURITY INVOKER;
        ALTER FUNCTION dungeonmind.prevent_deleted_identity() OWNER TO CURRENT_USER;
        REVOKE SELECT (space_key, target_kind, target_key, allocation_key, artifact_key, receipt)
            ON dungeonmind.knowledge_deletion_receipts FROM dungeonmind_deletion_guard;
    """)
