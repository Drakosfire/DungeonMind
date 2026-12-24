# Native record append transaction

This private PostgreSQL adapter handles the shared transaction for one
append-only publication. Migration 0032 still prevents a record revision
from being inserted. No application routes requests here. The disposable
integration database removes the check locally and uses an instrumented
companion table to isolate the transaction contract.

## Dispatch

The command owner resolves the authorized request and pins its exact
publication intent and expected parent. Dispatch takes the native source
epoch lock and then locks the existing space. A valid prior publication
under that key is reconciled before comparing the current head. A snapshot
operation or a different command under that key conflicts.

For a fresh publication the owner must recheck access, withdrawal and
dependency membership and generate the exact append under these locks.
Core authenticates the existing parent header and checks the locked plan
against the original pins. The plan contains only new canonical records
and the owner's companion writer. The writer must use the supplied
connection and transaction for all evidence or result data.

The transaction inserts one header, publication event, new intervals and
receipt. It writes the companion and advances the head conditionally. A
final read checks the stored transition against the prepared intent,
including both sets of actual endpoints. Failure rolls everything back.
No full snapshot or read artifact is constructed.

## Reconciliation

Dispatch returns no proof of a save. Reconcile on an independent read-only
repeatable snapshot with the same intent and the owner's companion verifier.
The verifier is given the authenticated receipt, child and bounded endpoint
digests. Only its result may be returned. A missing receipt or a verifier
that withholds the result yields no usable proof. A mismatch fails closed.
A newer head does not change the original operation or its returned IDs.

This contract depends on the linear publication history checked at conversion,
serialized append writers and immutable historical positions. The indexed
current position check rejects a head behind the child. It does not walk
or re-audit the full chain on every edit. Conversion, scoped retirement,
current visibility checks and the concrete source and result adapters must
be in place before switching storage.
