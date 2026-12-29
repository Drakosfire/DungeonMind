# Record source admission in PostgreSQL

The internal adapter handles one UTF-8 source and its requested evidence
spans. Use the existing v1 request, a pinned domain and profile, and a
mandatory authorization check bound to the caller and scope. The check runs
inside each transaction before resolving a parent or looking up a publication
receipt. It must grant access explicitly. Its connection belongs to Core.

When the host serves both formats, call `read_record_head_if_active` with
the same authorization and pin. It checks the current retained revision in
a read-only transaction. A v1 revision with a stored payload returns `None`
for the snapshot reader. A converted v1 revision without that payload must
pass the same checks as a record head. Missing, stale, denied or inconsistent
reads fail without selecting another path. A concurrent conversion can keep
the revision ID unchanged. Never cache this result across transactions or
use it to bypass the writer's own checks. Offline transition reconciliation
continues to use the locking `history_storage` operation.

Before reserving a new source operation, a host can call `read_record_head`
with the expected revision or an explicit `None` for the latest head. A
trusted check must authorize the space and requested pin before lookup in
the same read-only repeatable-read transaction. Only a registered record
World with a current publication event is eligible. The first read after
conversion can still have a v1 revision identity. Later edits use the record
proof. Both yield the World ID, revision ID, graph schema, descriptor
references and source epoch without loading graph rows. These fields
neither admit endpoints nor authorize a write.

1. Prepare against the exact parent header and keep the resulting scalar
   intent with the original request. Preparation performs no publication.
2. Dispatch under the native epoch lock and the World lock. Recheck access
   before replay, and plan fresh writes again. The companion insert advances
   the source epoch and stores the source, bindings, indexed proofs and search
   terms in the same transaction as the record publication. Dispatch returns
   no usable proof.
3. Reconcile with the same request and intent on a separate consistent read.
   Verify the exact record transition, raw source fingerprint, typed source
   fields, origin, ordered bindings, byte proofs, mirrored span rows and
   authority epoch. A withdrawn revision provides no usable receipt. A
   missing operation also provides no receipt. Neither permits use of its
   evidence. Denial, inconsistent data and a reused operation with a
   different command fail separately.

An interrupted caller can repeat reconciliation after another edit. Reuse
the original parent, operation identity and reservation time. Substituting
the latest head or a fresh clock reading changes the command. A stale head
blocks a new operation but does not invalidate an exact receipt read. A
dependent edit must repeat the access and withdrawal checks under its own
publication locks. Search terms are derived data and cannot establish proof.

The snapshot writer retains its existing transaction and v1 proof. Both
writers use the same span insertion and term generation. The new adapter
requires the 0033 admission index for bounded lookup at scale. No host
routes to this code. Keep the 0032 activation check pending conversion,
retirement and deletion support.

## Reading text sources across conversion

A source view at a pinned epoch can resolve metadata, origin and spans
from both snapshot and record admissions. For record admissions it checks
the ordered bindings against the mirrored spans and matches the complete
nested publication receipt to the stored publication. A mixed batch adds
one query for all selected record publications. Snapshot-only callers
keep their original query count and receipt API.

Metadata discovery uses the declared content digest and admission
fingerprint. It does not fetch the source body or replay the original
command. Exact text reads check the bytes. Projection and withdrawal
still determine the returned artifact status. A view cannot prove that
an operation committed or authorize another edit. Use exact reconciliation
for that purpose. Snapshot extensions cannot add spans to a record receipt.

### Reading a retained source catalog

Use the internal `open_record_source_catalog_if_active` only with independent
authority over the source catalog. It selects the evidence intervals at the
requested publication event, including evidence unreferenced by assertions.
The read relies on the registered record store and its version constraints.
Full lineage verification remains part of conversion and canonical export.
A retained snapshot delegates. Missing or retired revisions fail closed.

Use the existing source readers for current projection, withdrawal, origin,
and byte verification. Refresh source access before later selections with
the original repository. Both refresh paths recheck authorization, retained
event identity and epoch without reading the evidence rows again. The
catalog supplies no assertion visibility or permission to edit. A citation
grant alone must use its own scoped support reader.

## Reopening an admission for an authorized text read

After admitting text at a retained revision, a host can use
`read_record_admission_if_active` to verify the source of that evidence.
Supply the exact World, revision, source epoch, admission, seed evidence,
artifact, source revision and body digest from the authorized read. The
authorization callback must approve that selection inside Core's read-only
transaction before any lookup. The host must separately admit each sibling
span before using it.

Core verifies the source introduction against the original publication,
source bytes, withdrawal state, ordered bindings and mirrored spans. Every
binding must still belong to the selected revision. A later close does not
change an earlier revision's membership. A withdrawal prevents reuse even
at an earlier revision. A stale epoch requires fresh admission.

Only snapshot storage or an original v1 admission delegates to the v1
verifier. An invalid or withdrawn record admission cannot fall back. The
returned companion establishes correspondence for a read. It grants no
publication or retry authority. Keep the original request and intent for
reconciliation of an interrupted write.

## Using one previously admitted passage in a dependent edit

For a v2 text admission, the coordinator can pass a `RecordAdmissionUse`
to `read_record_preparation` and `RecordAddCommand`. Supply a selection
at the edit's parent, the original source publication intent, and fresh
authorization for this passage. Keep the source header distinct from the
reviewed parent header. The latter is required even when the admission
itself is the parent. The host must authorize the exact operation, endpoints
and evidence separately. A successful proposal read grants no edit rights.

Core reopens the stored request internally, verifies publication and
membership at the parent and allows exactly the selected evidence ID.
This repeats under the source and World locks before publication.
The caller receives no source command, source text or permission to use
other passages. Ordinary authored Graph edits retain their original command.

After withdrawal, active use fails. Only `read_withdrawn_commit` accepts a
separate recovery callback and the exact journaled receipt with a selection
from before withdrawal. Recovery verifies a historical outcome without
returning the passage or authorizing dispatch. An absent result cannot
justify a retry against withdrawn evidence. This path cannot convert an
original v1 admission or supply a missing journal.

### Reviewing evidence before a dependent edit

Use `open_record_passage_if_active` only with independent permission to read
the selected source. A retained snapshot delegates after authorization.
A record selection opens one evidence ID at the requested event, even
before an assertion references it. The current source projection and
audience must still admit that witness. Use the native text readers inside
the scope to verify the actual bytes and check the admission separately.
The selection grants no authority to inspect sibling evidence, infer
assertion visibility or dispatch an edit. A missing or withdrawn witness
must never trigger a fallback to another revision.

### Original text admissions after conversion

After independent source admission, use `read_converted_passage` for a
v1 admission in record storage. The selected ID must still belong to its
original evidence interval. Core verifies the original publication event,
receipt, immutable source and exact span at the current authority epoch.
This check never writes a second source, changes an ID or returns text.

`ConvertedPassageIntent` pins the original receipt and selected evidence
separately from the reviewed parent. Its envelope digest covers the typed
parent metadata, including the schema. It can therefore bind a converted
v1 parent or a subsequent v2 parent without deriving a new address.
It cannot authorize an edit or establish that one was committed.
A new admission or an extension requires its own verifier.

For dependent publication pass that exact intent with a
`RecordAdmissionUse` for the selected passage. Leave the separate
`expected_parent_header_sha256` unset. Core rechecks the typed envelope
and source in preparation, locked publication and readback. The new
child has the ordinary record receipt. The existing source retains its
original v1 admission and its historical revision ID.

After withdrawal use only the separately authorized historical lookup
with the original v1 receipt and pre-withdrawal selection. A successful
lookup proves a past commit. It cannot make the passage visible or
authorize retrying the write. Treat a missing result as unresolved.

### Passages added before conversion

For a retained v1 extension, use `ConvertedExtensionSelection` with
`read_converted_passage`. Supply both the original admission ID and the
extension ID. The extension must belong to that source and have introduced
the selected evidence after the original admission and no later than the
selected parent. The evidence must still be visible at that parent.

The returned `ConvertedExtensionIntent` keeps the original publication
ID and receipt digest and adds the extension ID and receipt digest.
Keep all four through review and use the same selection for
`RecordAdmissionUse`. Core checks both publications and the exact UTF-8
span again before writing. Historical recovery uses the original admission
receipt with the reviewed extension intent and separate authorization.
This path does not create new extensions.

### Planning an evidence-only extension

`plan_record_extension` accepts a verified native parent, an authorized
original text receipt (v1 or v2), source bytes, descriptors and the
authority epoch. Supply the set of requested byte intervals already
registered on that source. Exact duplicates are invalid. Overlapping
intervals can describe different passages. A request carrying a governed
contribution also requires an authorized endpoint lookup.

The planner allocates evidence, byte proofs and bindings using the same
rules as snapshot publication. The command pins the request, descriptors,
original receipt and proofs. The child opens only the requested evidence.
It does not recreate the source. The plan is neither a receipt nor
authorization to write. The repository must verify source access,
lineage, current epoch, expected parent and conflicts again under lock
and publish the rows and their companion atomically. Reconcile an existing
operation by its exact historical inputs before considering a new write.

### Verifying an evidence-only extension

The internal `RecordExtensionProof` binds the exact source and extension
IDs, original receipt, intent, body digest, origin, ordered bindings,
spans and next authority epoch into the command. The resulting
`RecordExtensionReceipt` explicitly identifies v2 and adds the record
publication receipt. Keep the original receipt intact. An extension never
becomes an original admission.

For recovery or audit, first authenticate the event, parent, original
source and all changed records in the same read scope. Supply the observed
evidence rows and current withdrawal status to `verify_record_extension`.
It checks the publication, evidence set, span identities and exact bytes
before withholding a withdrawn result. A malformed proof fails even after
withdrawal. Verification alone cannot grant source access. No repository
writer or public response switches formats here.

### Resolving spans introduced by a record extension

Native source views can resolve a record extension on either a converted
text admission or a record admission. A snapshot extension still requires
a snapshot admission. The view checks the stored extension against the
root, byte digest, source epoch and a separately loaded publication.
Batched views group record publication checks by selected source. These
reads use the source tables and do not reconstruct the graph.

A view pinned before the extension cannot resolve its span. Current
withdrawal and projection rules apply to the source artifact. Opening a
span cannot establish a committed change for a caller. The original
snapshot receipt API still rejects record extensions.

### Protecting extension history during deletion planning

An evidence publication must match one original admission or one
extension. Verify both events and the exact stored spans before accepting
the protected revision inventory. An extension cannot replace its source
in that inventory or claim an edit that introduced no evidence. A missing
or damaged companion blocks planning. Withdrawal removes access and
leaves both historical introductions protected. The World removal audit
still requires a complete inventory. This check grants no deletion authority.

### Publishing additional evidence on record storage

Use the internal `RecordExtensionCommand` for a text extension.
Supply the reviewed evidence ID from the original admission, the current
principal's edit authorization, the exact parent projection and the host's
current source restrictions. Core opens that passage in the same transaction
and verifies the original receipt, immutable bytes and requested slices.
Both converted and record admissions are supported.

1. Prepare the intent without writing. Retain the exact request and intent
   for recovery. No binding is usable at this point.
2. Dispatch under the source and World locks. New operations require the
   current parent and epoch. Exact intervals already registered by an
   admission, extension or governed publication are unavailable. Overlap
   alone is allowed. Commit the evidence rows, search terms, authority
   advance, extension receipt, publication and head together.
3. On a fresh connection, read the same intent through the command. Only
   verified readback returns bindings. A lost response can be reconciled
   after a later publication. Recheck access even on a retry. A missing
   event returns no result. A missing companion for a committed event
   is an integrity failure. Withdrawal or lost visibility denies access.

Existing snapshot APIs and governed contributions retain their own contracts.
This internal command does not select the live writer or activate a World.

### Publishing a passage with a governed creation

Call `RecordExtensionCommand.preview` on the text request to check the
selected endpoints and proposed support in one read. The host authorizes
those IDs. Preview leaves the source epoch, graph and intervals unchanged.

For confirmation, pass the signed review’s complete governed extension
to `resolve_record_extension_if_active`. Authorize the contribution and
source together. Core accepts creations citing exactly the new support.
It resolves endpoint membership and checks proposed IDs at the parent,
then appends the evidence and created rows in one child. The internal
receipt binds the allocated IDs to the same command. Plain extension
receipts keep their original representation. Replaying an earlier snapshot
save checks the recorded allocations and rows without creating a child.

### Selecting an existing extension for a later statement

After independently admitting the selected evidence, call
`read_record_extension_passage` with its authorized source identity,
body digest, extension ID, retained revision and current authority epoch.
The reader follows that exact publication to the original admission. It
verifies both receipts and requires the evidence introduced by the extension
to remain present at the selected revision. Missing or damaged records fail
closed. After withdrawal, a historical pin cannot restore source access.

A converted extension retains its original snapshot proof. For an extension
published on record storage, the returned intent identifies the extension
and its receipt binds the original admission. This is a provenance read.
It does not replay the extension or authorize a dependent edit.

### Citing record extensions in dependent creations

For a record extension, pass `RecordExtensionUse` with the approved lookup
and the extension's own publication intent to preparation and the Add command.
Supply the reviewed parent header separately. The extension revision may be
older than the reviewed parent. Check the exact selected evidence and current
source authority again under the publication locks. The dependent edit cannot
create a new source, replace the extension or cite a sibling span.

After withdrawal, the existing read-only commit reconciliation requires
separate recovery authorization and the original admission journal. It
authenticates the extension and proves the selection was current after the
extension and before withdrawal. A verified prior edit can be reconciled.
Absence confers no retry authority. Ordinary publication and passage reads
remain closed.

### Routing an existing evidence-only request

A saved request may name the admission without a seed evidence ID. Use
`resolve_record_extension_if_active` after authorizing that request. It
locates the original seed and applies the current passage projection.
The lookup is read-only and has three possible results.

- Only a snapshot parent delegates to the snapshot service.
- An exact extension saved before conversion returns its original v1 receipt.
  It must agree with the request, published child, evidence rows and original
  admission. Never dispatch a new extension for this result.
- On record storage the returned command still requires preparation,
  dispatch and independent readback. Check client support for the record
  receipt before dispatch. Recovery uses the same unchanged request.

An exception never authorizes fallback. A lost reply, a denial and an
unverified result must not be reported as a new committed extension.

### Reopening an assertion grant

Use the internal `open_record_assertions_if_active` reader with the exact
ordered, distinct assertion IDs authorized by the host. The result preserves
a slot for every requested assertion. Missing or hidden assertions contribute
no support. The shared source view contains only admitted support from
complete results and expires when the transaction closes. Open unique spans
in one ordered batch so that all assertions share the same transfer limits.
Only a retained snapshot delegates to the snapshot reader.

## Recover a source by its original admission ID

For workspace and recap recovery, use the internal
[receipt reader](../../src/dungeonmind/infrastructure/postgres/record_source_receipts.py).
Authorize the exact World and admission ID before lookup. A missing
operation returns no receipt. A conflicting publication or damaged source
raises an error. The reader preserves the original receipt format and
checks a record introduction against the stored publication, source bytes,
evidence and ordered spans. The existing snapshot API remains unchanged.

Compare the result with the saved request and independently verify current
source access. A historical receipt can survive withdrawal. It cannot grant
access to the text or authorize another publication.

For document reconciliation, authorize the exact origin and page bounds.
Keep the upper source epoch fixed and advance the cursor to the last
returned epoch. This metadata read checks the indexed proofs and record
publication identities without loading document bodies. Recheck current
document policy before acting on a selection.

## Reusing passages from one saved document

Use `read_record_intervals_if_active` with the current head, source epoch,
original admission and seed evidence. Authorize the document and requested
byte pairs together. Core finds the original and added intervals for that
admission, checks their visibility and bytes, and returns only matching
ranges in request order with their role, digest and evidence ID. An empty
result means no exact matches. Only snapshot storage returns `None`.

Compare the role and slice digest before reuse. A context passage cannot
support a claim. Register missing ranges through the extension command
against the same parent and epoch, then resolve the complete set again.
A conflict requires a fresh selection. This lookup grants no write access.

## Editing with several support passages

A trusted host can use `RecordDocumentUse` for an exact set of support IDs
from a single admitted document. Authorize that set and the original admission
pin together. Save the `DocumentPassageIntent` from `prepare` with the prepared
change. Its parent envelope works for either a converted or a new revision.
The digest maps each selected evidence ID to its complete evidence digest.

Core verifies admission and extension proofs again during preparation,
dispatch and readback. The edit must cite the entire selected set, with no
extra IDs. A new save requires the reviewed source epoch. An existing
publication may be reconciled after an unrelated source change. After
withdrawal, only the separate recovery check with the original receipt can
verify the outcome. It cannot authorize dispatch or disclose source text.

## Public PDF regions

`register_record_pdf_region` checks the selected region against the retained
public upload. A new registration locks the source epoch and World, checks
write access again, and opens one evidence record. It asserts no fact.
Registration retains the existing locator and evidence ID format. Retry an
interrupted request with the original parent, region and creation time.
A fresh request at the current head can reuse identical evidence.

Withdrawal prevents reuse and readback. Internal deletion checks still
authenticate the original registration and protect retained PDF references.

## Edits supported by a PDF

Use `RecordPdfUse` for a reviewed set of public region locators and optional
text admissions, such as an authored draft and separately admitted extracted
text. The host checks the exact selection, including its intended provenance,
and passes the resulting `PdfPassageIntent` through preparation and commit.
Core verifies each upload, registration, text admission, selected passage
and their membership at the parent. The edit must cite exactly that set.

An epoch change prevents new writes. A saved operation can reconcile after
an unrelated epoch change while all sources remain available. Withdrawal
denies ordinary readback. A receipt for a single text source cannot authorize
recovery of a mixed selection.

## Opening a reserved World

Use `read_record_genesis` with the expected head and the reservation's
initialization operation. Check the caller's right to open this reservation
in the authorization callback. Core verifies the empty native revision,
its receipt and the retained parent chain. Before a reviewed save, only
source registrations may follow initialization. For recovery after a save,
supply the child revision from the independently verified operation receipt.
Core checks that it descends from this initialization. The host must still
match the domain and profile and enforce the binding's ownership.

## First publication on records

For a new World or a reservation with only initial source records, pass
the verified reservation and operation IDs to `InitialPublication` in
`postgres.record_first_publication`. The host must authenticate the reviewed
intent and retain its existing per-write authorization checks. Supply only
the admission ID when staging a source before review. A signed import can
also supply its extension, profile and final publication IDs.

`PostgresFirstPublicationRepository` preserves the v1 initialization, source,
profile and prospective receipt formats so that the original signed command
can be verified on retry. It stores headers and new intervals only. It reads
the source-only parent for initial compilation. A profile change adds no
graph records. Adding the first objects stores the binding proof with the
results. No step can replace or remove earlier evidence.

Once any semantic record or v2 edit exists, use the ordinary scoped record
writers. To recover a committed import use the original signed request and
receipt, verify the original stages and check retained ancestry to the head.
Do not rerun the stages as new operations.

## Retained Graph discovery

Authorize the ordered request against one space and revision before reading
each batch. Resolve incoming and subject claims together in the same snapshot.
Preserve missing keys, duplicates and order. Single-object display expansion
is separate from discovery. The number of transactions for a group must
remain independent of the number of IDs.

A parsed assertion can be reused only for an exact body and schema family
within the same revision and space. Recheck endpoint existence, evidence
membership, independent support roles, source authority and audience on
each read. Digest reuse requires the same immutable admitted record. No
cache may retain grants, source views, visibility results or misses.

Before storage cutover compare ordered claims, evidence pointers, gaps and
work counts on the same populated revision. Report model-free median and
p95 against the accepted reader on the same host. Preserve this check when
changing storage format, even when the public API is unchanged.
