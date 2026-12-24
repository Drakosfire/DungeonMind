# Verifying record-backed text admissions

This internal v2 companion binds an original UTF-8 admission to its record
publication receipt. The nested receipt carries the space, operation, exact
parent, child and digests once. The companion adds the source artifact and
revision, explicit origin (possibly null), positive authority epoch and
ordered client-to-span and evidence bindings. Snapshot admissions continue
to use their existing v1 contract and command identity.

For a write, derive the companion from the validated request and the new
authority epoch inside the transaction. Rebuild the deterministic bytes,
proofs and evidence IDs. Check the operation and both the command and change
digests against the new publication. Persist the returned parts with that
receipt. Constructing a companion cannot establish that a transaction committed.

For readback, keep the original publication intent and request independent
of storage. In one consistent read the repository must authenticate the
publication row, event and child, check the source row fingerprint and
indexed identities, match the complete mirrored span index and read the
current authority epoch and withdrawals. Pass the observed source fields
and the bounded endpoint reader to `verify_record_source`. Missing rows,
mixed formats or inconsistent proof material cannot establish success.

Verification checks the exact historical transition even if a descendant is
current. A withdrawal leaves that historical proof intact and returns no
reusable bindings. A successful result still requires current authorization,
scope and visibility checks before use, and rechecking withdrawal under the
source lock when committing a dependent edit.

This boundary does not enable record storage, route a live request or change
the public source access contracts.
