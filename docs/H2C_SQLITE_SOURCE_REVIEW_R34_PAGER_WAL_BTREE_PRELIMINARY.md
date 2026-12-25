# H2-C SQLite 3.54.1 → 3.55.0 R34 Pager / WAL / B-tree Review

Status: PRELIMINARY — static source/test review only; upstream SQLite tests have not run.

## Scope
- Core sources: `src/btree.c`, `src/pager.c`, `src/wal.c`, `src/malloc.c`, `src/vdbeblob.c`.
- Changed tests: `test/pagerfault.test`, `test/mallocM.test`, `test/malloc_common.tcl`, `test/e_walckpt.test`, `test/walcksum.test`, `test/waliter.test`, `test/walmode.test`, `test/waloverwrite.test`, `test/walro2.test`.
- Added in 3.55.0: `test/walroshm.test`.
- 30 version/path manifest records; 29 real snapshots and one explicit added-file marker; 14 same-path diffs.

## Static review findings

### B-tree / incremental blob
1. `btreeCellSizeCheck()` now clears `MemPage.isInit` before returning corruption when a cell pointer or cell size is invalid. This prevents a partially initialized page from being treated as safe.
2. `sqlite3BtreePayloadChecked()` now returns internal `SQLITE_MOVED` after restoring a cursor, rather than reading using a possibly stale offset. If the row disappeared it returns `SQLITE_ABORT`.
3. `vdbeblob.c` handles `SQLITE_MOVED` by seeking the row again, recomputing blob offset/length, and retrying once. A retry latch prevents loops; failed reseek finalizes the statement.
4. Blob writes are now rejected when the target column is referenced by a partial-index WHERE expression, because changing it could alter index membership.
5. Overflow payload arithmetic uses a 64-bit numerator; overwrite paths add page-count and first-overflow-pointer bounds checks. Cell-pointer memmoves avoid zero-length end-pointer operations.
6. With `BTS_FAST_SECURE`, newly allocated pages that may contain vacated content and unallocated cell-gap bytes are zeroed.

### Pager / rollback journal / mmap
1. Super-journal checksum reading accepts both signed-char and unsigned-char interpretations, allowing journals to move across platforms with different native `char` signedness.
2. `writeSuperJournal()` is a no-op for TEMP databases without a journal filename. TEMP databases are not synced on commit if the transaction did not modify the database.
3. If the super-journal is missing during playback, `journalOff` is set to the journal size so end-of-transaction cleanup truncates/zeros the stale journal.
4. Mmap getter switching is deferred while outstanding mmap references exist when the requested size is zero.
5. Batch-atomic-write mode explicitly syncs the newly created journal before database pages are written.

### WAL / shared-memory
1. WAL recovery initializes the frame checksum chain from the WAL header even when there are no committed frames, and zeroes the frame/index buffer before populating it to prevent uninitialized heap bytes reaching the wal-index.
2. A read-only connection rechecks a suspect wal-index header under the write lock; a header that became valid is accepted instead of incorrectly returning READONLY_RECOVERY.
3. Read-only wal-index initialization distinguishes a stable unusable read-mark set (READONLY_CANTINIT) from a concurrently changed header (WAL_RETRY).
4. Padding-frame write ordering changes to write page data before its frame header except when crossing the sync point, where ordered writes are preserved.
5. Snapshot comparison converts the stored salt from big-endian and compares using a signed difference to account for 32-bit wraparound.

### Allocator contract
- Debug assertions now catch custom `xRoundup()` implementations returning a nonzero size smaller than requested, and custom `xMalloc(0)` / `xRealloc(p,0)` implementations returning non-NULL. These are allocator-contract diagnostics, not a production allocator sandbox.

## P1 OPEN
- Incremental-blob retry needs target-version TCL/C test coverage for rollback changing a preceding column's size, row deletion during cursor restore, repeated restore/retry, and partial-index WHERE dependencies. No dedicated new `incrblob` regression test appears in this R34 changed-test set.
- WAL frame data-before-header ordering and the sync-point exception need targeted IO fault/power-loss ordering validation; the added WAL checksum test covers empty/uncommitted WAL recovery and zeroed wal-index memory, not all torn-write orderings.
- `BTS_FAST_SECURE` zeroing needs a direct secure-delete + incremental-vacuum + page-reuse data-remanence regression. The selected changed tests do not establish this property.
- Super-journal signedness compatibility needs cross-platform journal fixtures (signed-char and unsigned-char writers) and hot-journal playback tests.
- TEMP database commit-state, stale journal truncation, and mmap getter deferral with outstanding mappings need targeted fault-injection / reference-lifetime tests.
- All these behaviors remain unexecuted in the official SQLite TCL/C testfixture.

## P2 OPEN
- `sqlite3_snapshot_cmp()` wraparound ordering should be tested around salt values `0xfffffffe`, `0xffffffff`, `0`, and `1`, including endian and snapshot-generation boundaries.
- The allocator assertions are debug-build checks. Confirm the documented custom allocator contract and add negative debug tests for undersized/zero roundup and non-NULL zero-size allocation results.
- `walroshm.test` has two race phases: the LOCK_TIMEOUT injection phase is effective only in SETLK_TIMEOUT builds; the xShmBarrier phase is intended to be effective in all builds. Both configurations need actual testfixture execution.
- `waliter.test` now accepts SHM sizes greater than or equal to three pages to accommodate larger platform page sizes; confirm the test still catches undersized mappings.
- Cleanup-only changes in WAL test files should be checked for fixture state leakage under repeated and parallel test execution.

## Verification limits
- Snapshot and diff identity checks are to be completed by the R34 package builder; no final archive hash is claimed in this preliminary report.
- Windows host lacks Git, Tcl/testfixture, POSIX shell, Chromium, althttpd, Emscripten, and Binaryen tools on PATH.
- No SQLite C build, TCL/C testfixture, ASAN/UBSAN/Valgrind, WAL crash/fault harness, cross-architecture super-journal test, or browser test was run.
- No production code, runtime database, user database, system configuration, service, ACL, or PATH was modified. No server, deployment, or transaction was started.
- Platform compileall/unittest results validate only the 轩哥 platform and do not substitute for SQLite upstream tests.

## Conclusion
R34 remains PRELIMINARY / OPEN. No P0 confirmed in this limited static review. P1/P2 items remain open pending target-version build and official fault-injection/testfixture evidence. SQLite 3.55.0 remains a candidate only; H2-C overall remains FAIL / OPEN.


## Verification results (2026-12-20)
- Source manifest: 30 records; 29 real source snapshots passed canonical Git blob SHA-1 and byte-count checks; one added-in-3.55.0 marker correctly confirms the old version is absent and new version is present.
- Diff manifest: 14/14 SHA-256, byte-count, and line-count checks passed.
- Checkpoint archive: 49 entries; ZIP CRC and full member reads passed; duplicate/unsafe path and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 29/29 source blobs and 14/14 diffs revalidated from the extracted archive.
- Platform Python compileall with warnings treated as errors: PASS.
- Platform offline unittest: 686/686 PASS in 34.008 seconds. This is a platform regression result only, not a SQLite upstream test result.
