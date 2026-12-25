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

## Correspondence with a pre-conversion publication

To recover the original v1 receipt and ordered result bindings for a
previously admitted entity, call `read_converted_publication_if_active`
with the World, selected revision, publication and entity. Authorize all
four in one read transaction. The publication must have existed at that
revision. Verify the receipt, deterministic allocations and conversion
proof against the records at the original event. Only a snapshot World
delegates to the existing reader.

This read never converts v2 receipts into v1. A caller must still check
the original source, current access and correspondence to the selected
statement. New writes and retries retain their own verification protocol.

## Resolving one entity operation across both receipt versions

Use `read_record_allocation_if_active` for an authorized publication
and entity creation operation at a retained revision. Pin the World,
revision, publication and client operation. When checking an existing
entity also supply its durable ID. The host authorizes that exact selection
before lookup. Only a snapshot World delegates to its existing reader.

An empty lookup means the record-backed World has neither a receipt nor
a result for the operation. This outcome is valid only when resolving an
operation without a known entity. A missing companion, future publication,
damaged proof or different entity is an error. A match retains the original
receipt version and all verified ordered bindings. The v2 check verifies
the exact opened records against the child and its command. The v1 check
verifies the original conversion proof at the publication event.

This lookup establishes allocation only. Before returning a statement or
recognizing a retry, verify the intended meaning, evidence, selected entity,
current authorization and withdrawal state. Never infer permission to send
an edit from an absent result.
