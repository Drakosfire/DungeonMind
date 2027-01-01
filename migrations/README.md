# DungeonMind schema migrations

DungeonMind owns schema versions and repository contracts. The deployment
owner manages PostgreSQL roles, backup, restore, and rollout under
[ADR-0002](../Docs/Decisions/ADR-0002-persistence-lifecycle-ownership.md).
[Local development](../README.md#development) uses a disposable cluster.

## Native revision positions in 0030

Use PostgreSQL 15 or later for `UNIQUE NULLS NOT DISTINCT`. The development
cluster uses PostgreSQL 16. Schedule a writer pause for this transactional
migration. It locks the three native publication tables for verification
and takes an exclusive lock on the event table to create the keys.

Before applying, verify a backup and rehearse the upgrade on an isolated copy.
The check compares ordered event links, parent columns, revision coverage and
the current head in each space. Retired ancestors retain their positions.
Missing events, rollback events, forks and retired heads stop the upgrade.
Investigate an inconsistent copy before proceeding. Do not renumber history.
Downgrading to 0029 removes the three keys and leaves existing rows intact.

The existing event ID orders revisions within a space. IDs can have gaps after
a concurrent publication in another space or a rolled-back transaction. Use
the previous revision link to resolve the parent. The new keys support exact
lookup by revision and by space and position. They permit only one root and
one successor per parent in that space. Existing publication code still owns
expected-parent validation, append order, receipt creation and head advance.
This migration stores no additional graph payloads.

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

## World identity exclusion in 0028

Apply `0028_world_identity_claim` only after the 0027 prerequisites above.
Keep writers drained during upgrade. The migration locks the legacy Worlds, spaces and
receipt tables against writes and builds a single unique index over live
space hashes and retired World hashes. Budget for one row per live identity in each namespace and two per retirement.
A collision or inconsistent receipt lookup aborts the transaction. Reconcile
the source records with the authority owner before retrying. Never discard
a receipt to make an upgrade pass.

The dedicated guard additionally owns `claim_space_identity()` and receives
SELECT, INSERT and DELETE on `world_identity_claim`. Ordinary writers need
no direct access to this table or function. A deletion service verifying
absent reservations needs SELECT on the claims only. Keep TRUNCATE and trigger
management unavailable to writers. Space insertion and World receipt
insertion compete on the same key even under an older transaction snapshot.
The normal purge deletes the live row and inserts the retirement receipt
in one transaction. An aborted transaction preserves the prior claim.

After restore, verify ownership, grants, all three space_identity triggers and
the exact set of (space_key, legacy, retired) tuples against the three original tables
before starting writers. An owner-stripped restore cannot serve writes.
Downgrade is for isolated empty-ledger testing only. This migration does
not authorize a reservation purge or a deployment.

## Deletion decision exclusion in 0029

Apply only after 0028 and coordinated writer cutover. Keep cancellation
disabled until the host and both providers support the same decision
contract. Stop deletion writers during migration and restore. The migration
locks the receipt table, backfills one committed marker per existing
receipt and installs an AFTER INSERT trigger. An older receipt writer
that collides with either key rolls back even under an earlier snapshot.

The dedicated guard only inserts operation_id, purge_id and committed.
No runtime grants are added. Keep ordinary writers isolated. The separate
deletion authority needs SELECT and, only for cancellation, column INSERT
on operation_id, purge_id, cancellation and fingerprint. Never grant that
service INSERT on committed or UPDATE, DELETE or TRUNCATE on decisions.
Do not downgrade a populated decision table.

Restore receipts and decisions together. Verify each committed marker
joins exactly one original receipt on both IDs, each receipt has that
marker and no cancelled operation shares either key with a receipt.
Check trigger ownership, enabled state and grants before admitting writes.
A missing or mismatched decision cannot authorize release of a host claim.

## Isolated native record storage in 0031

This step creates an empty logged table. Keep snapshots authoritative. Do
not enable a consumer or dual-write. Use only isolated copies for conversion.
No application grants, backfill or revision format changes are included.

Start with the owner and guard configuration from 0027 through 0030. Install
the PostgreSQL btree_gist extension package in the server image. The upgrade
creates the extension if absent and requires the corresponding privileges.
It uses GiST to reject overlapping half-open intervals per space, collection
and record. The two endpoints reference actual publication events in that
space. A missing end denotes the current version. Separate indexes support
exact current lookup and readback of records opening or closing at one event.
Core must still verify native schema, references, authorization and completeness.

Conversion runs as the trusted database owner under READ COMMITTED. Lock
the space before taking the source history, then insert final intervals
within the same transaction. The import trigger checks the space lock and
deletion ledger on each insert. A historical interval is immutable during
staging. Discard and rebuild a stale import. The row body holds private
World data. Keep ordinary readers and writers off this table.

Before cutover, any permanent deletion receipt discards the entire staged
copy for its space in that transaction. This applies even to a receipt from
an older writer. World purge removes events before writing its receipt, so
the two foreign keys are checked at commit. Preserve ownership of the
discard_record_import trigger function by dungeonmind_deletion_guard, with
only DELETE and SELECT(space_key) on the new table. Verify the trigger,
grants and extension after restore. Never use this invalidation policy for
authoritative rows. Replace it with scoped retirement before switching storage.

Downgrade refuses populated intervals. On an empty table it removes the
triggers, functions and table and leaves the shared btree_gist extension
installed. Rehearse upgrade, rollback and re-upgrade on a disposable backup
and compare original heads, events, receipts and revision fingerprints.

## Record publication proofs in 0032

This migration prepares the existing revision, publication receipt and text
admission tables for two distinct proof formats. It leaves snapshot writers
active. The validated native_record_activation_pending check rejects record
revisions, including writes outside Core. The receipt and source foreign keys
then prevent their dependent v2 rows. Keep this fence in place. Conversion
requires a separate migration that protects authoritative rows from staged
invalidation and handles retirement, recovery and incompatible writers.

Schedule an exclusive migration window. PostgreSQL validates the existing
rows and builds two unique indexes to support the composite foreign keys.
An unknown revision or receipt format, or an admission linked to the wrong
child, aborts the transaction. Investigate the original data before retrying.
No application grants, deletion trigger changes or backfill are included.

The revision_schema and publication_schema columns default to the snapshot
formats. These relational discriminators are outside the canonical receipt.
Snapshot revisions still require the graph and its digest, including after
retirement. A record child instead carries a versioned header with a parent
and no graph payload or graph hash. Its receipt carries the header and
change digests. PostgreSQL checks the format, digest shape, ID prefix and
reference identities. Core must verify the full canonical digests, expected
parent, source proofs and actual record endpoints in a consistent snapshot.

Verify the activation check and both foreign keys after restore. Compare
the original receipt fields, admission rows, event positions, heads, revision
fingerprints and guard ownership against the backup. Exclude only the new
columns in that comparison and check their snapshot defaults separately.
Downgrade to 0031 restores the old constraints and refuses record revisions.

## Native admission span lookup in 0033

The existing span and evidence ID keys support individual reads. To check a
complete stored admission, Core also reads all its indexed proofs by space
and admission ID. The new B-tree supports this pair for both proof versions,
including a check for unexpected extra spans. It contains no source body or
proof payload. Allow for an index build that blocks writes to the span table
during upgrade. Downgrade removes only the index. No activation, application
privilege or stored receipt changes are required.

## Full-digest record checkpoints in 0034

Core can reuse the original v1 revision identity for a retained import or a
permanent deletion child. Its full graph digest and envelope fingerprint
remain intact. With record storage, the graph itself can be reconstructed
from intervals without a JSONB copy. A retired v2 append can retain the
digest of the surviving rows separately from its immutable change proof.
Retired IDs must remain unavailable to readers.

The validated activation constraint still requires a v1 revision **and**
a non-null snapshot body. The upgrade validates the replacement constraints
under an exclusive revision table lock. It does not remove any body, retire
a revision, grant access or change the deletion trigger. Keep this constraint
in place. A future authority switch must protect converted Worlds against
incompatible readers, old writers and staged invalidation.

Verify an ordinary snapshot upgrade, downgrade to 0033 and re-upgrade with
the original data and guard grants. Downgrade refuses any revision without
a snapshot body. Never supply a placeholder body to satisfy the old schema.
Use a verified restore or forward recovery after record publication.

## Restricted interval writes in 0035

The original import function performed its row lock and deletion receipt
queries under the caller. A restricted role with permission to insert
intervals therefore needed ledger access. Keep ledger access private.

Migration 0035 keeps the existing invoker trigger for the isolation check,
space lock and update refusal. A separate AFTER INSERT trigger checks the
new row against permanent deletion receipts under the dedicated
`dungeonmind_deletion_guard` owner. Both run within the same transaction.
A violation aborts the statement. This migration grants no new application
privileges and does not activate records or change staged invalidation.

Drain interval writes during upgrade and downgrade. The migration locks
the interval table exclusively. Use the same trusted migration principal
and dedicated role as 0027. Verify both trigger bindings and owners after
restore, then exercise allowed inserts, denied references and concurrent
deletion with a disposable restricted role. Do not grant direct ledger
access or function execution to interval writers.

Downgrade restores the original invoker function and retains all rows.
The restricted role will again be unable to insert intervals through that
function. Stop those writers before downgrading.

## Snapshot registration in 0036

Core registers each native space in `knowledge_graph_storage`. The native
space ID and its hashed lookup key are unique. All registrations start in
snapshot mode. The validated activation constraint blocks record mode,
including requests from the schema owner. Migration 0034 still requires
snapshot bodies.

Drain space creation and removal during upgrade. The migration locks
`knowledge_spaces` against changes and backfills one row per existing space.
The dedicated deletion guard registers new identities and releases only
snapshot registrations on removal or rename. Existing writers need no
direct registration privileges. Keep the registrar and schema owner
separate from application logins. A missing registration or active record
mode blocks legacy space removal.

After restoring, verify exact space coverage, hashed keys, both trigger
bindings and guard ownership. Downgrade refuses active registrations,
missing registrations and header-only revisions. This migration does
not convert data, change receipt invalidation or enable a record writer.

## One storage format per space in 0037

Drain graph writes for upgrade and downgrade. The migration takes an
exclusive lock on revisions and validates the existing rows. The constant
snapshot default avoids rewriting the heap. A row trigger derives the
format from the presence of a snapshot body. A check constraint independently
enforces that relationship, including during restore.

PostgreSQL checks each revision against the registered space and format
at commit. This permits a single transaction to switch registration and
every body together. Partial switches and delayed snapshot inserts into
converted spaces fail. Treat a failed commit as an aborted publication.

The existing full revision and native read methods reconstruct retained
v1 revisions from registered intervals in one read-only snapshot. They
verify the original graph digest, revision ID and envelope fingerprint.
Retired revisions remain unavailable. New v2 revisions require a
record-aware reader. A full read can cost as much as an export and belongs
outside the ordinary edit path. Staged rows in a snapshot World cannot
supply a revision, and snapshot writers cannot use a reconstructed parent.
No application role needs direct access to the registration table.

Restore the registration and revision tables together and validate both
constraints before reopening writes. Downgrade requires snapshot mode in
every space and a body for every revision. Both activation constraints
remain in force. Receipt invalidation and conversion require separate work.

## Receipt invalidation in 0038

Stop receipt writers and conversions while replacing the discard function.
The existing guard locks a registration by its hashed key before removing
a staged import. PostgreSQL requires an update privilege for this row lock.
Only the dedicated guard gains SELECT and UPDATE on the identity-bound key.
It cannot update the format. No application privileges change.

Record-backed Worlds reject legacy deletion receipts, even if no intervals
exist. This migration does not authorize a new deletion writer. Snapshot
receipts still clear staged rows. World deletion removes the registration
before writing the receipt. Only World receipts may clear unregistered
intervals. The unique identity claim still arbitrates absent reservations.
Other receipts without a registration require read committed isolation.
Recheck ownership, trigger binding, restricted grants and both outcomes
after restore. Downgrade refuses record-backed history.

## Checkpoint receipts in 0039

Drain deletion writers for upgrade. Existing receipts keep their original
JSON and a null checkpoint parent. Their inserts still run the legacy
discard guard. When a receipt names a checkpoint parent, a separate
invoker trigger checks the registered World, retired parent, current child,
head event and operation. It locks the head and revision rows. The child
must commit to the surviving parent graph. No permission row survives the
transaction.

The trigger checks EXECUTE on `dungeonmind.check_checkpoint_receipt()` at
insert time. No application grant is included. Keep it unavailable to
legacy and ordinary publication roles. A trusted deletion service also
needs read access to the registration, event and header fields and lock
privileges on heads and revisions. The restricted deletion guard gains no
new privileges. Core must authorize the request, recompute the affected
records, validate receipt and residual digests and verify both ledgers
before commit. The database checks alone do not establish those semantics.

After restore verify both receipt triggers, their complementary conditions,
function ownership, invoker mode and grants. Probe the intended role and
a receipt-only role before reopening writes. Downgrade refuses a stored
checkpoint receipt. Storage activation remains blocked.

### Restricted service rehearsal

Use `tests/integration/test_postgres_record_deletion_role.py` as a
disposable privilege probe for entity and assertion deletion. It exercises
a separate non-owner role on fresh connections. The authority reads the
receipt and decision ledgers, takes row locks, inserts the checkpoint and
removes selected intervals and derived artifacts. This is a trusted service
role. Keep it separate from ordinary graph users. The test grants include
column UPDATE for row locks and are not a deployment script.

Before enabling a service, verify a denied confirmation leaves the graph
intact. Verify explicit checkpoint permission then allows confirmation.
Revoke that permission and check receipt, decision and retry from the
locked recovery scope. None of those reads should need a second mutation.

## Record-backed PDF receipts in 0040

Drain deletion writers for upgrade. A marked PDF receipt names the existing
graph head in `pdf_head_revision_id`. Its checkpoint parent must be null.
Earlier receipts keep their JSON and a null PDF marker. Unmarked receipts
continue through the existing checkpoint or legacy path.

Only a trusted service with explicit EXECUTE on
`dungeonmind.check_record_pdf_receipt()` and DELETE on the PDF table can
insert a marked receipt. It needs to read the registration, PDF identities,
publication and header fields and lock the head and revision. The trigger
checks the current publication and absence of both PDF identities in that
World. Core must serialize source writes, verify permission, dependencies
and bytes, remove exactly one row, advance the source epoch and verify both
ledgers. An absence check alone cannot prove a deletion.

No grants or storage activation are included. After restore verify all three
receipt routes, invoker permissions and the dedicated discard guard owner.
Run the restricted role probe before enabling writes. Downgrade refuses
marked PDF receipts. Preserve those receipts and recover forward.

## World registration release in 0041

Drain deletion and conversion writers before changing these functions.
No application privileges are granted. Only the trusted World deletion
service should receive EXECUTE on `dungeonmind.release_record_world(text)`.
Keep the dedicated guard role isolated. It needs no new table permissions.

Core must lock the source epoch and World, validate the authorized inventory
and remove the exact counted rows before requesting registration release.
The function rejects surviving intervals. It replaces the registration with
an empty one for the existing space DELETE trigger to consume. No other
transaction sees that intermediate state. A deferred constraint prevents
commit unless the registration is gone, the World receipt exists and both
identity claims are retired. The guard checks structural state. Core still
verifies the decision, request, inventory and receipt before commit.

After restore check function ownership, grants and the deferred trigger.
Test a release without a receipt and verify the registration survives
rollback. Downgrade removes this capability and leaves historical receipts
and identity claims intact. Recheck permissions after re-upgrade.

## Current string lookup (0043)

On UTF8 databases, 0043 builds a partial expression index on open string
assertions. Budget an offline index build, including a write lock on the
version table. The index stores fixed-size keys for the exact predicate
and stripped, case-folded value within a World. Neither the digest nor a
candidate row establishes a match or confers visibility. Core checks the
actual value before the caller applies policy and source admission.

The two SQL functions use only their inputs and constants. The migration
freezes Python's Unicode tables so subsequent writes and restored indexes
use the same rules. Verify the result of
`SELECT dungeonmind.record_literal_policy()` against the reader's Unicode
version after restore or interpreter upgrades. On mismatch the reader
checks the current strings for that predicate in Python. To change Unicode
tables rebuild both functions and the index together in a migration.
Reindexing alone keeps the old mapping. Downgrade drops these objects only.
Neither direction changes World storage mode or publication permissions.

## Current evidence sharing (0044)

Undo of a connection withdraws its exact source revision. Check that no
other span or fact would be affected, including hidden aliases and claims.
The two partial GIN indexes cover open source pairs and evidence references
in the version table. The queries restrict matches to the selected World.
These indexes establish neither read permission nor proof of a commit.

Build offline with room for both indexes and a write lock on the version
table. After restore verify both indexes are valid and ready. Downgrade
drops only these indexes. No record, history, grant or activation changes.

## Current word lookup (0046)

Schedule an offline writer pause and allow space for a GIN index on
current assertions. The index stores one key per distinct word or
punctuation token of each string. Each key includes the World and
predicate. Writes update the index directly. A common word can still
match many names, and every spelling must be checked before admission.

The functions freeze the upgrading Python interpreter's case folding,
word and whitespace rules. After restore check that
`dungeonmind.native_current_words` is ready and valid and compare
`SELECT dungeonmind.record_word_policy()` with the reader's Unicode
policy. On mismatch the reader checks current strings for that World and
predicate in Python to avoid missing matches. Change the policy, functions
and index together in a migration. Reindexing keeps the frozen rules.

Roll back readers that call the new functions before downgrading. Downgrade
removes the index and its three functions. It leaves records, history,
permissions and storage selection unchanged.

## Converted publication results (0049)

Schedule the table change with publication and conversion writers paused.
The nullable proof column starts empty. Existing receipts, snapshots and
native record writes retain their original form. The migration leaves both
activation guards in place.

Offline conversion verifies each retained prospective publication against
its full legacy command, revision, result and allocated records. It binds
those inputs in a digest for later scoped reads. The conversion audit
rechecks the proof. A retired revision cannot supply a readable original.

Use a fresh isolated restore for rehearsal. If a test copy was converted
before this migration, repeat conversion from its original backup.
Never fill in missing digests from an unverified result. Before downgrading,
reverse each eligible conversion and verify its snapshot audit. Downgrade
refuses to discard any remaining proof. After a record edit or deletion,
use forward recovery or the verified backup under the recovery procedure.

## Per-World storage transition (0051)

Schedule with writers stopped. PostgreSQL locks the registration and
revision tables while removing the two temporary activation checks.
The migration does not select any Worlds, convert rows, change ownership
or grant the application permission to switch storage. Existing and new
snapshot Worlds stay on snapshots until a separate maintenance operation.
The deferred storage foreign key still rejects a mixed-format World.

Use the [history runbook](../Docs/Runbooks/RUNBOOK-relational-history-rehearsal.md#change-storage-on-an-isolated-copy)
to rehearse on an owner-preserving restore. Bind each conversion to the
expected database, World, head and history digest. Verify all retained exports
and recovery before reopening access. Authorize live changes separately.

Downgrade validates both original constraints. It fails atomically while
any World uses records. Reverse only eligible conversions using the original
pins, verify every snapshot and then downgrade. After a record append or
permanent deletion keep the schema and recover forward. Never restore a
deleted fact to satisfy the downgrade.

## Direct creation of empty record Worlds (0052)

Migration 0052 was the transition mechanism for selecting records before
0054 made them the PostgreSQL default. The registration trigger accepted a
transaction-local request for the space key from a compatible Core release.
Keep the original release pinned when rehearsing a 0052 or 0053 archive.

Use `PostgresRecordGenesisRepository` from
`dungeonmind.infrastructure.postgres.record_initialization` with the
existing `initialize_empty_knowledge_space` call after installing 0054.
The host still authorizes the World reservation. The initialization ID,
revision, empty graph digest and receipt use the existing native contract.
The revision stores a header with zero graph records. Normal record edits can
begin immediately. A retry must use the same initialization ID and command.
Existing snapshot Worlds still require the separate maintenance procedure.

Downgrading from 0052 to 0051 removes the historical opt-in trigger and
leaves migrated Graphs readable. Current record creation requires a
record-default schema.

## Record-only Graph storage (0054)

Fresh installs use record storage by default with `alembic upgrade head`.
For an existing host, deploy the record creation and expiry writers and
inventory active registrations and payloads through the owner connection.
Reconcile incomplete copies, then convert any remaining snapshot Worlds.
Verify the original revisions and receipts. Both counts must be zero.

```sql
SELECT
    (SELECT count(*) FROM dungeonmind.knowledge_graph_storage
     WHERE NOT record_backed) AS snapshot_worlds,
    (SELECT count(*) FROM dungeonmind.knowledge_revisions
     WHERE graph_payload IS NOT NULL) AS snapshot_payloads;
```

On the verified target database, run `alembic upgrade 0054_record_only_storage`
under the normal deployment lock. Hosts that already had the constraint from
the operator cutover can run the same migration. PostgreSQL validates the
registration constraint, sets the record default and removes the selector in
one transaction. The revision foreign key rejects snapshot writes against
record registrations. Publications, receipts and World contents keep their
original identities.

If the commit response is lost, inspect `dungeonmind.alembic_version` and the
constraint before taking further action. At 0054 the constraint is validated
and the inventory above remains zero.

```sql
SELECT convalidated, pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid = 'dungeonmind.knowledge_graph_storage'::regclass
  AND conname = 'graph_storage_record_only';
```

Use the pre-cutover backup and original pins to rehearse recovery on a separate,
owner-preserving restore at `0053_direct_record_retirement`. Follow the
[history procedure](../Docs/Runbooks/RUNBOOK-relational-history-rehearsal.md)
before upgrading that copy to 0054. Downgrading to 0053 restores its old
registration default and selector without converting existing Graph contents.

## Assertion display projections in 0057

The migration creates a logged derived table and an after-insert trigger on
the assertion records. The trigger stores a version 1 projection at the same
space, assertion ID and opening event as the canonical body. String
literals use a separate column so a read can request only display labels.
Publication rollback also rolls back the projection. Closing an interval
leaves its projection attached to the original version. Before deletion,
a trigger removes only the projection for that exact canonical interval.

The migration takes a short lock on the version table to install the
triggers. It does not rewrite or backfill existing records. Allow the
configured lock timeout to fail the transaction if the table is busy.
The existing reader works with or without this migration. A reader that uses
the derived data must still verify the current head and source authority,
and handle preexisting intervals without projections.

The projected rows contain private World data. Row-level security leaves
access with the owner unless an explicit policy makes it available. The
trigger functions run as the migration owner and are confined to inserts
and deletions on the record table. The migration adds no application
grants. Downgrade removes the derived table, its triggers and functions.

After deploying the reader, an operator using the database owner can fill
the current assertions for one Core space in bounded transactions:

    python -m dungeonmind.infrastructure.postgres.record_display_backfill --space SPACE_ID --batch-size 500 --max-batches 20

The command uses the configured Core database URL and can be repeated for
the same space. It validates the full assertion contract before deriving a
projection. Previously filled intervals and newly published intervals are
skipped. Completion means a run selects no missing current intervals.
Readers use the existing body for a missing projection and always resolve
current access and provenance before showing results.
