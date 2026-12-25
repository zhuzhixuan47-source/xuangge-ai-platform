# H2-C SQLite 3.54.1 → 3.55.0 R36 Storage Regression Test Review

Status: PRELIMINARY — upstream test source review only; the SQLite TCL testfixture has not run.

## Scope
- `test/atomic3.test` (added in 3.55.0)
- `test/mmap1.test`
- `test/snapshot2.test`
- `test/securedel2.test`
- `test/tempdb.test`
- `test/tempdb2.test`
- `test/dbpagefault.test`
- 14 version/path manifest records; 13 real snapshots and one explicit added-file marker; 6 same-path unified diffs.

## Test intent and coverage

1. **Batch atomic write fallback — atomic3.test**
   - Test VFS claims batch-atomic-write support but returns SQLITE_IOERR for BEGIN_ATOMIC_WRITE.
   - Verifies rollback-journal xSync occurs before the first database xWrite after fallback.
   - Separate path verifies a successful batch-atomic commit writes database pages without journal writes/syncs, followed by integrity_check and reopen validation.
   - This covers journal durability ordering in the batch-atomic fallback path, not all WAL frame ordering or real power-loss behavior.

2. **Mmap lifetime — mmap1.test**
   - Keeps a mapped page/statement alive while setting mmap_size=0; expects the setting to remain unchanged while the mapping is referenced.
   - Finalizes the statement, then another connection deletes rows, changes page size, and VACUUMs.
   - Checks the file shrinks on non-Windows platforms and the database remains readable. Windows is explicitly exempted from the shrink assertion because a live mapping can prevent truncation.

3. **Snapshot ordering — snapshot2.test**
   - Repeats 300 WAL restart/checkpoint cycles and asserts each new snapshot compares newer than the previous snapshot.
   - Intended to exercise carry from the least-significant salt byte. It does not deterministically force the full 0xffffffff→0 wrap boundary.

4. **Secure-delete data remanence — securedel2.test**
   - Searches database bytes for deleted secret markers after b-tree rebalancing with secure_delete=ON.
   - Exercises incremental vacuum, page relocation, and re-extension of the database in the same transaction.
   - Includes secure_delete=OFF as a positive residual-content control and runs integrity_check after each case.

5. **TEMP database dirty-page lifecycle — tempdb.test**
   - Exercises rollback after a partially failed INSERT OR ABORT, followed by a no-op transaction commit.
   - Runs both temp_store=FILE and MEMORY variants and verifies TEMP integrity plus expected row contents.
   - Includes an empty BEGIN IMMEDIATE/COMMIT variant.

6. **Temporary VFS open flags — tempdb2.test**
   - Calls xOpen directly with a NULL filename and checks that xOpen still sets SQLITE_OPEN_READWRITE in pOutFlags.
   - Exercises the default VFS and Unix VFS variants where available.

7. **dbpage faultsim — dbpagefault.test**
   - Removes an obsolete expected TEMP-database-open OOM error from faultsim outcomes, retaining expected schema/SQL errors and success cases.

## P1 OPEN
- The TCL/C testfixture has not run. The atomic3 VFS callback and ordering assertions require execution with SQLITE_ENABLE_BATCH_ATOMIC_WRITE and an implementation that supports the testvfs batch-atomic device characteristics.
- Mmap lifetime test's file-shrink assertion is skipped on Windows; a Windows-specific test is still needed to verify that the mapping is released after the final cursor/statement unlock and that stale mapped pages cannot be read after another connection truncates/rebuilds the database.
- secure_delete byte-scan tests cover selected b-tree gap/page-reuse scenarios but do not prove all journal/WAL/temp-file or filesystem-level remanence paths.
- TEMP database tests cover FILE/MEMORY and rollback/no-op commit paths, but require OOM/IOERR fault injection around page spill, journal creation, and cache dirty-state transitions.
- snapshot2 covers low-byte carry across repeated restarts but not deterministic full salt wrap from 0xffffffff to 0, nor generation ambiguity at the signed-difference half-range.
- The dbpagefault expectation change should be run with the actual sqlite_dbpage extension and OOM faultsim to confirm the removed error is no longer reachable.

## P2 OPEN
- tempdb2 tests the default and Unix VFS variants; Windows and custom VFS xOpen(NULL) pOutFlags behavior remains untested in this file.
- atomic3's second test path uses SQLITE_OMIT from the test VFS callback as the success/control response; confirm its exact interpretation in the target testvfs harness and record the actual VFS file-control trace.
- secure_delete checks raw database file content, not storage-device remanence, snapshots, backups, or external filesystem journaling.
- Snapshot ordering should add deterministic salt injection or a test-only hook for the full wrap boundary.
- Add a direct incremental-blob rollback regression for the R34 SQLITE_MOVED retry behavior; these R36 tests do not cover it.

## Verification limits
- Snapshot and diff identity checks are to be completed by the R36 package builder.
- No SQLite TCL/C testfixture, ASAN/UBSAN/Valgrind, Windows native VFS harness, or crash/power-loss test was run.
- No user database was opened or modified. No SQLite build, service, external server, deployment, system configuration, ACL, PATH, or production source was changed.
- These files are upstream test source evidence only; platform 686/686 tests are not a substitute for SQLite tests.

## Conclusion
R36 remains PRELIMINARY / OPEN. The added test sources materially improve coverage for batch-atomic fallback ordering, mmap lifetime, snapshot salt ordering, secure-delete page remanence, TEMP database cache state, and temporary-file VFS flags. No P0 confirmed from this limited test-source review. P1/P2 remain open pending target testfixture execution and Windows-specific validation. H2-C overall remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.
