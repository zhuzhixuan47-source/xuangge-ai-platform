# H2-C SQLite 3.54.1 → 3.55.0 Source Delta Audit r2 Addendum

Date: 2026-12-20
Authority: Corrections and additional independent-review findings for `H2C_SQLITE_3541_TO_3550_SOURCE_DELTA_AUDIT_R1.md`.
Status: 3.55.0 remains PROVISIONAL / NOT PINNED. This addendum does not claim a complete release diff.

## 1. Independent review result and evidence qualification

The r1 checkpoint was independently extracted and its platform Python suite passed 686/686. That confirms the packaged platform test snapshot, not SQLite's upstream C test suite, not a compiled SQLite 3.55.0 library, and not the custom Windows VFS.

The GitHub compare response is capped at 300 files despite reporting 974 commits ahead. The release-wide source inventory remains OPEN. The earlier claims that `src/os_win.c` and `tool/mksqlite3h.tcl` have identical blobs across the two tags are not independently closed by the r1 checkpoint: the checkpoint does not contain both tag-specific source blobs and the independent reviewer could not recompute the pair. Keep these as provisional observations only until both exact tag blobs are exported and their hashes are preserved in an evidence manifest.

## 2. Corrections to r1 wording

### CTE limit

`SQLITE_LIMIT_CTES` is the per-SQL-statement limit on the number of common table expressions (CTEs). It is not an approximate cursor-count limit. The rationale is to constrain resource growth caused by nested CTE joins that can require exponentially more cursors. The release's default maximum is 50,000; the application must set a substantially lower explicit limit for untrusted SQL. A zero limit disables the limit and must not be used as a hardening setting. Add boundary tests for zero, one, configured maximum, and one above maximum, and verify behavior against the exact pinned amalgamation.

### MMAP

`SQLITE_DEFAULT_MMAP_SIZE=0` means the default mapping size is zero; it does not by itself prove that mmap can never be enabled at runtime. The 3.55.0 64-bit `SQLITE_MAX_MMAP_SIZE` ceiling is 64 GiB. If Guardian requires mmap to be impossible, compile with `SQLITE_MAX_MMAP_SIZE=0`, keep `sqlite3_io_methods.iVersion=2` without `xFetch/xUnfetch`, verify runtime compile options and test that runtime configuration/PRAGMA cannot activate mapping. Do not equate default-off with capability-disabled.

### `SQLITE_DBCONFIG_FP_DIGITS`

3.55.0 makes this configuration option a no-op for normal application use. The project must not rely on it to change floating-point text conversion; include a compatibility test and ensure canonical database/index semantics do not depend on the removed behavior.

## 3. Additional release-note scope

The 3.55.0 release notes also describe security/behavior changes outside the Guardian WAL core:

- `sqlite3_rsync` strengthens command-line argument escaping. It is not currently identified as a platform dependency; if the project later uses it for remote database synchronization, add command injection and argument-boundary tests before enabling it.
- SQLite CLI safe-mode behavior, including `.safe` and `.recover` handling, changes. The platform currently does not rely on the CLI as a production recovery engine. If CLI recovery is introduced, it needs a separate threat model, restricted filesystem scope and malicious database/command tests; do not treat CLI safe mode as equivalent to Guardian authorization.
- Existing r1 coverage of FTS5 secure-delete, JSON large integer handling, ALTER TABLE RENAME with USING/NATURAL JOIN, defensive shadow-table behavior, DDL reentrancy, integrity_check/quick_check and serialize I/O error remains in scope for the general compatibility matrix.

## 4. WAL implementation proof matrix (not yet executed)

| Area | Required deterministic test | Required evidence / fail-closed result |
|---|---|---|
| `xWrite` short write | Inject short/failed writes before and after frame header | No false SQLITE_OK; transaction/recovery outcome matches pinned upstream VFS contract |
| WAL frame order | Trace page-data then frame-header writes | Exact byte ranges and call sequence recorded |
| sync boundary | Inject failure before boundary, during `xSync`, and after boundary | No reorder or durability claim beyond observed successful sync |
| process termination | Kill writer at each write/sync boundary | Reopen result matches SQLite recovery contract; no stale committed page |
| power-loss model | Simulate loss of unsynced writes separately from process exit | Checksum/recovery result distinguished from ordinary process-crash result |
| read-only bad header | Mutate header snapshot between initial read, shared WRITE lock and retry | Correct retry/READONLY_RECOVERY result; no write/recovery by read-only connection |
| no readmark slot | Change WAL-index header around `xShmBarrier` | Changed snapshot retries; stable snapshot returns exact read-only error |
| `xShmBarrier` | Two-process shared mapping visibility/order test on target Windows build | Real Windows memory barrier; no empty/compiler-only stub |
| lock slots | All 8 slots, conflict and release cases | Exact slot offsets 120..127 and LockFileEx conflict evidence |
| partial unlock | Release EXCLUSIVE subranges, race second process | If native semantics uncertain, retain conservative native lock and fail closed |
| sidecar identity | Replace/reparse race for DB/WAL/SHM/journal | All handles proven to refer to pinned intended objects; otherwise reject |
| mmap | Attempt runtime config and PRAGMA enablement | Build/runtime proves mmap unavailable when required |

No row in this matrix is marked implemented or passed by the Python 686-test suite. These are acceptance requirements for the future native/VFS implementation.

## 5. Packaging correction: never include runtime data in source audit checkpoints

Independent review found the r1 archive contained `data/memory.sqlite3` (16,384 bytes; an empty database with a `memories` table and zero rows). The previous archive's broad statement that runtime database files were excluded was therefore incorrect. This is a packaging defect, not evidence that user memory records were included; the reviewer found zero rows. Nevertheless, runtime databases are excluded from source/test checkpoints by policy.

For this and future source audit checkpoints:

- Include only explicitly selected `config/`, `docs/`, `src/`, and `tests/` content.
- Exclude the entire `data/` tree, not merely files matching a short extension list.
- Exclude all database and SQLite sidecar names/extensions: `.db`, `.sqlite`, `.sqlite3`, `.db3`, `-wal`, `-shm`, `-journal`, plus runtime state, caches, tokens, credentials and logs.
- Before packaging, enumerate every included path and fail if any path begins with `data/` or matches the runtime database/sidecar denylist.
- After packaging, inspect ZIP member names, test CRC, scan secrets and database signatures, and verify that no SQLite header (`SQLite format 3`) is present.
- Record the exact allowlisted top-level directories and denied patterns in the checkpoint manifest. Do not rely solely on extension matching.

## 6. Version status and next gates

3.55.0 remains the preferred provisional candidate due to its CTE/resource hardening, expression-depth accounting, integrity improvements and WAL write-order correction. It is not a final source pin. Required gates remain:

1. Obtain the official complete source tree/archive and close the release-wide file inventory.
2. Export exact `version-3.54.1` and `version-3.55.0` blobs for every changed core file; preserve both-side SHA evidence.
3. Verify official Fossil `manifest` and `manifest.uuid`; run `make verify-source` where supported.
4. Verify `sqlite3.c` SHA3-256, generated `sqlite3.h` SHA-256, `sqlite3_sourceid()`, compile options and exact MSVC/SDK identity.
5. Run relevant upstream SQLite tests and project-specific C/VFS/WAL tests on the fixed amalgamation and target Windows build.
6. Prove native path/sidecar identity, `xShmLock`, partial-range `UnlockFileEx`, `xShmBarrier`, crash recovery and mmap policy.

Until these gates close, the only passing result is the Python platform offline test suite. H2-C remains FAIL / OPEN and production disabled.
