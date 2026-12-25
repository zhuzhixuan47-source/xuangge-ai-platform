# H2-C SQLite 3.54.1 → 3.55.0 R44 Test Harness / VFS / BUSY Regression Review

Status: PRELIMINARY — focused static source and upstream test review; no testfixture execution.

## Scope
- Source: `src/test_config.c`, `src/test_delete.c`, `src/test_vfs.c`.
- Tests: `test/avfs.test`, `test/busy.test`, `test/cksumvfs.test`.
- 12 source/test snapshots (both versions), 6 unified diffs.
- These are test harness and regression assets; they do not themselves establish a production runtime fix.

## Findings

### P1 — BUSY during attached-database OP_Transaction must not leak statement transaction state
- New `busy.test` constructs main and attached databases, an AFTER UPDATE trigger writing to the attached DB, and a second connection holding BEGIN IMMEDIATE on the attached DB.
- It prepares three UPDATE statements. A no-row UPDATE and two write statements all first return SQLITE_BUSY while attempting to start a statement transaction after main has begun.
- After the second connection commits, the prepared statements are stepped/finalized in a controlled order. One statement must return SQLITE_CONSTRAINT, but its statement savepoint must roll back only its own effects; earlier successful statement changes and trigger writes remain consistent.
- Final table and attached-table contents are checked, and the SQLite error log must not contain a spurious “statement aborts” message for SQLITE_BUSY.
- This is a high-value regression for the R11/R34 family of VDBE statement transaction and multi-database rollback changes.
- OPEN: run under rollback journal and WAL, with/without shared cache, trigger recursion, multiple attached DBs, BUSY_SNAPSHOT/LOCKED_SHAREDCACHE variants, and fault injection between main and attached transaction starts. Verify exact rollback scope and log callbacks.

### P1 — VFS wrappers must not advertise shared-memory support when underlying VFS has none
- `avfs.test` and `cksumvfs.test` add cases where the underlying test VFS has `-noshm 1`.
- Appendvfs and cksumvfs must not expose shared-memory methods if the underlying VFS lacks them. WAL mode should remain unavailable in normal locking mode but become available with EXCLUSIVE locking, matching the underlying VFS capability.
- Both tests reset VFS registration and close handles around the capability transition.
- OPEN: execute on Windows and POSIX, test default and custom VFS stacking order, WAL open/close/reopen, exclusive-lock release, failed xShmMap/xShmLock, and wrappers whose underlying VFS changes after registration. Confirm wrappers never claim a capability they cannot implement.

### P2 — VFS test harness recognizes lock-timeout and batch-atomic controls
- `test_vfs.c` adds the SQLITE_FCNTL_LOCK_TIMEOUT name and SQLITE_IOCAP_BATCH_ATOMIC capability flag to Tcl test-VFS inspection/control.
- `test_config.c` reports SQLITE_ENABLE_SANDBOX_FUNCTION and SQLITE_ENABLE_BATCH_ATOMIC_WRITE build options to Tcl tests.
- OPEN: verify both enabled and disabled build configurations, ensure reported option names match generated compile flags, and exercise LOCK_TIMEOUT forwarding and BATCH_ATOMIC capability propagation through wrapper VFS layers.

### P2 — test_delete cross-platform macro normalization
- `test_delete.c` now defines SQLITE_OS_WIN as 0 when it is not defined, and changes `#ifdef SQLITE_OS_WIN` to `#if SQLITE_OS_WIN`. This prevents a build that defines the macro to zero from accidentally selecting Windows-only VFS deletion code.
- OPEN: compile test_delete on Windows, POSIX, and cross-compile configurations with SQLITE_OS_WIN undefined, 0, and 1; confirm include selection and multiplex sidecar deletion behavior.

## Verification limits
- 12/12 source/test snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 6/6 unified diffs were generated; SHA-256, byte-count and line-count checks will be validated by the package builder.
- No SQLite TCL/C testfixture, C compilation, Windows VFS build, WAL/SHM integration, BUSY fault injection or platform matrix was run.
- No user database was opened or modified. No upstream SQLite source, platform production source, system configuration, PATH, ACL, service or deployment state was changed.

## Conclusion
R44 is PRELIMINARY / OPEN. The strongest regression is the BUSY/statement-savepoint case across main and attached databases; VFS wrappers must also preserve the underlying shared-memory capability contract. No P0 confirmed in this limited test-harness review. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 12/12 source/test snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 6/6 unified diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive: 24 entries; 59,457 bytes; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 12/12 source blobs and 6/6 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, C compilation, Windows VFS build, WAL/SHM integration, BUSY fault injection or platform matrix was run.
