# Record publication receipt v2

This internal contract covers an exact native record transition. The existing
snapshot publisher, public contract bundles and consumers remain on their
current versions. The two formats cannot substitute for each other.

Before dispatch, the caller pins the space, publication ID, command digest
and full canonical header digest from its own plan. These pins carry no
publication status. The command must include the publication identity. The
header commits to the verified parent, ordered operations, inherited authority
pins, timestamp, command and exact change, including both endpoint counts.

For readback, the repository must authenticate the stored receipt row, resolve
the exact publication event and its child within the same space, and supply
the header and endpoint reader in one consistent snapshot. Both digests are
required. The change digest covers the opened and closed records. The header
digest covers the complete record revision. Neither is a canonical graph hash.

The verifier checks the lookup key, explicit version and published status,
then compares the stored header and receipt. Inconsistent data is an integrity
error. A different command bound to that same key is an idempotency conflict.
A matching command with a different child header fails the prepared intent
check. Only the original verified counts may bound the two endpoint queries.
The reader must return all matches with one extra sentinel in each direction
to detect unexpected records.

Reconcile by original publication identity after a lost response. A newer
head cannot replace the pinned child. A missing receipt or failed readback
does not establish success. Separate checks still govern result bindings,
source bytes and provenance, withdrawal, retirement and current access.
This contract does not activate a writer or authorize exposing a result.
