# H2-C SQLite 3.54.1 → 3.55.0 R41 Allocator / Test-Control / TEMP OOM Review

Status: PRELIMINARY — focused static source and upstream test review; no SQLite build or testfixture execution.

## Scope
- Source: `src/malloc.c`, `src/global.c`, `src/main.c`.
- Tests/harness: `test/mallocM.test`, `test/malloc_common.tcl`.
- 10 source/test snapshots (both versions), 5 unified diffs.
- Snapshot identity checked against the two-tag complete Git tree inventory.

## Findings

### P1 — 64-bit optimizer test-control contract requires end-to-end varargs audit
- `SQLITE_TESTCTRL_OPTIMIZATIONS` now reads a `u64` from varargs instead of `u32`; `SQLITE_TESTCTRL_GETOPT` now writes through `u64*` instead of `int*`.
- This expands optimizer-disable masks beyond 32 bits and is needed for the new high optimizer flags reviewed in R37.
- Because this is a variadic API, every caller must pass the exact widened argument type and every GETOPT output buffer must be 64-bit aligned/sized. A stale caller passing an int or int* is an ABI-level varargs mismatch and may produce truncated/undefined results.
- OPEN: repository-wide call-site audit across test C files, TCL bindings, fuzzcheck/fuzzinvariants and CLI; add compile-time wrapper helpers and tests for bit 31/32/63, GETOPT round-trip and old-width misuse. R37's fuzzcheck byte-offset defect demonstrates that the expanded contract is not yet fully validated across all consumers.

### P1 — SQLITE_DBCONFIG_FP_DIGITS intentionally becomes a no-op
- The DBCONFIG case no longer consumes the old `nIn` and `pOut` varargs, no longer changes `db->nFpDigit`, and falls through with the default `SQLITE_ERROR` result.
- Rationale in source: changing float-to-text formatting can make indexes stale in schemas that misuse floating-point values.
- The replacement `SQLITE_TESTCTRL_FP_DIGITS` is explicitly test-only and changes per-connection precision when called with a non-null database and a value in 4..23.
- OPEN: verify generated public header/docs accurately describe the changed return/argument behavior; add compatibility tests for old DBCONFIG callers, unchanged output pointers, test-control boundaries, and schema/index stability. Do not treat the old DBCONFIG as a supported production tuning control after this change.

### P2 — custom allocator contract assertions
- `sqlite3Malloc()` now asserts that xRoundup(n) is at least n or zero, and that xMalloc(0) returns NULL.
- `sqlite3Realloc()` asserts the same xRoundup lower-bound/zero-failure contract and requires xRealloc(p,0) to return NULL.
- These assertions expose custom allocator contract violations in debug builds; they do not add release-build runtime enforcement.
- OPEN: custom allocator matrix for xRoundup returning 0, n, larger than n, smaller nonzero, integer boundaries, and xMalloc/xRealloc zero behavior; confirm release builds fail safely when a custom allocator violates the contract.

### P1 — TEMP-store OOM fault simulation regression
- `mallocM.test` adds a fault-injection case: build a database with a primary key and secondary index, reopen under OOM injection after `PRAGMA temp_store=memory`, then run `PRAGMA integrity_check`; expected result is `ok`.
- The removed expected error was “unable to open a temporary database file for storing temporary tables”, which should not be required when TEMP storage is configured as memory.
- OPEN: run all injected OOM positions on 3.55.0; include temp_store DEFAULT/FILE/MEMORY, TEMP database already opened vs unopened, integrity_check with indexes/partial indexes, and cleanup after failed allocations.

### P2 — fault-simulation benign allocation accounting
- `oom_injectstop` now asks `sqlite3_memdebug_fail` to return the benign allocation-failure count through `::oom_nbenign`.
- New `faultsim_test_result_int_strict` subtracts benign failures from the injected-failure count and requires the expected success result only when no non-benign failure occurred.
- `do_one_faultsim_test` resets the benign counter before each trial and exposes a strict result callback. This is intended to avoid false positives when SQLite deliberately treats some OOM failures as benign.
- OPEN: validate benign-count reset and accounting when injection is disabled, nested fault simulations run, callbacks throw, or test cleanup fails; compare strict and legacy result helpers across repeated deterministic seeds.

### P2 — additional main.c API and test infrastructure changes
- Adds `SQLITE_LIMIT_CTES` to the hard-limit array and asserts the new terminal limit index.
- Adds `SQLITE_TESTCTRL_EXPIRE_STMTS` to expire statements using one schema or all schemas; invalid schema IDs are documented as harmless no-ops.
- Adds debug-only VDBE trace db_config flag; FP_DIGITS test control replaces the removed DBCONFIG behavior.
- Adds a 35m47.484s maximum to `sqlite3_sleep()`, avoiding overflow in milliseconds-to-microseconds conversion.
- Adds optional disposal notifier callback before close processing.
- Adds process-global query planner tuning values for SQLITE_DEBUG or SQLITE_ENABLE_TUNING; comments explicitly state the interface is not thread-safe and must not be changed while connections run on other threads.
- OPEN: test CTE hard-limit indexing/default/override; expire statements for main/TEMP/attached schemas and active VDBEs; debug/non-debug DBCONFIG behavior; sqlite3_sleep negative/maximum/overflow; notifier reentrancy/lifetime; tuning id 0, ±N, invalid IDs and multi-thread exclusion.

## Verification limits
- 10/10 source/test snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 5/5 unified diffs were generated; SHA-256, byte-count and line-count checks will be validated by the package builder.
- No SQLite TCL/C testfixture, C compilation, sanitizer, custom allocator executable, OOM campaign, Windows VFS, or multithreaded tuning test was run.
- No user database was opened or modified. No upstream SQLite source, platform production source, system configuration, PATH, ACL, service or deployment state was changed.

## Conclusion
R41 is PRELIMINARY / OPEN. The highest priority is a repository-wide audit of the widened 64-bit variadic optimizer test-control contract, particularly because R37 already found a consumer-side byte-offset defect. TEMP OOM and allocator contracts also need target-version fault-injection execution. No P0 confirmed in this limited review. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 10/10 source/test snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 5/5 unified diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive: 21 entries; 146,787 bytes; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 10/10 source blobs and 5/5 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, C compilation, sanitizer, custom allocator executable, OOM campaign, Windows VFS, or multithreaded tuning test was run.
