# Agent operating policy

DungeonMind is a personal project under active development. We have the freedom to replace foundational decisions when we discover better ones.

## Start here

Read [the library boundary and development guide](README.md), then identify the
active handoff and the contract that owns the change. Use the unit or integration
commands in the README according to the boundary affected.

This file is the durable repository operating law for agents working in DungeonMind. Slice-specific authority lives in a durable pinned handoff. Legacy `.cursor` rules and skills add no policy gates. Product UX and campaign-memory presentation belong in DungeonMindBuddy.

DungeonMind owns durable world knowledge, identity, provenance, revisions/publication, retrieval semantics, and knowledge persistence.

## Ecosystem execution core — overmind-agent-core-v1

These rules are intentionally shared across active DungeonMind ecosystem repositories. Repository-specific law may add constraints, but it must not weaken this core.

1. **Re-anchor before action.** Fetch the current remote default branch and inspect relevant open PRs/active work before editing, reviewing, or merging. Chat history, stale handoffs, and local `main` are not current authority.
2. **Respect ownership boundaries.** Cross-repository architecture and sequencing belong in DungeonOverMind; runtime/product implementation belongs in the repository that owns the capability. When a change crosses owners, name the contract.
3. **Handoffs are portable bounded contracts.** A handoff may live on `main`, a branch, a PR, or another durable pinned ref/location. Its location alone neither activates nor invalidates it. Execution authority comes from explicit authorization/status, a pinned authority/ref, and bounded scope/write ownership. Do not require a handoff to be merged to `main` unless the specific workstream explicitly makes that a gate.
4. **Finish authorized implementation work all the way to a PR.** Once implementation is authorized, ordinary completion includes: implement → test/verify → inspect the cumulative diff → commit intended changes → push the branch → open or update the assigned PR. If no PR exists, open it. Do not stop with intended work only local, uncommitted, or unpushed and wait for another prompt to commit/push/open the PR.
5. **Merge is separate authority.** Opening/updating a PR is part of implementation completion; merging it is not. Merge only when the user or the repository's explicit process authorizes merge.
6. **Use isolated Git lanes.** Do not develop on local `main`. Use a branch/worktree or equivalent isolated checkout, and treat file/runtime/state collisions as coordination problems rather than relying on Git conflicts.
7. **Keep slices bounded.** One implementation slice should deliver one independently useful capability. A second capability, new durable/public contract, or unplanned extra PR is a stop/split signal unless explicitly authorized.
8. **Verify at the owning boundary.** Review the exact cumulative base→head diff and prove behavior at the layer that owns the invariant. A green helper test is not evidence for a boundary it does not exercise.
9. **Settle after merge.** Re-anchor, synchronize mutable authority that now became stale, and prune superseded process/transition scaffolding. Git history is the default archive; preserve a separate archive copy only when it carries unique durable evidence.

## Handoff and lane authority

The designer or owner named in the bounded assignment authors or adopts its handoff before dispatch. Responsibilities derive from that assignment, not a standing Steward role. This wording grants no additional merge, runtime, provider, or model authority. An implementation worker consumes the pinned authority; it may redesign or activate it only when explicitly assigned that design work.

- `BLOCKED` records a concrete design with unresolved gates. It grants no write
  lease and does not allocate an implementation lane.
- `ACTIVE` means the slice is authorized to start, not ready to merge. Record
  explicit authorization, a durable pinned assignment, the bounded write set,
  and any actual start prerequisite. If there is no prerequisite, work may start;
  do not wait for evidence the work itself is meant to produce.
- Record how the slice will be verified at the owning boundary. Collect results
  during implementation and require the applicable evidence and approvals at
  review, merge, or delivery. Only a named prerequisite (such as an unmerged
  dependency or an unresolved write/runtime collision) can block start.
- Reuse an existing pinned handoff or assignment if it already records the
  scope and ownership. Routine, explicitly authorized, single-PR work may use
  a short pinned brief; no separate handoff PR or full template is required.
- The ACTIVE allowlist is an exclusive expected write lease. Other lanes may
  read those paths but must not edit them without an explicit transfer or split.
- For a product slice, name the ordinary user action and visible result. Connect
  the smallest safe path through the real app entry point early. Add supporting
  infrastructure when a concrete boundary or failure case requires it. If that
  prerequisite grows before the app path works, checkpoint the scope and
  deliver the smallest independently useful outcome the user authorized.
  Helper evidence does not complete a product slice.
- Before activation, critique the invariant and its failure cases. Re-anchor when
  gates change; record newly knowable facts without silently changing the mission.
- A lane names its branch/base, isolated checkout, handoff, write set and relevant
  ports, services, databases, output directories and external state.
- Inspect open PRs and active leases before dispatch. Shared routing, registries,
  lockfiles, root configuration, schemas and sequencing documents are collision
  hotspots. Split, serialize or explicitly transfer overlapping ownership.
- If required paths or contracts exceed the lease, return to the named owner before
  editing. Git conflicts are not an ownership protocol.

Use **serial** unless explicitly choosing another topology. Record the exact
parent/order for stacked work or the concurrent lanes checked for parallel work:

- **serial** (default): one open implementation PR in the workstream. A successor
  may be pinned as BLOCKED; it is not dispatched until its recorded gates resolve.
- **stacked**: name the exact unmerged parent/head and merge/rebase order.
- **parallel-independent**: no unmerged behavioral dependency and safe, explicit
  write/runtime ownership; name the concurrent lanes checked.

A newly discovered capability does not authorize another PR. Fix an in-scope defect in the current
PR; otherwise the named owner decides whether to amend the slice, split it or change
its topology. Preserve useful work and evidence when superseding a lane.

## Generalizable solutions

Write objectives so success means solving a class of problems across supported domains,
corpora, and Core callers. Use shared logic and derive corpus-specific
knowledge from source material. Never add hand-written rules, lookup lists,
overrides, or branches tailored to an individual corpus, question, workflow,
or benchmark miss to make a goal pass.

Use hand-authored gold evidence and fixtures for evaluation only. Verify
generalization on unseen cases and, where relevant to the claim, across
corpora and workflows. State the limits of the evidence.

## Review and verification

Review the cumulative base→head diff. For changes limited to documentation,
benchmark records, or agent policy, the author may self-review. Check consistency
and affected links. Executable changes, including scripts, schemas, migrations,
and runtime or workflow configuration, require independent review of the exact
head and verification at the boundary that owns the behavior. Preserve required
human acceptance and branch protections.

For benchmark comparisons, fix the baseline workflow, cases, scoring, and
resource limits. Vary the factor under test. Use the integrated workflow for
end-to-end claims and label isolated measurements as diagnostics.

When an authorized benchmark requires blind review, use a fresh reviewer with
only the frozen questions, permitted sources, and citation instructions. Record
their rulings and citations before revealing the answer key or scoring retrieval.
The assignment authorizes this step. Honor user holds and named reviewers.

One complete formal judgment against one distinct head SHA is one review cycle.
Fix commits, comments and CI reruns alone are not new cycles. Request another
review for a material code, evidence or authority change; avoid status-only
commits and repeated unchanged HOLD loops. Review count is learning telemetry,
not a target or a reason to stop before correctness.

Inspect Git and review helpers before use. Preserve the checkout, scope, and
merge authority when using direct Git/GitHub tools or repository helpers.
The pinned ACTIVE handoff and cumulative change are the review contract; the PR
body is its transport summary.

## Local verification

Use the smallest focused checks that establish the changed behavior and its
failure cases at the owning boundary. Follow [Core's test and development
guide](README.md), use the locked environment, and record the exact SHA,
commands, environment, coverage, failures, and limits. Use an isolated
disposable PostgreSQL database for integration checks that migrate or
truncate data. Reuse that fixture across serial cases and retries, and
close its connections and tear it down after acceptance or abandonment.
Never point destructive integration fixtures at serving or operator data.

When running isolated benchmarks, preserve the recorded workload, resource
limits, and baseline comparison protocol. Distinguish isolated timings from
end-to-end product results. Name owned scratch, services, and databases, and
record their cleanup or time-bounded retention. Hosted required checks and
branch protections still apply.

## State settlement and documentation

Name mutable authority documents that need to record the completed predecessor
in the consuming implementation handoff's write lease. Include that truthful,
backward-looking sync in the implementation PR when already knowable. Never
pre-mark the in-flight slice complete, invent its merge SHA/review count or claim
an unfinished successor is done.

Facts learned after merge normally travel with the next dependent implementation.
If no suitable successor exists or delay would leave authority materially
misleading, the owner named in the assignment performs a guarded state sync after re-anchoring. Keep the whole sync
coherent before dependent dispatch. Stable architecture/reference documents
change only when their claims change.

Routine status bookkeeping does not need a separate PR. Explicitly requested
policy changes and design/architecture artifacts explicitly requested in the assignment may have
focused review PRs. `DOCUMENTS` is retired as a generic standalone flow.
Handoffs use `HANDOFF-<FLOW>-<short-slug>.md`; PR titles use `<FLOW>: <capability>`.
FLOW names the owning workstream, not a fixed enum. PR numbers are transport
metadata, not naming authority. Git history is the default archive.

## Reporting

Use the fewest output tokens that convey the result accurately and completely.
Include evidence, caveats, and blockers that affect the user's decision. Answer
one-shot questions once. On continuation, resume from the latest verified state
and report material changes, required user action, or completion. Otherwise
continue the authorized work or poll the running task.

## Efficient investigation

Use focused symbol/route search and small context packs when available; otherwise
use `rg` and targeted reads. Keep Git, search, test, and log output focused.
Preserve failures, stack traces, compiler and migration errors, and
destructive-command risks.
Fetch and compare exact remote refs when state matters. Obtain explicit approval
for destructive actions unless already authorized by the user.

## Always release `main`

Git will not check out the same branch in two worktrees. **Never leave `main` checked out.**

- Do not work on `main`. Do not `git switch main` / `git checkout main` / `git pull` on `main` to clean up or start the next task.
- Start from the remote, without checking out local `main`:

      git fetch origin main
      git switch -c <branch> origin/main

- Add worktrees the same way. Never `git worktree add <path> main`. Never `git worktree add <path>` while this repo is on `main`.

      git fetch origin main
      git worktree add -b <branch> <new-path> origin/main

- If you are on `main`, release it immediately:

      git fetch origin main
      git switch --detach origin/main

- Before you finish a turn, `git branch --show-current` must not print `main`. If it does, detach as above.

## Worktree / Cursor workspace switch order

Never delete, move, or prune the checkout the **current Cursor window** is using until a replacement checkout is live in that window.

Required order:

1. `git fetch origin main`
2. Create the new worktree from `origin/main`. Never `git worktree add <path> main`. Never add a worktree while this repo has `main` checked out.

       git worktree add -b <branch> <new-path> origin/main

3. Switch the Cursor workspace / agent root onto `<new-path>`.
4. Confirm a **new terminal** launches: `pwd` is `<new-path>`, `git branch --show-current` is not `main`, and Git commands succeed.
5. Only then remove or move the previous worktree.

Do not invert this. Deleting the open worktree first leaves terminals spawning in a missing directory (`worktree doesn't exist`) and the window stays bound to a path that is gone.

`move_agent_to_root` fetches `origin/<branch>` at the destination. A local-only branch aborts that switch. Push the new branch, or open the new folder in Cursor, **before** removing the old checkout.
