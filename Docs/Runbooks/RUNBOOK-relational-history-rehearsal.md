# Rehearse native record history on an isolated PostgreSQL restore

Use an authorized disposable restore with the original owners, grants and
deletion guard. Keep exports, logs and errors private. Run with the Core
PostgreSQL dependencies installed and enough temporary space for the version
history. This is an offline comparison. It takes one repeatable-read transaction
and can hold a snapshot for the duration of a large import.

Set `DM_REHEARSAL_DSN` to the copy and `DM_REHEARSAL_SPACE` to the native
knowledge space. The role needs read access and temporary table privileges.

```sh
uv run --locked --extra postgres python - <<'PY'
import os
from dungeonmind.infrastructure.postgres.database import PostgresDatabase
from dungeonmind.infrastructure.postgres.relational_history import rehearse_history

db = PostgresDatabase(os.environ["DM_REHEARSAL_DSN"])
print(rehearse_history(db, space_id=os.environ["DM_REHEARSAL_SPACE"]))
PY
```

A successful return means the publication events form one complete parent chain
ending at the current head. Core verified the existing IDs, fingerprints and
references of retained native revisions, then compared every reconstructed
canonical graph byte for byte against the original after staging the full
history. A failure ends the transaction. Investigate the affected copy before
attempting migration. Do not discard unsupported revisions or guess a parent.

Each record is keyed by collection and ID within this single space. It is
present from its first publication position up to, but excluding, the position
that replaces or removes it. Opening a new interval only for differing records
avoids copying unchanged values. Historical out-of-order arrays get explicit
positions to preserve their canonical export. An insertion into a sorted array
does not renumber the rest.

A retired revision remains unavailable by ID. Its surviving rows can include
data absent from every retained revision. A later deletion still needs to
find those rows. Verify their separate residual digest, stage only the
surviving values and compare them again after all intervals are closed.
Unchanged values may span a retirement. A position lookup alone is never
permission to serve a revision. Check its header and retirement status first.

The report separates retained snapshot occurrences from residual occurrences.
The version count includes both. These counts do not measure storage bytes
or online latency. The two temporary tables disappear on commit or rollback.
The rehearsal preserves the current writer, authority and deletion rules.

## Verify a change separately from a full export

For an available parent and child, the importer computes the expected records
that opened or closed by comparing their canonical snapshots. It also verifies
the initial import against an empty set. The first available revision after
a retired gap has no comparable parent and gets full export verification only.

A versioned digest binds these two sets to the space, parent, child and ordered
operation IDs. Each entry includes collection, ID, optional position and
canonical body digest. For readback, PostgreSQL looks up the start and end
positions separately. Each query asks for at most the expected count plus one
so extra rows fail verification, even when no changes were expected. The two
indexes support this lookup independently of the number of unrelated records.

Run the integration test with `-s -k indexed_change_read` to inspect the actual
execution plan. The synthetic fixture inserts one entity ahead of 10,000
unrelated entities. Inspect the two index scans, rows returned and buffer hits.
The plan measures one query after staging, excluding application verification
and publication. Planner choices depend on the data and statistics.

This check assumes a verified mapping from publication position to revision.
It verifies the records changed at one step. It cannot detect unrelated damage
to an interval with neither endpoint at that step. Full historical export
verification remains in place. The digest is an in-memory comparison against
the old authority and does not replace any durable publication receipt.

## Native child identity rehearsal

A proposed record child derives its ID from a versioned header. The header
binds the space, exact parent ID, ordered operations, timestamp, graph schema,
domain, profile, migration origin, command digest, counts and change digest.
A source command covers the validated request, exact source artifact and
revision, body digest and span proofs. A record change covers both the opened
and closed versions. Physical event positions are local to the database.
Existing snapshot IDs and graph digests keep their original meaning.

The PostgreSQL record revision tests stage two successive evidence appends.
Readback first compares the header against an independently pinned ID before
trusting its counts, then verifies only the changed endpoints. A separate
export checks both graphs against the snapshot publisher. This assumes a
verified parent and position mapping. It does not authorize a command, verify
source storage or publish a revision. The live writer still uses snapshots.

## Persist and audit a conversion on a disposable copy

Follow the [0031 storage prerequisites](../../migrations/README.md) first.
Use an isolated, owner-preserving restore with writers stopped. Record the
expected space and current revision ID independently. Keep these pins and
all data private. Use a dedicated PostgresDatabase outside any ambient
transaction. Both functions are in dungeonmind.infrastructure.postgres.record_import.

1. Call `import_record_history(database, space_id=space, expected_head_revision_id=head)`.
   The offline importer locks the existing space, validates the pin and runs
   the complete historical rehearsal. It stores the final intervals together
   and compares their keys, boundaries, positions and exact JSONB text before
   commit. A failure rolls the transaction back. The lock lasts for the
   entire conversion. Budget for both temporary and logged storage.
2. Call `verify_record_import` with the same arguments on a fresh connection.
   Compare both reports. This read-only audit checks every stored export
   against its original and every retired position against the separately
   authenticated residual. An empty graph
   has no rows to import. The audit alone cannot distinguish it from an
   unstaged empty space or certify minimal intervals.
3. If commit acknowledgement was lost, repeat the import with the same pins.
   Existing intervals are compared in place. A nonempty partial import,
   changed head or conflicting interval stops the operation. Preserve the
   failed copy for investigation and use a fresh restore for another attempt.
   Keep the original snapshots, retired residuals and receipts intact.
   Copies made with an importer that skipped residuals may have different
   intervals. Rehearse on a fresh restore instead of repairing such rows
   in place. The existing deletion trigger still discards staged intervals
   on the next confirmed purge. Repeat import and audit after that purge.

These operations do not grant read authority, switch writers or remove the
original snapshots. A later snapshot edit can make staged records stale.
Complete the audit on the pinned copy before allowing any other work there.

## Prove a retained revision is readable without the old snapshot column

On the isolated import, call `read_imported_revision(database, space_id=space,
revision_id=revision)` from the record_import module. The read-only transaction
selects the exact retained header and publication event, reconstructs records
at that position, then verifies the original revision ID, canonical graph hash
and envelope fingerprint. Missing or retired revisions return no result.
An invalid event or conflicting payload raises an integrity error. There is
no fallback to the old snapshot or to a different revision.

The full audit also compares this result against the original snapshot.
The integration test exercises reconstruction with SELECT on the snapshot
column denied. The test role is temporary. Do not grant staging access to
runtime roles. This full export performs work proportional to graph size
and does not provide a scoped interaction read.

## Change storage on an isolated copy

The internal operations in
[record_conversion](../../src/dungeonmind/infrastructure/postgres/record_conversion.py)
own a transaction per call. They never change the schema or privileges.
Through 0050 the two activation constraints prohibit switching storage.
Migration 0051 allows an authorized maintenance transaction to select
storage per World. It converts no rows, changes no grants and leaves the
snapshot default intact. The [integration tests](../../tests/integration/test_postgres_record_conversion.py)
exercise both directions on the shipped schema in a disposable database
and verify refusal to downgrade while record storage is selected.

Keep writers stopped. Use an owner-preserving backup and a dedicated
maintenance connection with access to the complete history and deletion
receipts. Retain the exact space and head independently. Protect the backup
under the same deletion policy as the original. Finish the import and
fresh audit above before conversion.

1. Call `history_storage(database, space_id=space, expected_head_revision_id=head)`.
   It waits for an in-flight transition, rechecks the head, and returns
   `snapshots` or `records`. This checks registration only.
2. From `snapshots`, call `convert_record_history` with those same arguments.
   It locks the space, registration, revisions and staged intervals, rebuilds
   the intervals from the originals, and compares them to the staged rows.
   It then changes the registration, clears all snapshot bodies and verifies
   each retained revision and retired residual before commit. The operation
   preserves original IDs, migration references and receipts. It cannot
   grant deletion authority over an external source.
3. Compare the returned counts with the earlier report. After commit,
   check registration on a fresh connection and compare every
   [retained export](../Contracts/CONTRACT-postgres-record-export.md)
   with the pre-conversion bytes. Retired pins must remain unavailable.
   Repeat the checks after backup and restore. This work reads the whole
   history and belongs outside the ordinary edit path.

If the connection drops during commit, resolve the same pin with
`history_storage` before doing anything else. A changed head requires
investigation. Never substitute the latest head automatically. A returned
mode identifies the committed storage format. Verify the data in that format
before reopening access. Each transition requires its original starting
mode, so a duplicate attempt cannot toggle storage back.

Before any record publication or permanent deletion, use
`restore_snapshot_history` with the original pin to roll back. It rebuilds
the snapshot bodies under lock, verifies them against the intervals and
leaves the rows staged. Repeat the fresh audit above. After a v2 append or
a record deletion, keep record storage and recover forward with the recorded
operations and receipts. Even the first deletion can leave a v1 checkpoint
or an unchanged graph head. An old backup may contain permanently deleted
data and cannot replace the current authority.

## Compare the staged and restored histories

After staging, before changing storage, run the following check with
the same pinned space and head on the stopped copy. Repeat it on a
fresh connection after conversion, after restoring a backup and after
any supported reversal.

```python
from dungeonmind.infrastructure.postgres.record_conversion_audit import audit_record_conversion

audit = audit_record_conversion(database, space_id=space, expected_head_revision_id=head)
```

Keep the first report private and independent of the database. Compare
`history` to the import counts and require both `history` and
`history_sha256` to match the original at every step. Check `storage`
separately. It should be `snapshots` before conversion and after reversal,
and `records` on a converted copy. A mismatch or exception stops the
rehearsal. Preserve the failed copy under the applicable deletion policy.

One read-only transaction checks the complete linear v1 history against
the pin. It verifies each reconstructed export or retired residual and,
where present, compares the original snapshot. The digest includes the
space, head, publication order and IDs, revision fingerprints, retirement
markers, canonical graph digests, exact interval rows, publication and deletion
receipt fingerprints and prospective result fingerprints. For a World
with prospective results, establish a fresh snapshot baseline with 0049
before comparing digests. Conversion verifies the full original command
and allocated records, then stores a proof for each retained result.
Reversal verifies and clears each proof in the same transaction. A missing receipt may only be detectable
by comparison with the independent original. This comparison cannot
prove that the original was complete. Verify grants, source visibility
and consumer behavior separately. After record publication or record
deletion, use forward recovery instead of this conversion check.

## Run the offline command

Use [record_history.py](../../scripts/record_history.py) from the Core
checkout with the locked PostgreSQL extra. This is a maintenance tool for
an isolated, owner-preserving restore with writers stopped. Keep the
backup, pins and reports private. The command never changes constraints,
roles, source permissions or application bindings. Use Core 0051 through
0053 for mixed-storage rehearsal. For a pre-cutover archive, stop at
`alembic upgrade 0053_direct_record_retirement` until the isolated restore
has passed reconstruction and conversion. If the schema refuses conversion,
inspect the installed revision and restore target.

Set `DUNGEONMIND_OFFLINE_DATABASE_URL` privately to the direct PostgreSQL
connection string for the copy, including the database name. Use a
dedicated maintenance account with full visibility and permission to
read `pg_control_system()`. Check the target against the restore record.
The following query on the intended copy identifies the three database
pins. Physical copies can share identifiers, so also verify the endpoint.

```sql
SELECT current_database() AS database, oid::text AS database_oid,
       (pg_control_system()).system_identifier::text AS system_identifier
FROM pg_database WHERE datname = current_database();
```

Prepare a private JSON object with five string fields. Use the database
pins above and the independently recorded `space_id` and
`expected_head_revision_id`. No secret or graph identifier belongs in
command arguments. Keep the original pin even if another write wins.

```bash
uv run --locked --extra postgres python scripts/record_history.py status < target.json
uv run --locked --extra postgres python scripts/record_history.py stage < target.json
```

`status` waits for pending transitions and reports only the registered
storage. `stage` imports the snapshot history, then reopens it to check
the persisted data. Save its verified report independently. An identical
stage retry checks existing rows. Never replace a trusted baseline with
one from an unverified copy.

For the remaining operations copy the five target fields and add the
original report's `history_sha256` string. For `verify` only, also include
`storage` with the expected value `snapshots` or `records`. Other fields
are rejected. After a logical restore update just the three database
pins for the new destination. Retain the original World, head and digest.

| Operation | Input in addition to the five pins | Successful result |
| --- | --- | --- |
| `verify` | Digest and expected storage | Reconstructed evidence matches the baseline in the expected mode |
| `convert` | Digest | Snapshot history switches to records only where the schema permits |
| `restore` | Digest | Original snapshots return before any record append or record deletion |

Invoke each action separately, using the same command form and its own
private input file. For a permitted rehearsal, verify snapshots before
conversion, then verify records, repeat verification on a fresh restore
of that backup, reverse on the second copy and verify snapshots. Both
directions compare the evidence before and after the change inside the
transaction, then read it again on a fresh connection. An attempt in
the wrong direction fails. There is no automatic toggle or retry.

Exit code 2 indicates invalid arguments or pins. Exit code 1 means stop.
A database mismatch, storage mismatch or history mismatch requires
investigation. `activation_fenced` identifies the schema guard. For
`operation_unverified`, a lost response, or `committed_readback_failed`,
keep writers stopped and run `status` at the original pin. The last error
means commit returned successfully. Verify the observed mode against the
independent report before taking further action. If staging lost its
first response and there is no baseline, follow the pinned import retry
procedure above. A changed head or record deletion requires investigation
and forward recovery. Never restore an old backup over newer decisions.

## Lost acknowledgment across conversion

A prepared v1 change may have committed before its caller recorded the reply.
Retry the same signed packet with its original publication ID. Core verifies the
converted receipt, sealed bindings, request and command against the saved child.
The retained parent and child can be opened for historical verification. A
different digest or damaged proof must stop recovery. A packet with no committed
receipt needs a fresh record preparation after conversion. Do not recreate a
snapshot parent or move the current head to settle a journal.
