# Auditing a pinned native graph

Use the internal `record_export.export_record_graph` only on an isolated
copy. Supply a space and an independently retained revision ID. Missing,
retired and other-space pins yield no bytes. A retained revision with
damaged proofs fails verification. The function returns canonical UTF-8
graph bytes. No new digest is persisted.

## What the audit verifies

One read-only repeatable-read transaction sees the headers, publication
events, receipts and record intervals. A v1 pin reconstructs its original
array order and verifies the full graph digest, envelope fingerprint and
revision identity without reading the snapshot column.

For a v2 pin, check the single publication chain and walk the pinned parent
links back to a retained v1 anchor. Each record header must match its ID,
event and parent descriptors. Check one receipt per child and authenticate
both sets of changed rows, including unexpected closes. Verify the anchor
against its original v1 proof. Together these checks cover inherited rows
as well as the requested transition. The final graph uses the same native
encoder as a source publication, including model defaults and ID ordering.
An imported snapshot's array order remains specific to that snapshot.

This audit scans history and materializes complete graphs. Keep it out of
preparation, dispatch, operation reconciliation and ordinary queries. Its
scope is graph integrity. It cannot establish a user's current permissions,
visibility, evidence availability or agreement with independently prepared
intent. Those checks remain with the command owners. The current audit
covers imported snapshots and the append-only record path. Retiring an
ancestor of a retained record child will require a verified replacement
anchor before enabling permanent deletion on record-backed Worlds.

## Looking up descriptors at a retained revision

For a caller that only needs the graph schema and descriptor references,
use `read_retained_record_metadata_if_active` with the exact World and
revision. Authorize that pair inside the read transaction. The adapter
checks the registered head and selected publication without loading graph
bytes or record bodies. A retained snapshot returns `None` for the existing
snapshot reader. A missing or retired pin fails closed.

The revision can be historical. The source epoch is current. This lookup
does not authorize fact reads, verify an export or establish an expected
parent for a write. Each of those operations keeps its own checks.

## Proving retained ancestry

Use `read_retained_record_lineage_if_active` when the caller needs the
chain from one revision to a particular ancestor. Authorize the entire
interval in one World. The reader verifies publication headers in a
read-only repeatable read and returns both endpoints, newest first.
The selected revision may itself be historical. A missing, reversed,
damaged or retired link fails the read. Snapshot storage delegates to
the existing reader.

A v1 link carries its original graph payload digest. A v2 link carries
its record header digest in a separate field. Neither proves that a
source can still be opened. The caller verifies the original receipt
and current visibility separately. No graph or record body is read.
