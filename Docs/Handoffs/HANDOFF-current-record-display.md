# Current record display

This Core read returns the display facts for one authorized current record revision and source epoch. It uses the same record selection and admission machinery as the bounded entity, relationship and fact readers. All admitted assertions contribute object presence and coverage. Only the configured names, classifications, and directed relationships carry values into the display result.

The caller authorizes the exact scope before the record read. Core requires a repeatable read, verifies the registered current revision and source epoch, validates assertion dependencies, and uses the supplied current-source projection and supported assertion-local policy. The result includes the verified head and source epoch. The host must check the current owner, binding, support generation and head again at its response boundary when its workflow requires that freshness.

The display result has no canonical graph-payload digest. Consumers that require the archival digest or exact historical read use the existing export. Buddy adoption is a separate slice to keep display identity explicit and preserve consumers of the established export contract.

The focused PostgreSQL tests check exact parity with ordinary listing for the supported display fields, the three batched record reads, rejection of a stale head or denied scope, and current source/claim visibility and withdrawal. A read-only component comparison on a populated hosted fixture produced equal entity, admitted claim, name, classification and relationship sets. Its selected record read used 14 s of CPU versus 33 s through full reconstruction and listing. These observations measure the reader, with hosted interaction acceptance deferred to Buddy adoption.
