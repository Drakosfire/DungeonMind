# Reviewed vocabulary changes

The pure planner in `application/vnext/record_vocabulary.py` accepts an
already authenticated parent and exact record bodies. It has no write path.
Never treat a plan or the expected child ID as a publication receipt.

The domain owner reviews each meaning, direction, allowed term value and
endpoint pair, including extensions. Core checks the original body digest,
profile and domain identity, structural integrity, predicate value kinds
and reference integrity. The profile's classification list is advisory in
native reads. Core cannot infer the meaning of an arbitrary term reference.
The domain owner must also check every assertion against the target domain
vocabulary. Adopt any required additive profile separately before planning.

Only a term reference replacement or an entity relationship rename with
optional endpoint reversal is expressible. Literal assertions, evidence,
entity IDs, metadata and list positions remain unchanged. Sort unique edits
by assertion ID. Use the exact current body including omitted defaults,
and its position override. Hash the canonical wire form. A changed parent
requires a new review.

On a private disposable copy, compare every original and proposed row
and independently verify both sides of the change digest. Plan recovery
using a new publication ID and the proposed child as parent. Require exact
reconstruction of every original assertion body and position. After another
write the inverse is stale. Never restore a backup over intervening writes.

Run `uv run pytest tests/unit/test_vnext_record_vocabulary.py` for both
graph schemas, deterministic replay, authority drift and inverse checks.
Production remains gated on locked publication, receipt verification,
disposable storage recovery and product acceptance.

## Operator publication on record storage

Use schema `0055_record_vocabulary` as the record table owner. Never grant
the runtime UPDATE. Deployment order is the reviewed schema, readers that
recognize the selected profile, a separately receipted profile adoption
if needed, then the reviewed assertion change while ordinary writes are
paused. Check fresh capacity, the World binding and recovery evidence.

Use `infrastructure/postgres/record_vocabulary.prepare_vocabulary` on the
exact parent. Save the request, returned intent and inverse privately.
Pass that exact intent and request to `publish_vocabulary`. It replans
under the epoch and space locks, closes only the selected assertions,
inserts their successors and advances the head atomically. The database
checks each pair and receipt at commit. A fresh read authenticates the
receipt and both sides of each replacement. Retry the same request and
intent after a lost response. A retry after descendants proves the
historical commit only. Verify the actual serving head independently.

Recovery is another reviewed publication from the exact child, using
`plan.recovery` and a fresh ID. Compare original wire bodies including
their order overrides. An additive profile adoption stays in history.
Downgrading the schema stops new vocabulary changes without undoing data.
Permanent deletion audits intact vocabulary transitions against the receipt
and every pair. After a confirmed erasure, require matching surviving pairs,
the original signed-off receipt and the authenticated deletion residuals.
Erased intervals cannot provide a publication proof. Other closed dependencies
remain unsupported. Test this boundary with the isolated sequential assertion,
entity and World removal in test_postgres_record_vocabulary_retirement.py.

Run the PostgreSQL tests in `tests/integration/test_postgres_record_vocabulary.py`
against a dedicated loopback test service with the recovery schema.

## Owner-reviewed lifecycle change on 0056

A lifecycle publication uses the same owner-only preparation, locked commit,
verified receipt and recovery functions. Supply a VocabularyRequest with
schema_version dm_record_lifecycle_v1 and only LifecycleEdit entries. Each
entry names the exact assertion ID, its current canonical body hash and the
opposite explicit lifecycle. The operation changes only metadata.lifecycle
on audience-schema assertions. It cannot remove evidence, modify a claim,
alter a term or grant access. Historical record bodies remain readable.

Before committing, review the complete disposition list, freeze writers,
check all affected feature dependencies and retain the verified inverse.
Verify current application projections exclude retracted assertions while
historical reads still return original bodies. Recovery is a new publication
against the exact child. A schema downgrade is refused once lifecycle history
exists. Use forward recovery thereafter. Do not grant UPDATE to the runtime.
