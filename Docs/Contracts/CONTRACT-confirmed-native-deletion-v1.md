# Confirmed native deletion v1

This is the PostgreSQL authority for [OverMind #119](https://github.com/Drakosfire/DungeonOverMind/issues/119).
The feature is inactive until the host supplies the guard, records consent,
coordinates local writes and composes the matching WorldKeeper adapter.

## Server boundary

Use `dungeonmind.infrastructure.postgres.vnext_deletion.PostgresDeletionAuthority(database, guard=...)`.
The guard is mandatory. It takes a validated, frozen `DeletionRequest` and
`"preview"`, `"confirm"` or `"receipt"`. Its context manager must yield an
independently resolved `DeletionScope` and hold the host lock until exit,
including through the native commit. Both models live in
`dungeonmind.contracts.vnext.deletion`. Only the trusted backend constructs
them. Screen labels, model output, ordinary write permission and request
parameters cannot authorize a purge.

| Method | Required keyword arguments | Result |
| --- | --- | --- |
| `preview` | `request` | Read-only repeatable snapshot, counts, protection counts, state and preview SHA-256 |
| `confirm` | `request`, `preview_sha256`, `purge_id`, `confirmed=True` | Independently readable terminal receipt or the identical previous outcome |
| `receipt` | `request`, `preview_sha256`, `purge_id` | Matching durable receipt or no known outcome. Never initiates a write |

The request wire is `DeletionRequest.wire()`. Required fields are a stable
canonical UUID `operation_id`, `owner_subject`, `managed_world_id`, `space_id`,
positive integer `catalog_revision` and `binding_version`, `inventory_sha256`,
`target_kind`, `target_id` and exactly one revision or reservation field.
Use `expected_revision_id` from the current native head except for a proven
absent reservation (below). Only PDFs include `content_sha256`. Keep the request, both
previews and confirmation privately. The host must reauthenticate the actor,
check exact ownership, resolve one exclusive binding, lock local dependencies,
and compare the local inventory on every active attempt. Reject ambiguous,
shared, guest, unowned, delegated or in-flight operations before exposing counts.

For confirmation, the host must first commit its local write fence and record
`fenced_request_sha256=canonical_sha256(request)`, `confirmed_preview_sha256`
and WorldKeeper's deterministic `confirmed_purge_id`. The guard needs those
three fields on confirmation and receipt reads. Use `mode="active"` and
`exclusive=True` only with current ownership and exclusivity proven.
`mode="recovery"` can use the original binding and owner from a protected
operation journal after local deletion. It can only return a prior outcome.
Never accept a client-provided scope. The preview digest binds the exact request,
counts and native inventory. A physical row version change can conservatively
invalidate it even if the current graph head is unchanged.

## Exact impact

| Kind and ID | Effect | Protected or blocked |
| --- | --- | --- |
| `world` with the bound space ID | Remove that space's native history, head, publications, source rows, PDF bodies, indexes and allocation receipt. Advance source authority. | Refuse classic, migrated and operator-backed authority. Keep global policy, other spaces, hashed identity fences and deletion receipts. |
| `entity` with an entity ID | Publish a verified child without that entity, its aliases and typed inbound, outbound and self assertions. | Keep other entities, unrelated assertions, evidence and sources. |
| `assertion` with an assertion ID | Remove only this published assertion and publish a verified child. | Keep endpoints and evidence. |
| `pdf_revision` with a source revision ID | Remove one active unwithdrawn public upload matching its admission identity and actual SHA-256. Advance source authority, leave graph head unchanged. | Reject missing dependency counts, host citations, publishing work, shared-byte references, derived text, graph evidence including historical regions, and dependent publications. Equal-content uploads remain independent. |

Graph-object deletion permanently retires **every affected exact snapshot**.
The original authenticated headers remain for ancestry. The payload column
retains only surviving records under a separate digest. Old pins cannot reopen
any part of a retired snapshot, including unrelated items in that snapshot.
Read artifacts and selective projections for those pins are removed. The host
must check outstanding receipt consumers, historical pins and shared releases
across the space before granting exclusivity. Refuse retirement of a source
proof's introducing snapshot. No rewriting of citations, prose, independent
sources, or retained identity-only publication metadata is implied.

Counts for entities, assertions, aliases and evidence describe the full current
graph, including hidden rows. Revisions count affected historical payloads,
including previously retired residuals when applicable. Publications are a
subset of receipts. `affected_rows` counts pre-existing physical rows changed
or removed in the native space, including the head update for an object.
New receipt, child and index inserts and the global epoch update are excluded.
`protected_shared` describes retained data in this scope. It includes sources,
receipts and surviving graph records, even if no other user shares them.
These dimensions overlap. Never add them together. No cross-owner census is
returned.

PDF blockers count unique region evidence identities, revisions containing those
references and publication receipts separately. Citations include per-revision
assertion and alias links plus derived text admissions and host-local references.
The host counts only dependencies it owns to prevent double counting.

For a PDF the host must explicitly supply `dependent_citations`,
`dependent_publications` and `shared_byte_references`. All three must be zero
under lock. Key on bound space and exact revision. The SHA-256 validates bytes.
Never use it as a deletion selector. This storage version has private row-local
PDF bytes. A shared store would require a separate reference-owner contract.
The canonical list is `list_public_native_pdf_revisions(space_id)`. Use
`get_native_pdf_source` for exact lookup. Withdrawal has different semantics.

## Recovery and delivery

A single native transaction checks the confirmed inventory again, performs
bounded writes, verifies survivors and records the receipt. Destructive writes
serialize with source authority and the space writer. A failed transaction rolls
back entirely. Preview and confirmation verify source and publication records
before filtering dependencies. Corrupt metadata stops deletion. The append-only
ledger binds the space, target kind, target key, allocation and PDF artifact
keys to the receipt fingerprint. If either copy of a space or target identity
drifts, writes covered by the deletion triggers stop for the affected space.
Delayed publications cannot restore a deleted entity through an alias, assertion
subject or typed entity reference.

A connection loss can hide a successful commit. Read the same
receipt, then retry only that exact confirmed operation if still unresolved.
Retain the local fence until idempotent local cleanup succeeds. A conflicting
key, corrupt proof or stale preview cannot authorize an automatic replacement.
Use the typed `DeletionRefused.reason` and optional `details["blockers"]`
counts. Withhold local cleanup on an uncertain result.

Use [the 0027 cutover procedure](../../migrations/README.md) before upgrading
any readers. From 0025, apply 0026 and `0027_deletion_guard_owner` in a single
transaction. Serving on 0026 alone can break ordinary writes. The runtime
needs to read `knowledge_revisions.retired_payload_sha256`. Keep deletion
receipts private to the native authority and its restricted trigger owner.
Upgrade all consumers before enabling deletes. A populated deletion ledger refuses
downgrade. Limit lock waits and measure confirmation on large disposable
histories before rollout. Object history processing is linear in stored graph
volume and serializes source writers during confirmation. Drain old read
contexts and invalidate host projections, exports and cached selections.
This removes live authority records. Backup retention, replicas, previous
exports and independently stored copies need their own policies.

Run the deletion, PDF deletion and migration integration tests only with an
isolated disposable database. Run `tests/integration/test_worldkeeper_confirmed_deletion.py`
with the matching WorldKeeper source checkout on `PYTHONPATH` to exercise the
real adapter and recovery after a lost commit response. Without that checkout
the optional consumer tests skip.

### Space identity exclusion

Schema 0028 enforces one live or permanently retired claim per World
identity. Even a first publication with a snapshot older than retirement
must lose a conflicting insert. If the creator wins, the competing
retirement must roll back. Recheck the original receipt after interruption.
An active World still requires the exact existing head.

### Uninitialized World reservation

For a never-initialized World use `target_kind="world"` and the exact
reserved space as both `target_id` and `space_id`. Send the host's
`absent_provisioning_id` instead of `expected_revision_id`. The trusted
guard must resolve that same reservation ID independently and exclude
first publication through confirmation. Never infer a reservation from
a missing head or substitute a native allocation ID. Reject any prior
native evidence or conflicting authority. A partially initialized World
requires separate proof of origin and a fresh review.

All native impact and protected counts are zero. Include actual Buddy
dependencies and counts in the owner review. Confirmation writes the
receipt and acquires the 0028 retirement claim atomically. It never
creates or purges graph rows. If a competing creation wins, the receipt
cannot commit. Recovery verifies the original receipt and retired claim.
Preserve the host fence until authoritative settlement.

The dedicated deletion connection requires SELECT on
`dungeonmind.world_identity_claim` to verify retirement. Never grant it
direct claim writes. Keep the ordinary runtime isolated. Do not enable
this path until the matching WorldKeeper and Buddy contracts are deployed.

### Settle an interrupted command (held for coordinated adoption)

Schema 0029 and the upgraded authority are required. Apply the migration
with writers drained. Give only the dedicated deletion authority SELECT
and INSERT(operation_id, purge_id, cancellation, fingerprint) on
dungeonmind.deletion_decision. The trigger alone inserts success markers.
Keep both ledgers and their guards together through restore. Verify both
outcomes after restore before activation. Never downgrade a populated ledger.

Call decision with the original request, purge_id and preview_sha256.
This read-only call returns None for an unresolved operation. Preserve the
host freeze in that case and on any error. The receipt method remains
success-only and refuses a cancelled command.

Only an active exclusive owner guard with cancellation_authorized set
independently by the server may call cancel with the same arguments.
Recheck the pinned request and consent against the pending journal under
lock. Neither settlement method depends on the current head or PDF usage.
Confirmation and cancellation serialize on the same operation lock.
Both settlement methods return one of the following terminal results.

* A committed status carries the original receipt in receipt. Finish only
  outstanding cleanup, even when this result came from cancel.
* A cancelled status carries dm_deletion_cancellation_v1 in cancellation.
  Verify the IDs and both digests against the original pending claim.
  Only release the matching freeze after ruling out any contradictory
  acknowledgement or cleanup. A future deletion requires a new operation,
  preview and confirmation.

After a lost response read decision again. Never infer cancellation from
an absent receipt, a conflict or a timeout.
