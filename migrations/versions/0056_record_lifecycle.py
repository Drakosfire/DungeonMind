"""Owner-only assertion lifecycle transitions under the paired record fence."""

from alembic import op

revision = "0056_record_lifecycle"
down_revision = "0055_record_vocabulary"
branch_labels = None
depends_on = None

_CLOSE = """
    IF TG_OP='UPDATE' AND OLD.kind='assertions' AND OLD.end_at IS NULL
       AND NEW.end_at IS NOT NULL
       AND (to_jsonb(OLD)-'end_at') = (to_jsonb(NEW)-'end_at')
       AND current_user::regrole = (SELECT relowner FROM pg_class WHERE oid=TG_RELID)
       AND EXISTS (
          SELECT FROM dungeonmind.knowledge_head_events e
          JOIN dungeonmind.knowledge_heads h USING (space_id)
          JOIN dungeonmind.knowledge_revisions r
            ON r.space_id=e.space_id AND r.revision_id=e.target_revision_id
          WHERE e.space_id=NEW.space_id AND e.event_id=NEW.end_at AND e.event_kind='publish'
            AND h.head_revision_id=e.previous_revision_id
            AND r.parent_revision_id=h.head_revision_id
            AND r.revision_payload->'operation_ids' =
                jsonb_build_array('vocabulary:v1:' || (r.revision_payload->>'command_sha256'))
            AND r.revision_payload->>'closed'=r.revision_payload->>'opened'
       ) THEN
        RETURN NEW;
    END IF;
"""


def _guard(close: str) -> None:
    op.execute(f"""
        SET LOCAL lock_timeout='5s';
        LOCK TABLE dungeonmind.knowledge_record_versions IN ACCESS EXCLUSIVE MODE;
        CREATE OR REPLACE FUNCTION dungeonmind.check_record_import() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'record import requires read committed';
            END IF;
            IF TG_OP <> 'INSERT' THEN
                {close}
                RAISE EXCEPTION 'staged record versions are immutable';
            END IF;
            PERFORM 1 FROM dungeonmind.knowledge_spaces WHERE space_id=NEW.space_id
                FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'record import requires an existing space';
            END IF;
            RETURN NEW;
        END $$;
    """)


_PAIR = """
        CREATE OR REPLACE FUNCTION dungeonmind.check_vocabulary_pair() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp
        SET row_security = off AS $$
        DECLARE b jsonb;
        BEGIN
            SELECT v.body INTO STRICT b FROM dungeonmind.knowledge_record_versions v
            JOIN dungeonmind.knowledge_head_events e
              ON e.space_id=v.space_id AND e.event_id=v.start_at
            JOIN dungeonmind.knowledge_publication_receipts p
              ON p.space_id=e.space_id AND p.published_revision_id=e.target_revision_id
            JOIN dungeonmind.knowledge_revisions r
              ON r.space_id=p.space_id AND r.revision_id=p.published_revision_id
            WHERE v.space_id=OLD.space_id AND v.kind=OLD.kind AND v.record_id=OLD.record_id
              AND v.start_at=NEW.end_at
              AND v.position_override IS NOT DISTINCT FROM OLD.position_override
              AND p.command_sha256=r.revision_payload->>'command_sha256'
              AND p.header_sha256=r.record_fingerprint
              AND p.change_sha256=r.revision_payload->>'change_sha256';
            IF OLD.body#>>'{value,kind}'='term_ref' AND b#>>'{value,term}' IS NOT NULL
               AND b#>>'{value,term}'<>OLD.body#>>'{value,term}'
               AND (b#-'{value,term}')=(OLD.body#-'{value,term}') THEN
                RETURN NULL;
            END IF;
            IF OLD.body#>>'{value,kind}'='entity_ref' AND b->>'predicate'<>OLD.body->>'predicate'
               AND ((b-'predicate')=(OLD.body-'predicate') OR
                    (b-'predicate')=jsonb_set(jsonb_set(OLD.body-'predicate',
                        '{subject_entity_id}',OLD.body#>'{value,entity_id}'),
                        '{value,entity_id}',OLD.body->'subject_entity_id')) THEN
                RETURN NULL;
            END IF;
            RAISE EXCEPTION 'invalid vocabulary successor';
        END $$;
        REVOKE ALL ON FUNCTION dungeonmind.check_vocabulary_pair() FROM PUBLIC;
"""


def upgrade() -> None:
    policy = "jsonb_build_array('vocabulary:v1:' || (r.revision_payload->>'command_sha256'))"
    _guard(
        _CLOSE.replace("operation_ids' =", "operation_ids' IN (").replace(
            policy, policy + ", " + policy.replace("vocabulary:v1:", "lifecycle:v1:") + ")"
        )
    )
    op.execute(
        _PAIR.replace("DECLARE b jsonb;", "DECLARE b jsonb; lifecycle boolean;")
        .replace(
            "SELECT v.body INTO STRICT b",
            """SELECT v.body,
            r.revision_payload->'operation_ids' =
                jsonb_build_array('lifecycle:v1:' || (r.revision_payload->>'command_sha256'))
            INTO STRICT b, lifecycle""",
        )
        .replace(
            "IF OLD.body#>>'{value,kind}'='term_ref'",
            """
            IF lifecycle THEN
                IF OLD.body#>>'{metadata,lifecycle}' IN ('active','retracted')
                   AND b#>>'{metadata,lifecycle}' IN ('active','retracted')
                   AND b#>>'{metadata,lifecycle}' <> OLD.body#>>'{metadata,lifecycle}'
                   AND (b#-'{metadata,lifecycle}')=(OLD.body#-'{metadata,lifecycle}') THEN
                    RETURN NULL;
                END IF;
                RAISE EXCEPTION 'invalid lifecycle successor';
            END IF;
            IF OLD.body#>>'{value,kind}'='term_ref'""",
        )
    )


def downgrade() -> None:
    op.execute("""
        SET LOCAL lock_timeout='5s';
        LOCK TABLE dungeonmind.knowledge_record_versions IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM dungeonmind.knowledge_revisions
                       WHERE revision_payload->'operation_ids'->>0 LIKE 'lifecycle:v1:%') THEN
                RAISE EXCEPTION 'retained lifecycle history requires 0056';
            END IF;
        END $$;
    """)
    _guard(_CLOSE)
    op.execute(_PAIR)
