# Searchable source lifecycle

Target integration contract. No wire, schema or historical receipt changes in this document. Apply [ADR 22](../Decisions/ADR-0022-independent-library-and-agent-harness-boundary.md) and [ADR 28](../Decisions/ADR-0028-native-text-source-evidence-admission.md) together.

## Publication

A consumer supplies an authorized immutable revision, original text, stable origin, scope and digest. Its domain adapter supplies typed annotations and passage geometry. Core validates exact byte ranges, membership, identity and proof. Admission must support search before any semantic extraction or entity and assertion publication. No product editor, conversation or inference state belongs in Core.

A whole-body binding can witness the original without proving passage coverage. Distinguish source receipt, searchable coverage and Graph contribution. Verify coverage against the committed revision. Report unsupported sizes, partial span coverage and missing terms explicitly. Require a versioned compatible extension if the existing span or body bounds cannot represent the source. Do not silently truncate, mutate prior receipts or redefine a whole-body span as a query match.

## Discovery and opening

Consumers need a governed way to enumerate eligible current references for an authorized scope. Exercise existing source metadata, search_admitted_native_spans and exact opening before adding APIs. Search returns matching references and coverage state without bulk prose transfer. Open only requested, authorized ranges with revision and digest proof. Allow a consumer to refine ordering without rescanning source bodies. Product classification and session meaning stay in the domain adapter.

Recheck visibility, withdrawals and authority at use. Keep exact historical reopening distinct from fresh selection. A stale reference cannot authorize a different revision. Repeated publication of the same intent must not duplicate evidence. Conflicting or out-of-order submissions must not replace a newer revision.

## Acceptance

Use real governed persistence and authorized query operations. Demonstrate create, edit, restore, concurrent change, duplicate delivery, interruption recovery, visibility loss and withdrawal. Include both ordinary text and typed sources, an empty body, oversized or incomplete coverage and a prior whole-only receipt. Verify exact original UTF-8 slices and exclusion of unrelated paragraphs with semantic processing disabled. Preserve old read and replay contracts. A no-match result must remain distinguishable from incomplete search without revealing protected source identities.
