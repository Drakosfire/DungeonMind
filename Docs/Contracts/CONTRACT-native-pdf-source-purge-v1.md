# Contract — Native PDF source revision permanent purge v1

**Status:** IMPLEMENTED FOR REVIEW  
**Owner:** DungeonMind durable source authority  
**Target:** one exact retained public native PDF source revision

## Identity

The purge target is:

```text
space_id
source_revision_id
```

This matches Buddy discovery through
`list_public_native_pdf_revisions(bound_native_world_id, ...)`.

The retained row supplies exact:

```text
source_artifact_id
content_sha256
source bytes
source authority epoch
```

## Preview

`preview_native_pdf_source_purge` returns:

- exact source identity and digest;
- current native-source authority epoch;
- current World head revision;
- deterministic authority-version digest;
- source byte count;
- identical-byte sibling revision count/bytes;
- dependent graph evidence count;
- dependent citation count;
- dependent immutable revision count;
- dependent publication count.

A preview is blocked when any durable graph evidence, citation, dependent
revision, or publication exists for the exact PDF revision.

No cascade is performed in v1.

## Shared bytes

PDF bodies are retained per source-revision row. Purge deletes only the target
row. Rows with the same content digest are counted as shared/protected and are
never modified by the target purge.

The disposable PostgreSQL proof retains two distinct same-byte PDF revisions,
purges one, and reopens the sibling byte-for-byte.

## Exact-version commit

The authority version binds:

- exact source identity/digest;
- target source epoch;
- current global source epoch;
- current World head;
- source byte count;
- shared-byte counts;
- graph evidence/citation/revision/publication counts.

Commit acquires the native-source epoch lock and the knowledge-space write lock,
recomputes the preview, and fails closed on version or digest drift.

## Durable replay/recovery

A successful purge atomically:

1. increments native-source authority epoch;
2. deletes exactly the target PDF source row;
3. stores one immutable purge receipt.

The durable receipt is keyed by `purge_id`, is unique per source revision, and
stores the canonical command digest. Same-command replay returns the receipt.
Reuse of the purge ID/source revision for different meaning conflicts.

Recovery reads the durable receipt without mutating state.

## Dependencies

PDF evidence registered by `register_native_pdf_evidence` is stored in immutable
knowledge revisions as `EvidenceRefV3(source_revision_id=...)`. Preview scans
all immutable revisions for that exact identity.

Citation count includes assertion and alias evidence references to those exact
PDF evidence IDs.

Publication count includes publication receipts whose published revisions carry
the target PDF evidence.

Any nonzero dependency blocks physical purge. Removing dependent immutable graph
history is intentionally a separate capability.

## Verification

Only disposable fixtures are authorized.

The integration suite creates temporary PostgreSQL knowledge spaces and PDF
rows. No user or live World data is read or deleted.
