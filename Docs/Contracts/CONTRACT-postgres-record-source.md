# Record source admission in PostgreSQL

The internal adapter handles one UTF-8 source and its requested evidence
spans. Use the existing v1 request, a pinned domain and profile, and a
mandatory authorization check bound to the caller and scope. The check runs
inside each transaction before resolving a parent or looking up a publication
receipt. It must grant access explicitly. Its connection belongs to Core.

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

An interrupted caller can repeat reconciliation after another edit. A
dependent edit must repeat the access and withdrawal checks under its own
publication locks. Search terms are derived data and cannot establish proof.

The snapshot writer retains its existing transaction and v1 proof. Both
writers use the same span insertion and term generation. The new adapter
requires the 0033 admission index for bounded lookup at scale. No host
routes to this code. Keep the 0032 activation check pending conversion,
retirement and deletion support.
