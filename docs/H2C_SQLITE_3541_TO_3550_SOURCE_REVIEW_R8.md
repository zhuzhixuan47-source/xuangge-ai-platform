# H2-C SQLite 3.54.1 -> 3.55.0 Source Review R8

Date: 2026-12-20
Scope: preliminary semantic review of six changed SQLite source files, with targeted public-header and regression-test correlation.
Owner: main engineering line (chat 11)
Status: STATIC REVIEW PASS WITH OPEN RUNTIME EVIDENCE. SQLite 3.55.0 remains a candidate only.

## Source identity and method

Compared Git-mirror refs:
- 3.54.1: 57520227c95396ce39ba6ecaac8d475b78dd3964
- 3.55.0: 65ceee7c97b1ec3db2c2e76a78f3c254abc1d473

These Git mirror identifiers do not prove official SQLite Fossil identity. Official Fossil manifest/source identity, amalgamation/header hashes and final build options remain unpinned.

Files reviewed:
- src/wal.c
- src/pager.c
- src/btree.c
- src/pragma.c
- src/sqliteLimit.h
- src/malloc.c
- targeted API review: src/sqlite.h.in and src/main.c
- targeted test correlation: test/incrblob.test and test/with2.test

This is a focused semantic review, not completion of all 407 changed blobs.

## Findings

### 1. WAL frame write ordering and recovery

Observed 3.55.0 changes:
- When the WAL has no committed frames, recovery initializes the frame checksum chain from the WAL header checksum.
- Normal WAL frame writes now write page data before the frame header. The special padding frame crossing the sync point preserves the ordered write/sync sequence.
- A read-only wal-index header validation path now obtains a shared WRITE lock and retries header validation before deciding the header requires recovery.
- Read-only reader-mark selection has an explicit mxI==0 path. After a memory barrier it distinguishes an unchanged header (SQLITE_READONLY_CANTINIT) from a concurrently changed header (retry).

Assessment:
- The ordering is intended to reduce the chance that process exit leaves a valid-looking frame header pointing at stale or partially updated page content. Checksums remain relevant for power-loss/system-crash corruption.
- The special sync-point branch is durability-sensitive and must not be simplified into the ordinary data-before-header path.
- Inspected test/wal.test, wal2.test, wal3.test, walcrash.test and walro.test showed no line-level changes between these refs. No target-version runtime proof was obtained.

Required before close:
- Run WAL crash/fault-injection and recovery tests on both fixed source builds.
- Include partial frame writes, process termination between data/header writes, read-only WAL-index header races and Windows VFS locking.
- Keep OPEN until official SQLite WAL suites and platform-specific tests pass.

### 2. Pager journal compatibility and transaction cleanup

Observed:
- Super-journal checksum validation accepts either unsigned-byte or signed-byte checksum interpretation, preserving recovery compatibility across platforms where native char signedness differs.
- Pager commit/transaction cleanup conditions changed around journal presence, super-journal state and dirty-cache state. A guard prevents dirty pages left over from earlier TEMP-database transactions from being marked clean when commit phase one returns early.
- Journal synchronization occurs before the relevant database-page write path in the changed commit sequence.

Assessment:
- The signedness change is bounded to super-journal checksum validation and avoids platform-dependent false rejection.
- The TEMP database cleanup guard is state-machine sensitive and needs rollback/commit regression coverage.

Required before close:
- Exercise super-journal recovery across signed/unsigned-char builds or equivalent crafted journal fixtures.
- Exercise TEMP transactions with prior dirty cache pages, no-op commits, rollback and commit-phase-one early returns.
- Inject sync/write failures and verify pager state and recovery outcome.

### 3. B-tree incremental BLOB cursor restoration

Observed:
- sqlite3BtreePayloadChecked() now returns internal SQLITE_MOVED after successfully restoring a saved cursor instead of reading with potentially stale offset/length values.
- src/vdbeblob.c handles SQLITE_MOVED by refreshing row/blob metadata and retrying the read. The retry has a guard against unexpected loops and aborts safely if the row no longer exists.
- New test/incrblob.test cases cover rollback and rollback-to-savepoint after a read-only incremental BLOB handle was opened, rollback of a newly inserted row (must not read a neighboring row), changed preceding-column size, and cursor restoration after other rows are modified.

Assessment:
- The internal status prevents a successful cursor restore from being mistaken for permission to read using stale blob metadata.
- Static call-chain and test-intent review PASS. Actual target-version TCL execution remains OPEN.

Required before close:
- Run the added incrblob tests under official 3.54.1 and 3.55.0 testfixture builds.
- Include read/write handles, savepoint rollback, row deletion/replacement, rowid movement and injected cursor restore errors.
- Confirm no neighboring-row disclosure on all tested paths.

### 4. B-tree secure-delete and page-layout changes

Observed:
- Additional page mutation paths zero data when fast secure-delete is active, including page initialization and stale/free content handling.
- B-tree page-header reads use the non-zero 16-bit page-offset interpretation where stored zero represents 65536 for 64KiB pages.
- Overflow-page count arithmetic uses widened unsigned arithmetic before division.
- Integrity-check OOM handling is explicit and stops further traversal on allocation-related failures.

Assessment:
- These changes affect data-remanence guarantees and corruption-boundary arithmetic. Test them as separate concerns.
- No vulnerability is concluded from the diff alone.

Required before close:
- Exercise secure_delete OFF/FAST/ON with incremental vacuum, page reuse, freelist reuse, rollback and WAL modes; inspect freed page bytes in isolated disposable databases.
- Exercise 65536-byte pages, malformed offsets, overflow payload boundaries and corrupt fixtures under debug/ASAN builds where supported.
- Confirm integrity_check reports NOMEM/IOERR_NOMEM without continuing through invalid partial state.

### 5. PRAGMA integrity_check and partial indexes

Observed:
- integrityCheckResultRow() optionally reloads a cursor column after OP_ResultRow because result-row emission invalidates the cursor column cache.
- Full integrity_check adds row counts for partial indexes and compares qualifying table rows against actual index entry counts. quick_check deliberately omits the additional full checks.
- Additional checks include WITHOUT ROWID key ordering and generated-column handling.

Assessment:
- This strengthens consistency checking, but the result-row cursor cache fix is subtle VM-state behavior and should be tested with multiple diagnostic rows.
- Partial-index checks need predicates evaluating TRUE/FALSE/NULL, expression indexes, collations, generated columns and schema changes.

Required before close:
- Run relevant integrity-check, partial-index, WITHOUT ROWID, generated-column and corruption tests on both versions.
- Include multiple diagnostic rows and small PRAGMA integrity_check(N) limits to validate cursor cache refresh and output truncation.

### 6. CTE resource limit and public API

Observed:
- SQLITE_LIMIT_CTES is added as limit ID 15, with hard default SQLITE_MAX_CTES=50000.
- sqlite3_limit() clamps requests to the hard limit; runtime limit zero disables this restriction.
- New test/with2.test coverage verifies a configured limit of 100 returns "too many CTEs", while zero disables this guard and a separate join-table limit becomes the failure.
- The public header documents the limit as protection against exponential cursor growth from nested CTE joins.

Assessment:
- 50,000 is a hard ceiling, not a suitable security policy for hostile SQL by itself.
- Platform policy should set a substantially lower per-connection CTE limit according to workload. Do not set it to zero for untrusted SQL.
- Wrappers and bindings must not assume the previous maximum limit ID.

Required before close:
- Verify initialization/default runtime value and limit behavior in both official builds.
- Add boundary tests at 0, 1, configured value, hard maximum and hard maximum + 1.
- Platform integration must configure a conservative value before accepting untrusted SQL.

### 7. Public API/configuration and allocator contract

Observed:
- SQLITE_DBCONFIG_FP_DIGITS becomes a no-op in 3.55.0. The source documentation explains that changing this value could cause stale indexes; a test-control remains for internal testing.
- SQLITE_DBCONFIG_VDBE_TRACE is added for debug builds and the DBCONFIG maximum moves accordingly.
- Allocator API documentation clarifies xRoundup: returned sizes must be at least the request or zero; zero must be paired with allocator callbacks that fail safely and preserve prior realloc allocations.
- src/malloc.c adds assertions for invalid allocator roundup results and zero-size allocation behavior.

Assessment:
- Applications must not depend on runtime changes to FP_DIGITS after upgrade; remove configuration logic assuming it changes numeric formatting.
- Custom allocators need conformance tests for roundup=0, roundup smaller than request, xMalloc(0), and xRealloc(p,0) preserving the old allocation.
- Debug-only VDBE tracing must not be assumed present in release builds.

## Test correlation status

Static mapping found:
- Incremental BLOB cursor refresh: new test/incrblob.test coverage.
- CTE resource exhaustion: new test/with2.test coverage.
- WAL/pager changes: selected WAL regression files inspected were unchanged; broader upstream test-tree mapping remains required.
- Integrity-check and secure-delete changes: relevant coverage must be mapped across the full upstream test tree; no runtime claim is made.

No SQLite TCL/C testfixture was available or executed. The platform's own 686 offline tests are not SQLite upstream test results.

## R8 result and open gates

PASS:
- Static source review of the listed files and targeted API contracts.
- Identified the new BLOB cursor-move retry contract and corresponding regression cases.
- Identified the new CTE limit and its test behavior.
- Identified WAL ordering/recovery changes and preserved the special sync-point ordering requirement.
- Identified pager cross-platform checksum and TEMP transaction-state changes.

OPEN / P1:
1. Official Fossil source identity, manifest, amalgamation/header hashes and exact compile options remain unpinned.
2. SQLite 3.54.1 and 3.55.0 official builds and upstream TCL/C suites have not been run.
3. WAL crash/recovery and read-only shared-memory races lack target-platform runtime evidence.
4. BLOB cursor retry tests and pager/TEMP transaction regressions lack target-version runtime evidence.
5. Integrity-check/partial-index and secure-delete data-remanence regressions need complete test mapping and target execution.
6. Platform must define a conservative SQLITE_LIMIT_CTES runtime setting before any untrusted SQL is accepted.

OPEN / P2:
1. Full semantic review of the remaining changed source blobs is incomplete.
2. Broader upstream test mapping for WAL, pager, integrity_check and secure_delete remains incomplete.
3. Custom allocator conformance and debug-only VDBE tracing need build-matrix coverage.

Overall: R8 is a static-review increment only. No P0 is concluded from this limited review. H2-C remains FAIL/OPEN. SQLite 3.55.0 remains a candidate and must not be finally pinned or enabled in production.
