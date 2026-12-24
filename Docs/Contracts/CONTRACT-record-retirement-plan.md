# Checking historical impact before permanent graph deletion

The internal PostgreSQL planner covers only the graph portion of an entity
or assertion purge. Run on an isolated copy in one read-only repeatable
snapshot with `lock_sources=False`. It takes a validated deletion request
and verifies the source inventory before returning physical version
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
extension and new-interval publication IDs.

The existing source inventory verifies snapshot receipts as before. A record
source must agree with its stored publication, exact evidence rows and
companion. Recover the request from the original UTF-8 bytes, descriptor
fields, origin, ordered bindings, spans and evidence metadata. Recompute
the command against the authenticated revision and check both the admission
fingerprint and the span index. A missing admission for an evidence change
or an extra admission stops planning. Withdrawal still protects the original
revision and prevents reuse. The audit grants no source access and supplies
no caller-visible operation result.

The lock-taking variant requires the caller to hold the source epoch and
space locks in the existing order. It locks publications and admissions
before record proof readback.

The planner writes nothing. It cannot authorize deletion, certify source
ownership, or replace confirmation. The [existing deletion contract](CONTRACT-confirmed-native-deletion-v1.md)
still governs scope, source verification, inventory, locks, consent and
replay. A future writer must recompute impact under lock, remove derived
rows and selected versions, verify survivors, retire affected pins and
publish an independently verifiable child in one transaction. Keep the
activation constraint and staged invalidation policy until that is supported.
