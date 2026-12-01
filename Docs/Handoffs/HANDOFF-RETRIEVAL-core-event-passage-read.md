# Core Event-backed passage read

**Active.** The Core lane adopts the Buddy handoff under the owner’s explicit
approval of the verified projection extension. Codex is the Core implementer.
The implementation branch is `codex/core-event-passage-read`, based on
`85d8835c886aae7ecae08604397f5095f1a47cb0`.

One Core PR precedes the Buddy consumer. Core #294, #295, and #298 were
checked for overlap. The slice builds on Core main independently of those PRs.

## Core write scope

- `Docs/Handoffs/HANDOFF-RETRIEVAL-core-event-passage-read.md`
- `src/dungeonmind/application/vnext/_selective_read_proof.py`
- `src/dungeonmind/application/vnext/event_passage_reads.py`
- `src/dungeonmind/infrastructure/postgres/selective_query.py`
- `src/dungeonmind/infrastructure/postgres/selective_read_projection.py`
- `src/dungeonmind/infrastructure/postgres/vnext_sources.py`
- `tests/unit/test_vnext_selective_read_proof.py`
- `tests/integration/test_postgres_selective_query.py`

## Existing proofs

Version 1 stays readable for its existing consumers. The Event read requires
version 2. Pass `include_source_support=True` to the projection publisher for each pinned
revision needed by the consumer. It verifies the original revision and legacy
proof before adding authenticated source postings and updating the activation
in the same transaction. Deploy readers that understand both proof versions
before publishing version 2 proofs.

Core qualification requires the separate Q04 and Q09 witnesses, exact citation
reopening, authorization and truncation tests, and measured typical and
maximum source scope. Buddy activates the consumer after reviewed Core merge.

## Candidate callable and bounds

Call `read_selective_event_passages` in
`dungeonmind.infrastructure.postgres.selective_query` with the Core
repository, current projection request and source audience, exact pinned
domain and semantic profile, domain admission policy, and an
`EventPassageRequest` from `dungeonmind.application.vnext.event_passage_reads`.
The passage request names the same Graph revision and up to 48 exact source
artifact/revision/body-digest pins. It also supplies four domain/profile
terms for the placement predicate, label predicate, observed claim mode,
and temporal schema. Supply these from the owning adapter's fixed domain
configuration. The read opens a fresh source epoch. Consumers must reacquire
the caller's current authority before reuse.

The exact posting lookup reads at most 48 source directory rows and 64
pages of at most 32 assertion/evidence pairs, including candidates later
excluded by admission. Page selection takes one page per source before
advancing to the next page, ordered by the canonical source key. The read
then selects at most 128 candidate subjects, omits any subject with more
than 32 assertions, and omits subjects with relevant assertions citing
more than 16 evidence IDs each. The limits apply before downstream
Graph fact loads. The existing activation verifier still hashes the
primary Graph representation in PostgreSQL and opens the revision proof
directory. The existing native source metadata verifier works over
source-local receipts and their mirrored proofs. Those costs are outside
the posting limits and need separate measurement at serving scale.

Return at most 32 Event/span records and at most 32,768 bytes for their
canonical UTF-8 JSON array. Sort by artifact, source revision, byte start,
byte end, Event ID, placement assertion ID, and evidence ID. Each record
contains the visible label, timeline target, source pin, and original span
identity, interval and digest. No source body is transferred by the
metadata reader. PostgreSQL hashes the stored source bytes for selected
span proofs to reject same-length corruption before returning metadata.

`complete=True` includes a verified empty result. `complete=False` can
carry verified results and means unreturned evidence is unexplored. Keep
ordinary offers and avoid extra reads or controller rounds solely on
truncation. Invalid pins/terms raise `ValueError`. Missing activation or
an older proof raises `PersistenceUnavailableError`. Detected binding or
proof corruption raises `PersistenceIntegrityError`. These errors return
no passage result.

## Candidate measurements

Disposable PostgreSQL 16 fixture, first and immediate repeat reads. Both
runs opened a fresh read scope. The fixture had warm database buffers
from setup, so the first-read column is not a server cold-cache benchmark.

| Witness | Source pins | Selective rows fetched | Result rows / bytes | First / repeat |
| --- | ---: | ---: | ---: | ---: |
| Q04 | 1 | 13 | 2 / 1,340 | 12.87 / 12.44 ms |
| Q09 | 1 | 13 | 2 / 1,342 | 11.09 / 11.37 ms |
| Q04 | 47 | 13 | 2 / 1,340 | 16.18 / 16.13 ms |
| Q09 | 46 | 13 | 2 / 1,342 | 17.92 / 18.03 ms |
| Q09 | 48 | 13 | 2 / 1,342 | 17.41 / 16.66 ms |

Large scopes above are synthetic, with the two real postings in the last
input source and no postings in the additional sources. Both spans
reopen using the ordinary exact citation reader. A one-record limit
returns the first sorted span and marks the result truncated. The 46–47
retained campaign/session-pair runs, dense work-cap coverage, serving
revision publication digests, and actual rollback reader compatibility
are still pending qualification. A new read can consume v1 and v2 for
ordinary operations, but pre-change readers require v1. Do not re-activate
a serving revision while its rollback reader still requires v1.

## Admission before work limits

The candidate now seals assertion partitions by scope, visibility, and
lifecycle or standing. It checks those coordinates before spending either
the source page budget or the per-subject assertion budget. A PostgreSQL
regression verifies that 3,008 GM-only placements and 40 GM-only labels on
the visible Event leave the player's two extents and complete disposition
unchanged. Full admission still runs before assembling output.

Partition directory enumeration is distinct from posting rows and is not
covered by the page cap. Later evidence-chain and custom policy exclusions
still need work-limit non-interference proof. Buddy's current read-context
builder uses the built-in AlwaysAdmitPolicy after Core's generic gates;
that does not remove the evidence-chain requirement.

Source and subject partitions also seal the exact immutable evidence
dependencies of their members. The reader verifies each distinct evidence
record and applies Core's existing evidence gate against current source
provenance before either posting limit. The player regression also passes
when otherwise public placement assertions cite a GM-only source.
The number of distinct selectors and their evidence dependencies remains
outside the posting limits. The current timings and row counts predate
this extra admission wave. Custom policy and end-to-end work bounds
remain open review items.
