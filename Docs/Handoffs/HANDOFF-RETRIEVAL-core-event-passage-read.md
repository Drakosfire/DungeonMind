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
- `src/dungeonmind/application/vnext/admission.py`
- `src/dungeonmind/application/vnext/event_passage_reads.py`
- `src/dungeonmind/infrastructure/postgres/selective_query.py`
- `src/dungeonmind/infrastructure/postgres/selective_read_projection.py`
- `src/dungeonmind/infrastructure/postgres/vnext_sources.py`
- `tests/unit/test_vnext_selective_read_proof.py`
- `tests/integration/test_postgres_selective_query.py`

## Existing proofs

Version 1 stays readable for its existing consumers. The Event read requires
version 2. Pass the owning adapter’s exact `event_terms` to the projection publisher
for each pinned revision needed by the consumer. The publisher seals these
terms, and the Event read refuses a request with different terms. It verifies the original revision and legacy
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
| Q04 | 1 | 18 | 2 / 1,340 | 18.89 / 17.71 ms |
| Q09 | 1 | 18 | 2 / 1,342 | 15.37 / 15.26 ms |
| Q04 | 47 | 18 | 2 / 1,340 | 24.02 / 23.17 ms |
| Q09 | 46 | 18 | 2 / 1,342 | 22.34 / 22.37 ms |
| Q09 | 48 | 18 | 2 / 1,342 | 21.70 / 21.07 ms |
| Q09 dense | 48 | 2,239 | 2 / 1,342 | 74.70 / 71.93 ms |

Large scopes above are synthetic, with the two real postings in the last
input source and no postings in the additional sources. Both spans
reopen using the ordinary exact citation reader. A one-record limit
returns the first sorted span and marks the result truncated. The 46–47
retained campaign/session-pair runs, serving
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

Partition directory enumeration has its own publication-time limits below.
The custom-policy path applies full admission before its posting and subject limits. Buddy's current read-context
builder uses the built-in AlwaysAdmitPolicy after Core's generic gates;
that does not remove the evidence-chain requirement.

Source and subject partitions also seal the exact immutable evidence
dependencies of their members. The reader verifies each distinct evidence
record and applies Core's existing evidence gate against current source
provenance before either posting limit. The player regression also passes
when otherwise public placement assertions cite a GM-only source.
Before activation, the publisher checks the worst possible 48-source
directory read and the worst 128-subject directory read independently.
Each wave allows at most 8,192 partition entries, 16,384 candidate members,
16,384 evidence reference occurrences, and 4 MiB of canonical directory data. Each
metric sums the largest allowed set of buckets for that metric. An
oversized revision cannot activate Event proof v2. The test also verifies
that an existing v1 proof remains active if this qualification fails.

These are directory and dependency bounds for a qualified revision. The
measured selective-row totals omit the provenance receipt queries and
primary Graph verification. Total database work and serving-size qualification remain open review items.

Custom policy uses the qualified member ceiling to admit the entire
eligible wave first. It then keeps at most 2,048 allowed postings in
deterministic page traversal order and checks the 32-per-subject cap
after policy admission. The dense custom-policy fixture rejected 3,008
otherwise visible placements and 40 conflicting labels while preserving
both exact spans and the complete disposition. At 48 pins it fetched
3,313 selective rows and took 229.62 / 194.91 ms first / repeat with
warm database buffers.

The scheduler advances one page per source in canonical source-key
order, even when a source has many admissible partitions. A fixture with
64 partitions on the first source still returned both exact spans from a
later source and reported truncation. Undeclared assertion metadata,
claim modes, and temporal schemas are rejected before page and subject
caps. At dense scope, a fixture with 3,008 undeclared-metadata placements
and 40 undeclared labels preserved both spans and complete disposition.

SQL instrumentation counted SELECTs and rows returned to the client,
including provenance and activation reads. Typical one-pin Q09 used
33 SELECTs and 35 returned rows at 16.18 / 15.58 ms first / repeat.
Sparse 48-pin Q09 used 33 SELECTs and 129 rows at 22.08 / 22.84 ms.
Dense 48-pin Q09 used 33 SELECTs and 2,538 rows at 76.15 / 73.60 ms.
The dense custom-policy case used 47 SELECTs and 3,618 rows at
223.97 / 191.26 ms. These timings use warm database buffers. Returned
SQL rows exclude PostgreSQL internal work, including rows rejected by a
plan node and bytes hashed to verify the Graph and selected sources.

The retained Elderwyld Graph revision
`rev:5293c1b237a0064bd16fffd080bfa6b1` passed proof derivation with the
adapter's exact vocabulary in a read-only evaluator check. Filtering
unrelated Graph claims at publication reduced the worst 48-source wave
from 19,519 members to 1,744. The worst 128-subject wave counts 575
members. The derived proof was 4,439,047 bytes and took about 845 ms in
process. Its SHA-256 was
`ffce154e00de798c7632600b7feff708009a28a709b2ac3da58c0aa619103d49`.
This digest is an in-memory derivation witness. An activation receipt,
retained runtime reads, and serving/rollback verification remain pending.

## Optional source priority

Pass `EventPassageRequest.source_priority` as exact source pins, highest
priority first. Each listed artifact, source revision, and content digest
must match a member of `sources`. Duplicate priority pins are invalid.
Omitted pins share the lowest rank. The best rank among an Event's admitted
placement postings determines its subject rank. Equal-ranked subjects
sort by Event ID. The reader uses this order before the 128-subject cap.
It then selects verified passages by source rank before the record and
byte caps, breaking passage ties by the existing identity order. The
selected rows are returned in that same canonical identity order used
by the original reader. An omitted or empty priority preserves the
original ordering, selection, and disposition.

Priority changes only selection within the already admitted and bounded
posting set. It does not change source page scheduling, proof publication
or validation, source authority, or work and result ceilings. Existing
v1 and v2 proof readers and activations retain their previous compatibility.

## Reopen one exact published span

`dungeonmind.application.vnext.open_admitted_native_span(context, pin)`
accepts `NativeTextSpanPin` from `dungeonmind.contracts.vnext.native_source`.
Use the Event result's exact artifact ID, revision ID, body SHA-256, span ID,
evidence ID, half-open UTF-8 byte range and slice SHA-256. Refresh source
authority before a new ordinary acquisition. Use the same audience and Graph
revision used to nominate the passage.

This PostgreSQL reader returns a single `NativeTextPassage` with the exact pin,
selected text and source authority epoch. The pin admits 1–32,768 bytes.
A span equal to the entire body, a mismatched pin, missing membership, or a
hidden or withdrawn source yields no text. A storage integrity failure refuses
the read. The adapter verifies the admission and span receipts, body digest
and current source access in one read-only snapshot, then selects a SQL byte
substring. The application verifies the returned length, SHA-256 and UTF-8.
The complete body stays in PostgreSQL. Digest verification still hashes the
stored bytes and the existing proof lookup keeps its existing work bounds.

Use this callable for an already-published span. Bounded lexical nomination,
range batching and Buddy's normal offer and writer path have their own
acceptance. The existing Event discovery limits and truncated-result meaning
apply independently of this single-span read.

The disposable PostgreSQL check returned the same 35 UTF-8 bytes from
187-byte and 262,203-byte source bodies. Each read issued four SQL statements,
including transaction setup. The first measured and repeat reads were
4.57/4.12 ms and 5.32/4.85 ms respectively, after fixture preparation and
other access checks had warmed storage. These are single-range component
measurements. The synthetic Q04 and Q09 Event witnesses and governed
publication spans reopened exactly. The same checks cover metadata-only
refusal before selecting text, withdrawal on a refreshed source view, and
corruption of an unselected byte.

## Nominate published passages by literal terms

`dungeonmind.application.vnext.search_admitted_native_spans(context, evidence_ref_ids, terms)`
searches already-published native evidence in the pinned Graph revision and
source authority epoch. Pass evidence IDs in the order Buddy wants searched
and one to sixteen word tokens, each up to 64 characters. Core case-folds
Unicode words and ranks hits by the number of distinct requested terms found.
The caller's evidence order breaks ties. Each hit contains matched terms and
an exact pin for `open_admitted_native_span`.

For a query spanning several batches, retain all eligible matches from the
same authorized snapshot and restore candidate order before calling
`dungeonmind.application.vnext.rank_native_span_matches(matches)`. This
optional refinement keeps distinct term count first. It breaks ties by
summing the reciprocal number of matching source revisions for each term,
then preserves input order. Multiple spans in one revision count once per
term. The result reflects only the supplied hits. It grants no access,
cannot recover omitted matches and does not change the default search order.

The default read considers at most 128 evidence IDs with a combined logical
passage width up to 256 KiB and returns up to 32 pins. Choose
`transfer_waves` from one to four to qualify a wider candidate set under
the same limits per wave. Choose `max_matches` from one through the
candidate limit to keep more matches for caller-side nomination. Each span
is at most 32 KiB. A complete body is ineligible. The summed selected
widths across waves for one revision must stay below its body size.

PostgreSQL resolves current proofs and scope in one read-only snapshot and
matches published literal terms for the qualified ranges. Admission,
extension and new-interval publication prepare those terms from exact
source bytes in the same transaction as the span proof. The derived
record binds the original artifact, revision, body digest, proof, and body
length. The term policy includes the Unicode version. Nomination reads
source bounds and proof metadata with no source slice extraction,
decoding, or hashing. The result reports the logical span widths of the
available term records as `scanned_bytes`. Exact reopening independently
checks the body digest and slice bytes. A corrupted source can still be
nominated through valid published terms. Buddy can use a passage only
after the selected exact read verifies it.

`complete` describes this requested evidence set. A work or result cap,
missing proof or term record, or an ineligible range leaves it incomplete.
An empty complete result means the qualified published ranges contain no
literal match. Integrity failures in proof or term metadata refuse the
search. Omitted evidence stays unexplored.

One fixed disposable PostgreSQL comparison held the candidate scope,
limits and literal terms constant. It returned the same 432 ordered
matches across 48 synthetic sources. The preceding slice-read mechanism
examined 422,796 passage bytes. Prepared terms extracted zero passage
bytes during nomination. First call time was **27.653 → 22.836 ms** and
the median of three repeats was **29.612 → 22.370 ms**. Both mechanisms
ran in the same process with the shared qualification path. These are
Core component timings. Publication overhead, ordinary writer-ready
latency and production behavior were outside the comparison.

### Prepare retained passages before consumer cutover

Apply Core migration `0025_native_span_terms` to the target authority.
Existing authoritative rows and their citation readers retain their
identities. Use `PostgresNativeSourceEvidenceRepository.prepare_native_span_terms`
off the request path to prepare retained passage pins. Each call takes
one space and up to 128 unique exact pins for one active artifact, source
revision and body digest. The operation verifies the source and each
proper slice, then writes or refreshes only the derived terms. Repeating
the same request preserves the existing rows. The operation leaves the
Graph head, authority epoch and publication receipts untouched. A
source withdrawal or change requires refreshed authority and exact pins.

Buddy owns candidate ordering, per-turn admission, the Core dependency
rollout and ordinary Build, Plan and Play proof. Before switching the
serving reader, prepare the eligible retained pins under the serving
term policy and verify Q04 and Q09 from actual ordinary offered ranges
through exact reopen. Compare the same candidate IDs and sizing limits,
then check anchored skips, useful second hop, and the union of acquired
recap bytes across all source and Graph reads. Keep full-cohort release
acceptance with Buddy.

## Read selected Graph support as an ordered passage batch

`dungeonmind.application.vnext.open_admitted_native_evidence_spans(context, evidence_ref_ids)`
accepts up to 128 unique evidence IDs in the order of an already granted
read. It returns one position per ID, each with an exact pin and selected
text or `None`. Offer construction and durable authorization remain with the
consumer. Missing eligible proof data, limits, or a whole-body extent can
make the batch incomplete. A hidden or withdrawn source yields no text.
Storage integrity errors refuse the call.

The PostgreSQL adapter first checks membership, visibility, original
publication proof and withdrawal in a single read-only snapshot. It selects
proper spans of at most 32 KiB and returns at most 256 KiB, with each source's
summed selected widths strictly below its body size. The range statement
hashes each selected source revision once and returns only the selected byte
substrings and digests. The application verifies length, UTF-8 and each
committed slice digest. A changed byte outside a selected span fails exact
acquisition. The lexical nominator reads publication-derived terms and
shares metadata admission. These are batch transfer bounds. PostgreSQL
still processes the selected sources' stored bytes to check their digests.

An already-granted selection can opt in to up to four `transfer_waves`.
Each wave reads up to 128 spans and 256 KiB. The request admits up to 128
unique IDs per requested wave and checks their published proofs in one
snapshot. It fills waves from those checked widths in caller order. The
per-source total is shared across waves and stays strictly below the body
size. The aggregate caps are 512 input IDs and 1 MiB of returned spans.
Anything omitted when a cap is reached is unexplored. Keep the verified
positions in their original order. The lexical reader uses one wave.

Each opened passage also carries `source_body_size`, the byte length from
the same verified source view. A consumer can bind a published partial
passage and enforce a source-wide byte limit without reopening the body.
Exact single reopens and the ordered batch report the same length.

### Reserve bytes across ordinary read batches

The optional `reserve_transfer` keyword receives the admitted artifact,
revision, exact span proof and verified full body size. PostgreSQL calls
it in caller order after authority and wave admission, and before the
selected byte query. Returning false leaves that position empty and makes
the batch incomplete. Remaining allowed positions keep their order. A
reservation stands if reading the selected bytes later fails, so retries
cannot regain capacity for a possibly attempted read. The callback is
host-owned and runs inside the read transaction. Keep it in memory and
avoid I/O.

Buddy owns the lifetime and policy of the shared attempt counter across
Graph and corpus reads. Core enforces that decision before transfer in
the same snapshot, with no extra metadata fetch. Term-only nominations
and historical citation reopening retain their existing paths. The
boundary adds no schema or rollout dependency beyond the consumer pin.


The owned PostgreSQL fixture returned the same three ordered spans from two
source revisions, with 61 passage bytes transferred versus 524,369 body
bytes in the existing batch reader. It took four SQL statements including
transaction setup, versus two for the body reader. First measured samples
were 4.93 and 5.88 ms respectively. The tests cover exact reopening,
duplicate input, refusal of a complete body, absent and hidden entries,
withdrawal, the aggregate byte cap, and corruption outside a selected span.

On Buddy's retained Q04/Q09 assertion citations at Graph
`rev:5293c1b237a0064bd16fffd080bfa6b1` and epoch 194, fixed ordered groups
matched both the retained citation identities and the prior batch reader's
bytes. Deduplication and partitioning into groups of up to 128 were applied
to both readers. These are component observations on the read-only evaluator.

| Case | Exact spans | Groups | Prior / bounded bytes transferred | Prior / bounded component ms |
| --- | ---: | ---: | ---: | ---: |
| Q04 | 255 | 2 | 551,845 / 184,988 | 51.52 / 52.98 |
| Q09 | 52 | 1 | 169,106 / 45,316 | 15.78 / 16.66 |

The observations establish less text transfer and exact support parity for
these retained selections. A lower ordinary dispatch-to-ready latency
remains unproven. Buddy owns the next serial slice at its shared assertion
reader. Compare the actual ordinary grant groups, exact writer evidence and
saved citation reopening before activating it. Apply per-turn cumulative
recap byte limits at the Buddy owner.
