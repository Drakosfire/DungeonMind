# DungeonMind schema migrations

DungeonMind owns schema versions and repository contracts. The deployment
owner manages PostgreSQL roles, backup, restore, and rollout under
[ADR-0002](../Docs/Decisions/ADR-0002-persistence-lifecycle-ownership.md).
[Local development](../README.md#development) uses a disposable cluster.

## Native writer compatibility through 0027

The receipt guard in 0026 runs on ordinary World creation, publication and
source admission before the first deletion. An ordinary writer with no
receipt access fails there. A reader using the new retirement marker fails
on 0025. Keep deletion disabled throughout this reader transition.

### Provision and verify the owner

The cluster operator supplies a dedicated PostgreSQL role named
`dungeonmind_deletion_guard` before migration. Core never creates or drops
cluster roles. Require NOLOGIN, NOINHERIT, NOSUPERUSER, NOCREATEDB,
NOCREATEROLE, NOREPLICATION and NOBYPASSRLS. Use a role without other
privileges, ownership or memberships. Only a trusted migrator may be a
member for the ownership transfer. No ordinary runtime may inherit it or
assume it. The role must have no CREATE on the Core schema.

The migration principal must own the schema objects and be able to grant
schema USAGE and CREATE, grant ledger column access and transfer ownership.
A non-superuser must be able to SET ROLE to the guard. Keep this principal
separate from all application roles. Review default grants before starting.
Broad receipt grants, extra function EXECUTE grants and unexpected trigger
dependencies must be resolved by the owner before retrying.

0027 replaces the old trigger function and its five bindings in one
transaction. Only the guard runs as SECURITY DEFINER with a fixed
`pg_catalog, pg_temp` search path and row security set to fail on filtering.
The guard may read only `space_key`, `target_kind`, `target_key`,
`allocation_key`, `artifact_key` and `receipt` on the ledger. Its temporary
schema CREATE privilege is revoked before commit. The ordinary runtime
must have neither receipt access nor trigger-management privileges. Preserve
its existing writer grants. For column-specific readers verify SELECT on
`knowledge_revisions.retired_payload_sha256` explicitly.

### Rehearsal and release evidence

1. Record the approved restore and recovery owner, source revision and
   previous reader pin. Use an isolated restore of synthetic history and
   equivalent roles, memberships, owners and grants. A privileged restore
   with stripped grants cannot establish writer compatibility. Restoring
   an existing 0027 stamp without ownership and ACLs does not rerun 0027.
   The guard refuses a different function owner. Reconstruct and verify
   privileges before admitting writers even if the migration stamp matches.
2. From 0025 use the reviewed Core source checkout and one Alembic
   `upgrade 0027_deletion_guard_owner` transaction. Do not stop on 0026.
   From an existing 0026 installation, hold writers until the correction
   passes. Bound lock waits and keep the previous reader available. An
   upgrade failure must leave the preceding schema version intact.
3. Verify the recorded version, the guard's effective column grants and the
   five enabled bindings. Run the old and candidate reads, provision a
   World, publish a child and admit text and PDF sources under the restricted
   role. Verify denied direct receipt reads and continued identity protection.
   Repeat with the host's reader cache and exact pin reopening.
4. Bring the results, rollback evidence and exact candidate pins to the
   deployment owner for separate approval. If a reader fails before deletion
   activation, keep the corrected schema and return to the proven previous
   reader. A populated ledger or retired payload prevents downgrade. Empty
   round trips through 0026 are for isolated, drained test databases only.

Schema readiness is independent of the [deletion activation
gates](../Docs/Contracts/CONTRACT-confirmed-native-deletion-v1.md).
