# Accepted creations on a record parent

The internal PostgreSQL adapter accepts one governed creation batch, its
dispositions, exact publication identity, descriptor pins and authorization
callback. This first path supports facts grounded in a single record-backed
UTF-8 admission. The caller keeps its original source command and the
independently prepared source intent. Existing snapshot requests and other
evidence formats remain on their existing owners. No live routing changes.

Preparation, locked dispatch and readback each check access to the proposed
change and its source in their own transaction. Reopen the exact source
receipt and authenticate its body, origin, proof set and current withdrawal
state. The evidence records in the chosen parent must match the source
publication endpoints. A later withdrawal prevents further reuse.

The planner requests only referenced and allocated keys. A current parent
uses open versions. After a descendant, membership is evaluated at the
original publication position using the half-open interval index. The
authenticated parent header, admitted dependency keys and pinned vocabulary
supply the planner. A command for a different parent cannot rebase itself.

Dispatch inserts the new records and ordered result bindings in the same
transaction. Reconciliation recompiles the original plan and verifies the
stored child, changed rows and raw result fingerprint against those expected
bindings. Return the independently computed result only after that comparison.
A follow-up must use the verified durable ID and the exact published child.
Authorization must cover all submitted subjects, targets, dispositions and
visibility restrictions. The host's scope and policy wiring remains required.

## Recovering a save after source withdrawal

An authorized coordinator can call `RecordAddCommand.read_withdrawn_commit`
with the original reviewed command, its source pins and the independently
retained admission receipt. The coordinator supplies the same access
checks for the change and source as for ordinary recovery.

One read-only transaction verifies the exact withdrawn source, including
the journal receipt, original bytes, span index and withdrawal epoch.
It rebuilds the change at the reviewed parent and checks the stored child,
changed rows and ordered result bindings. The coordinator can use the
verified publication, result IDs and withdrawal epoch to repair its journal
after a lost reply. Keep these IDs internal. This proof grants no display
rights and returns no source bindings. Ordinary reads, preparation and
dispatch still require active evidence.

Only an absent change publication yields no result after source verification.
Keep the original operation ID. Never dispatch on the strength of a missing
result. A missing source, an active source, denied access or inconsistent
proofs fail verification.

## Integration coverage

The disposable fixture begins with a native snapshot and matching intervals.
It admits a text source, adds a person and two assertions, then creates a
relationship using the verified ID. It checks historical replay, rejection
of unrelated evidence, revoked authorization and withdrawal, stale parents,
loss of the result response, rollback and duplicate submissions. A test
swaps valid assertion bindings and refreshes the stored fingerprint to show
why agreement with the original plan is required.

## Scoped read after standalone creation

Use `read_admitted_record_object` only after the coordinator has verified
the publication and result bindings. Pass the exact operation, command
and header digests, the new entity ID, and all assertion IDs from that
result. These pins confer no access. The host must authorize the selection,
World binding and projection for the current actor, supply the pinned
domain policy and authorize the original text source for this read.

One read-only, repeatable-read transaction checks the publication and its
actual changed rows. The original entity, assertions and source evidence
must still be open at the current head. The reader authenticates source
content, origin, span proofs and withdrawal status. It applies normal Core
admission to the selected facts at the child and, if different, the
current revision. The projection schema must match the stored graph.
An explicit revision in the request pins the current head.

The returned assertions describe just the creation. Later facts about the
same object are outside the result. A host can use the admitted identity
for a dependent action after rechecking its binding, source epoch and head.
An absent publication or excluded fact yields no object. Denied access,
withdrawal, stale pins and corrupt proofs fail closed. None of these results
authorizes another write. Recovery must consult the original operation.
Relationship changes, historical browsing and complete object reads use
their own contracts. No live routing or storage setting changes here.

## Scoped read after linking two existing entities

For a separately committed relationship, call
`read_admitted_record_relationship` with its verified publication and
assertion ID, source entity, exact native predicate and target entity.
The relationship needs its own evidence and current read authorization.
The original person receipt cannot stand in for a later link.

Both endpoints must have existed before the relationship and their original
intervals must remain open. Check the edge at its child and the current head
under the same rules as the standalone read. The result carries only the
admitted assertion and its revision and epoch pins. It grants no visibility
into the endpoint names or other claims. Read those separately under their
own scope. Combined object and link batches need a different selection.

### Historical string candidates

Migration 0045 indexes string assertions by subject, World and opening
event. For labels at a committed child, resolve the verified revision to
its publication event in the same read transaction. Select the requested
subjects and exact predicate at that event, including intervals closed
since then. A replacement at the event supersedes the old value.

These candidates are private to the adapter. Check their dependencies at
that event and apply the caller's projection and current source authority
before returning any values. Downgrading removes only the index.

### Admitted endpoint strings on a saved link

For a receipt that needs endpoint names, call `read_admitted_link_strings`
with the verified directed relationship, its source proof and the exact
native predicate for names. Authorize the endpoints, child, predicate and
projection together. The host supplies its current source projection and
an assertion-local domain policy. Use one repeatable read to verify the
edge at the child and current head and to admit the historical strings
with their dependencies at the child.

An invisible edge yields no result. A visible edge can have zero, one or
several distinct admitted strings per endpoint. Only those strings and
the verified relationship are returned. The host owns fallback wording
for absent or ambiguous names. A current name cannot replace a name
recorded at commit. The existing edge-only reader still returns no names.

### Undo of an exclusive record relationship

Use the journal's exact verified single-link binding and dedicated source.
After active readback, pass the current admitted revision and source epoch
to `withdraw_record_link`. Authorize the inverse for the actor, binding,
edge and scope. Core acquires the same epoch and World locks as publication,
verifies the unchanged directed assertion at its child and the pinned head,
and checks the source admission directly precedes the edge. The source
must have a single span with exactly this edge as its only open user.
Another use, even a hidden one, prevents withdrawal.

Recheck authority before commit. Denial rolls back the epoch and withdrawal.
The original link remains in history. A lost reply or competing withdrawal
requires independent `read_withdrawn_commit` verification through the original
operation. Only an exact verified result and withdrawal epoch prove recovery.
A missing or inactive source on its own cannot establish success.

## Finding candidate assertions before a relationship edit

Migration 0042 indexes current assertion subjects and entity-reference
targets by World. An incoming reference can be the only admitted fact
that makes an endpoint visible. Probe both directions, return a self-link
once and preserve separately authored assertions with identical endpoints.
Closed intervals stay available to historical readers.

The internal query returns unverified candidates. Use it only inside a
current, authorized read. Before making any visibility or duplicate
decision, check dependencies, provenance and normal assertion admission.
The work can grow with the number of claims touching the chosen entities.
Removing these indexes changes access cost and leaves graph records intact.

### Current word candidates

For free-text references, match any shared word or punctuation token
after Unicode case folding. Include every matching current string for
the requested World and exact predicate. A match can nominate aliases
and namesakes. It cannot establish uniqueness, visibility or write intent.
A prepared statement uses scoped word keys to find possible matches.
Recheck the World, predicate and token overlap before passing candidates
to normal evidence and projection checks.

### Admitted matches and direct facts

Use `read_visible_record_matches` to resolve names at one current head.
Authorize the World, exact revision, projection, message and all three
predicates. Require an assertion-local domain policy and the caller's
current source projection. Core admits the matching name claims before
selecting any related terms or details.

The host selects subjects needing disambiguation from the admitted
name pairs. A subject outside that set is an error. Core reads terms
only for admitted matches and detail strings only for the selected
subset. Both reads use the original transaction and admission rules.
No raw witnesses or neighboring relationships are returned.

The result includes the revision and source epoch of that read snapshot.
Recheck the current head, source epoch and access before displaying a
result across an interruption or using it for a later command. An
unchanged graph revision alone does not guarantee unchanged visibility.

### Current endpoint selection

Call `read_visible_record_endpoints` with an exact current revision,
a nonempty set of selected entity IDs, and the same projection, pinned
descriptors and source policy used by the catalogue. The host must check
the actor and binding for this selection before lookup. Its source policy
must project each source independently. A policy depending on the entire
catalogue needs a full read. The bounded path accepts only the built-in
assertion-local domain policies.

One read-only transaction checks the registered head and reads current
claims that touch those IDs, the required entities, evidence and source
metadata. Apply the ordinary audience, scope, lifecycle or standing,
provenance and domain gates. Either side of an admitted relationship can
establish endpoint visibility. Return only the requested visible IDs and
the directed assertion IDs and native predicates between them. Exclude
other neighbors, labels and evidence. An unknown or inaccessible endpoint
is absent. An invalid selection, stale pin or missing dependency fails.

The result describes a pinned view. Compare directed links using the
host's predicate presentation rules. Repeat the binding and authority
checks before saving. This read does not prove a prior commit or authorize
a new one.

### Link admission during publication

For a reviewed link that requires two currently visible endpoints, pass
`RecordLinkAdmission` on the internal `RecordAddCommand`. Supply the exact
parent projection, domain and source policies, an actor and binding check
for that selection, and a rule for existing directed links. The host owns
predicate presentation and duplicate policy. Other creation commands
retain their existing authorization contract.

Core selects the endpoints from the single planned assertion under the
native epoch and World locks. It applies the same admission rules as the
current endpoint reader in the publication transaction. A hidden endpoint,
denied selection, mismatched projection or rejected link set prevents
insertion. Only an explicit positive decision permits the new link.
A missing visible endpoint or refused link set raises
`RecordLinkAdmissionDenied` without identifying which condition failed.
A failure of the actor or binding check remains an access error.

A verified prior publication can be reconciled without applying the
new-link check to its own edge. Change and source authorization still
apply. A historical proof alone gives no permission to display the edge
or to create another link.

### Creating one object with a directed link

For an atomic creation with one existing endpoint, pass
`RecordConnectedAdmission` as the command's `link_admission`. Supply
`ConnectedCreation` with the existing ID, the native predicate and the
new object's end (`source` or `target`). Bind the actor, World, role,
source policy and exact parent projection to this review. Continue to
authorize the complete contribution separately.

Core resolves the new ID from the plan under the publication locks.
The batch must create one entity, at least one direct fact on it and
exactly one matching directed link. An extra edge, a fact about another
entity or a changed direction rejects the entire batch. Core checks
visibility of just the existing endpoint at the reviewed parent. The
other endpoint is new and has no prior edge to deduplicate. A source
withdrawal that removes the existing endpoint from view prevents the
new publication. As with a standalone link, a retry reconciles a verified
prior publication without applying a new edit. Showing the saved facts
still requires separate admission.

### Requiring supported targets on a new object

Use `RecordTargetAdmission` when one object has direct facts and outbound
relationships to existing objects. Pin the set of (predicate, target ID)
pairs and the supporting predicate required on each target. Different
predicates may refer to the same target. A visible incoming link alone
does not establish a subject's own supporting assertion.

Call `check_selection` inside the authorized preparation lookup, then
pass the same policy as the command's `link_admission`. Bind the World,
parent projection, reviewed relationships, required predicate, actor and
source policy. Authorize the full contribution independently. Core checks
only the requested subjects and supporting predicate using the same
assertion-local admission rules in the read transaction and under the
publication locks. A reversed, extra, duplicate or missing relationship,
a different subject, or a target without admitted support stops the
entire creation. A verified prior commit can still be reconciled.
Current visibility must be checked separately before disclosure.

### Verifying a connected creation for display

Use `read_admitted_connected_creation` with a `RecordConnectedSelection`
derived from the verified publication and original directed intent.
Supply the created entity ID, the complete set of its direct assertion
IDs and the separate relationship assertion ID. The host must authorize
the selection and current projection, supply the original source command
and proof, and provide a current source projection and an assertion-local
domain policy.

In a single read snapshot Core checks the precise changed rows, verifies
that the inherited endpoint existed before the child and remains open,
and admits all direct facts and the directed edge at both the original
child and the current revision. The result pairs the admitted creation
with its relationship. It contains no labels or independent claims from
the inherited endpoint. Read those separately under their own authority.
A hidden claim suppresses the whole result. No result or a read error
is never a reason to repeat a write under a new operation ID.

### Current strings for a connected creation

When the host needs the same labels as a current canvas, use
`read_admitted_connected_strings`. Authorize the connected selection,
one string predicate and the projection together. The creation and
relationship pass the same checks as `read_admitted_connected_creation`.
In that same read-only snapshot, Core looks up the predicate for just
the created and existing IDs at the current revision. It admits these
claims against current source authority. The result groups strings by
created and existing ID regardless of edge direction. An empty group
grants no access to a name from the original request or an older receipt.

Standalone relationship receipts continue to use the original child's
labels through `read_admitted_link_strings`.

### Selecting endpoints for reviewed creations

Use `read_record_identities` at the current authorized revision with the
selected IDs, proposed labels and domain name predicate. PostgreSQL finds
possible owners through the literal and alias indexes. Core checks each
candidate's visible names and aliases under the requested projection.
A hidden match cannot nominate an entity for the caller. An explicit ID
still requires an admitted read. A stale parent requires fresh selection.

Migration 0050 adds a reversible index over current aliases and fallback display IDs. It uses the
same Unicode policy as current literal lookup. If the interpreter policy
changes, check the selected World's current aliases and IDs until the index and
function have been rebuilt together.
