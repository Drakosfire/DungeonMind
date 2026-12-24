# Rehearse native record history on an isolated PostgreSQL restore

Use an authorized disposable restore with the original owners, grants and
deletion guard. Keep exports, logs and errors private. Run with the Core
PostgreSQL dependencies installed and enough temporary space for the version
history. This is an offline comparison. It takes one repeatable-read transaction
and can hold a snapshot for the duration of a large import.

Set `DM_REHEARSAL_DSN` to the copy and `DM_REHEARSAL_SPACE` to the native
knowledge space. The role needs read access and temporary table privileges.

```sh
uv run --locked --extra postgres python - <<'PY'
import os
from dungeonmind.infrastructure.postgres.database import PostgresDatabase
from dungeonmind.infrastructure.postgres.relational_history import rehearse_history

db = PostgresDatabase(os.environ["DM_REHEARSAL_DSN"])
print(rehearse_history(db, space_id=os.environ["DM_REHEARSAL_SPACE"]))
PY
```

A successful return means the publication events form one complete parent chain
ending at the current head. Core verified the existing IDs, fingerprints and
references of retained native revisions, then compared every reconstructed
canonical graph byte for byte against the original after staging the full
history. A failure ends the transaction. Investigate the affected copy before
attempting migration. Do not discard unsupported revisions or guess a parent.

Each record is keyed by collection and ID within this single space. It is
present from its first publication position up to, but excluding, the position
that replaces or removes it. Opening a new interval only for differing records
avoids copying unchanged values. Historical out-of-order arrays get explicit
positions to preserve their canonical export. An insertion into a sorted array
does not renumber the rest. A retired revision is an unservable gap. Core
checks its ancestry header and residual digest, closes open intervals and
resumes with a fresh set at the next retained revision.

The counts compare all retained snapshot records with staged record versions.
They do not measure storage bytes or online write latency. The two temporary
tables disappear on commit or rollback. The rehearsal does not switch authority,
test live concurrency, migrate residuals or prove access-policy and receipt
parity for a future writer. No permanent schema or service configuration changes.
