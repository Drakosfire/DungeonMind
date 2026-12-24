# Native PostgreSQL small-write baseline

On Core `644dd57`, adding one evidence record, one entity and two title
assertions grew the canonical graph by **1,719 bytes** at every tested size.
The two published snapshots together went from 97,553 bytes to 9,614,153
bytes as the unrelated population grew from 100 to 10,000. Most elapsed time
was inside the two publication calls.

## Reproduction

Follow the [PostgreSQL integration instructions](../../README.md) on a fresh
disposable cluster. **The test fixture truncates tables.** Keep other workloads
off that cluster when measuring WAL.

```sh
DM_GRAPH_WRITE_SIZES=100,1000,10000 uv run pytest -q -s -m integration \
  tests/integration/test_postgres_small_graph_write.py
```

Each case starts with two publications and one assertion per remaining
entity. One arm permanently removes an extra entity in the second publication.
The control republishes the initial graph. The measured interval admits text,
loads the resulting parent, publishes a prospective contribution and reads
the child by ID. It excludes setup, comparison with prior data, and retries.
Tests check the receipt chain, unchanged prior records, both new facts and
same-request replay without new head events. CI runs both arms at ten entities
by default, without timing thresholds.

## Local observations

One sample per case on a dedicated PostgreSQL 16 container with memory-backed
storage. All times are milliseconds. CPU covers only the calling Python thread.
The total includes small amounts of work between the measured phases.

| Entities | Prior deletion | Source | Parent | Commit | Child read | Total | CPU |
| ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | No | 55 | 10 | 31 | 4 | 100 | 70 |
| 1,000 | No | 328 | 40 | 181 | 11 | 560 | 506 |
| 10,000 | No | 3,931 | 511 | 2,409 | 86 | 6,938 | 6,669 |
| 100 | Yes | 56 | 9 | 32 | 4 | 102 | 70 |
| 1,000 | Yes | 332 | 41 | 253 | 12 | 638 | 570 |
| 10,000 | Yes | 4,049 | 621 | 2,476 | 80 | 7,226 | 6,878 |

| Entities | Two canonical graphs (bytes) | Read artifacts (bytes) | Cluster WAL (bytes, control / prior deletion) |
| ---: | ---: | ---: | ---: |
| 100 | 97,553 | 21,874 | 27,792 / 27,664 |
| 1,000 | 956,153 | 200,683 | 118,456 / 118,392 |
| 10,000 | 9,614,153 | 2,132,692 | 1,012,816 / 1,012,808 |

Graph sizes use canonical UTF-8 and artifact sizes use the stored length
columns for the two revisions. Both matched across arms. WAL is the cluster
insert-position difference over the timed interval. These measures describe
different work and cannot be summed to estimate physical I/O. The read can
benefit from publication caches. This run cannot establish a deletion cost,
tail latency, cold-read behavior or end-to-end interaction time.
