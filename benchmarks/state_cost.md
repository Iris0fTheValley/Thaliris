# Selected task read and storage costs

From the Core checkout, run `python -I -B benchmarks/state_cost.py --samples 31`.
Use an index matching HEAD. The script imports the checkout's `src/thaliris/core.py`.
It unpacks a Git archive into a temporary directory and points Git at the existing
index with optional locks, fsmonitor and the untracked cache disabled. It creates
no repository or registered worktree. The worker exits on stdin EOF and its exit
code is checked. SQLite connections close before temporary files are removed.

## One Windows run

Python 3.13.18, Git 2.56.0.windows.3, SQLite 3.53.1. Archive HEAD
`966ed861675c128e03ce8552892087e4a42036d0`, working Core source SHA-256
`434314a580c487bab562a5f89f4da004f1ee4da316c1c8db50961158c3f45002`.
Each cell gives median / nearest-rank p95 wall milliseconds over 31 samples
after one warmup. The script rotates execution order. Ratios use unrounded medians.

| Added 32 KiB files | task_show(root)["state"] | task_state(root) | Ratio |
|---:|---:|---:|---:|
| 0 | 120.30 / 223.40 | 2.04 / 3.35 | 58.97× |
| 64 | 151.24 / 237.88 | 1.99 / 2.84 | 76.16× |
| 498 | 421.66 / 557.69 | 2.23 / 3.13 | 189.49× |

Git reported 13 archive entries at baseline, plus the new 2,683-byte ledger
and the added files. The last row reached the 512-entry limit. The script
checks the live delta before each series and compares the full returned states
on every pair. A separate untimed read forbids subprocess creation.
Both timed calls use the real Core functions. Only the first computes the live
surface. Use the second where the root is established and only state is needed.
Only the largest case crossed 100×. This run establishes neither 1,000× nor
an end-to-end speedup. System load, index stat data and filesystem caches matter.

## Isolated prototypes

A fresh Python process took **128.19 / 233.90** versus **2.24 / 2.98** for a
reused process (57.14×). Both read the selected ledger anew and return task ID
and revision over pipes. Fresh includes interpreter startup, import and exit.
Reuse excludes initial startup. The worker handles one root, task and caller.
It cannot safely serve multiple actors or survive changes in selection, fencing,
authorization or code without fresh binding and validation. A production design
would also need timeout, crash and stale-worker recovery. Keep this experiment
local until those costs and the full request path have been measured.

| Payload bytes | Atomic JSON | WAL, reopen each time | WAL, connection held |
|---:|---:|---:|---:|
| 2,683 | 6.37 / 7.93 | 7.09 / 8.29 | 1.12 / 1.40 |
| 266,768 | 18.42 / 22.25 | 8.20 / 11.37 | 2.24 / 3.07 |

One writer reads a whole JSON blob, increments revision, serializes and commits.
Core's atomic file path uses fsync and replace. SQLite uses BEGIN IMMEDIATE,
WAL and synchronous FULL. Final bytes are checked after reopening. Holding a
connection defers final close and any remaining checkpoint work. Reopening lost
on the small payload and gained 2.25× on the large one. Keep JSON for now.
This comparison omits Core locks, validation, archive handling, authority
publication, migration, concurrent access and crash testing. It cannot establish
equivalent durability or justify a storage change on its own.
