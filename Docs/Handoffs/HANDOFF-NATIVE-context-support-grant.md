# P1 · Explicit support for an admitted context interval

17 December 2026 · Core · core/p1-support-binding · review requested

## Outcome and authority

A trusted publisher can request an independent support binding for one exact context interval at its original admission. It must supply the current World authorization, audience and source policy. The kernel checks the locked head and epoch, original admission, immutable span, current role, visibility and bytes. This library operation does not authenticate an end user. See [architecture §§2–3](../Architecture/ARCHITECTURE.md) and [the original admission boundary](HANDOFF-NATIVE-text-source-evidence-admission.md). Base 063b7a733d40697554d9b287223609de87344f2b.

## Contract and review order

1. In contracts/vnext/native_source.py, construct NativeContextSupportGrantV1 from the ordinary extension fields plus grant_version equal to dm_native_context_support_grant_v1 and context_evidence_ref_id from the original admission. Supply exactly one support span, no new domain annotations, identical UTF-8 offsets and slice hash. Never deserialize an arbitrary client payload into a trusted publication operation.
2. Pass that typed request through publish_native_source_evidence_extension. The application planner verifies the named proof. Memory and PostgreSQL filter only that original proof before adding every other reserved interval. Ordinary duplicates, ambiguous roots, second grants, wrong sources and mismatches remain closed. Exact intent includes the discriminator and evidence ID. Replay rechecks both roles and current access. Privileged historical recovery still returns metadata only.
3. The existing V1 receipt carries a distinct logical span and evidence ID for support. One immutable body and one distinct byte interval remain. Each role owns a proof, since a pin authenticates both IDs. No byte copy, role mutation, schema migration or budget exception. The original context span still fails support lookup. Resolve the new span via get_native_source_publication_support, then use governed existing_support with fresh parent, epoch, authorization and policy. A lookup alone conveys no read right.
4. PostgreSQL locked extension and governed publication now forward the configured source projection, including on replay. Hosts must keep their policy coherent through commit and use current authorization before reuse. No new controller, cache or guest path. Full-source intervals remain inaccessible to bounded passages. Never retry a refused passage through an automatic whole-source read.

## Acceptance and stop conditions

Use separate environments for core-only and optional adapters. The integration suite truncates its configured database. Use only a disposable instance.

```sh
uv sync --locked
uv run --no-sync pytest -m 'not integration'
uv sync --locked --extra postgres --extra api
uv run --no-sync ruff check .
uv run --no-sync pyright
uv run --no-sync pytest -m integration
uv run --no-sync pytest tests/integration/test_postgres_context_support.py
```

The synthetic producer/consumer fixture exercises both interval shapes, duplicate and overlapping cases, access, stale state, retries, concurrent writes, policy changes, joint and alternative support, cached withdrawal, byte damage, retirement and deletion. Require fail-closed denial without durable residue and unchanged ordinary source tests. Stop on any excess visibility, authority drift, broken recovery or transfer exception.

## Handback and rollback

Keep the grant disabled in consumers until review. Stop issuing new grants to roll back. Retain the existing V1 readers, projection checks and immutable receipts. Retain the versioned request handler for outstanding reconciliation. Never downgrade away the current-policy fix. An older writer cannot interpret a new grant request. No client adoption, production enablement or release follows from this change.
