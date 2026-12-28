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
