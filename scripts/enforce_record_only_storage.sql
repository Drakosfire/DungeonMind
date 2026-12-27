-- Apply after the host rollout and final inventory described in migrations/README.md.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SET LOCAL row_security = off;

DO $cutover$
BEGIN
    IF (SELECT array_agg(version_num) FROM dungeonmind.alembic_version)
        IS DISTINCT FROM ARRAY['0053_direct_record_retirement']::varchar[] THEN
        RAISE EXCEPTION 'Expected Core 0053 before enforcing record-only Graph storage';
    END IF;
END $cutover$;

-- The validated constraint checks the existing inventory while holding the
-- table lock. The revision storage foreign key fences snapshot writes.
ALTER TABLE dungeonmind.knowledge_graph_storage
    ALTER COLUMN record_backed SET DEFAULT true,
    ADD CONSTRAINT graph_storage_record_only CHECK (record_backed);

DROP TRIGGER select_genesis_storage ON dungeonmind.knowledge_graph_storage;
DROP FUNCTION dungeonmind.select_genesis_storage();
COMMIT;
