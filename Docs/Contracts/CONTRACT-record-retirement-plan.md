# Checking historical impact before permanent graph deletion

The internal PostgreSQL planner covers only the graph portion of an entity
or assertion purge. Run on an isolated copy in one read-only repeatable
snapshot. It takes a validated deletion request and the revision IDs from
an independently verified source inventory. It returns physical version
keys and the digest of the surviving graph at each affected position.
Keep the plan private. It includes durable IDs.

PostgreSQL selects intervals by ID, alias target, assertion subject and typed
entity reference. A change in the target of a relationship can place only
one version of that relationship in the plan. Verify the selected set at
every event against the existing deletion rules. Account for every selected
row even if a row spans many positions. Check previously retired residuals
against their separate digests. No retired pin becomes readable.

The current record writer only appends. The planner authenticates that
suffix once, including the original snapshot anchor, and uses the same
native encoder as historical export at each record position. It refuses a
closed record transition, an interleaved snapshot, an incomplete source
inventory and retirement of a source proof. It checks coverage of admission,
extension and new-interval publication IDs. Verifying the source receipts
themselves remains the caller's responsibility.

The planner writes nothing. It cannot authorize deletion, certify source
ownership, or replace confirmation. The [existing deletion contract](CONTRACT-confirmed-native-deletion-v1.md)
still governs scope, source verification, inventory, locks, consent and
replay. A future writer must recompute impact under lock, remove derived
rows and selected versions, verify survivors, retire affected pins and
publish an independently verifiable child in one transaction. Keep the
activation constraint and staged invalidation policy until that is supported.
