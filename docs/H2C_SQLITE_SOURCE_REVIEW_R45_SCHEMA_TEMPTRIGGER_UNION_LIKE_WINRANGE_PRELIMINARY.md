# H2-C SQLite 3.54.1 → 3.55.0 R45 Schema Reset / TEMP Trigger OOM / UNION ALL / LIKE-GLOB / Window RANGE Review

Status: PRELIMINARY — focused static review of five newly added upstream regression tests; no SQLite testfixture execution.

## Scope
- Newly added in 3.55.0: `test/schemareset.test`, `test/temptrigfault.test`, `test/unionall3.test`, `test/like4.test`, `test/winrange.test`.
- 3.54.1 inventory confirms all five paths absent; 3.55.0 Git blob snapshots downloaded and verified.
- 5 present snapshots, 5 explicit old-version absence records, 5 new-file unified diffs.
- No production source changes. The test corpus is evidence of intended regression coverage, not proof the test passes on our target build.

## Findings

### P1 — schema reset while an active statement/UDF is executing
- `schemareset.test` uses test-only `tryeval()` to execute DDL/PRAGMA/transaction operations from inside an application-defined SQL function called by an outer UPDATE. The outer statement may still hold schema/table/index objects when the callback drops an index, changes schema_version, ATTACHes a database, rolls back to a savepoint, resets writable_schema, or alters another table.
- Expected behavior is a controlled `database schema has changed` error where continuing would use invalidated schema state; the outer UPDATE must not partially apply rows. Subsequent SELECT verifies original table contents/schema.
- A second connection executes CREATE/DROP while the first connection holds an idle EXPLAIN statement. EXPLAIN does not run OP_Transaction and therefore cannot discover the stale schema cookie through the normal transaction path. Re-stepping it must not dereference freed Table objects; DELETE/CLEAR/INSERT opcode variants are covered.
- OPEN: run under SQLITE_DEBUG/ASAN/UBSAN and both rollback journal/WAL; add repeated schema resets, multiple prepared statements, active cursors, nested tryeval callbacks, failed ATTACH, savepoint rollback, writable_schema reset, and DDL on attached/TEMP schemas. Verify no UAF, partial write, stale schema reuse or leak.

### P1 — OOM during TEMP trigger creation/execution and multi-database atomic commit
- `temptrigfault.test` injects OOM while creating a TEMP trigger that writes to an attached database, while executing it on INSERT, and with reciprocal TEMP triggers spanning main and attached databases.
- It exercises commit paths where trigger side effects cross database files. A super-journal is expected for atomic multi-file commit except when journal_mode is MEMORY or OFF; the test explicitly avoids asserting cross-file atomic equality in those non-atomic modes.
- For atomic modes, main and aux rows must remain transactionally consistent despite OOM at different fault points. Additional OOM campaigns cover TEMP trigger creation during DELETE/UPDATE and cross-database trigger callbacks after save/restore/reopen.
- OPEN: execute every fault point on rollback journal DELETE/TRUNCATE/PERSIST, WAL, MEMORY and OFF; include synchronous FULL/NORMAL, attached DB count >2, nested/recursive TEMP triggers, busy/IOERR during super-journal creation/deletion, and restart/recovery after injected failures. Confirm no half-commit where atomicity is promised, and document the expected non-atomic behavior for MEMORY/OFF.

### P1 — LIKE/GLOB planner correctness across BLOBs, skip-scan, RIGHT JOIN and numeric text
- `like4.test` is gated by `like_match_blobs`. It verifies GLOB matches both TEXT and BLOB values with identical bytes, with and without indexes and after ANALYZE.
- Composite-index cases combine skip-scan over an unconstrained leading column, IN() on a later column and GLOB range constraints; mixed ASC/DESC index layouts are checked against exact result order and selected no-sort EQP plans.
- RIGHT JOIN cases ensure LIKE/GLOB constraints on the right-hand table do not incorrectly eliminate unmatched right-side rows. A LEFT JOIN NULL equality follow-up protects another outer-join planner edge.
- Numeric REAL cases cover text prefixes for incomplete exponents and infinities: `1.0e*`, `1.5e-*`, `Inf`, `-Inf`, plus case/plus-sign variants that must not match.
- OPEN: execute with/without SQLITE_LIKE_DOESNT_MATCH_BLOBS / capability variants, custom collations, ESCAPE, embedded NUL, malformed UTF-8, numeric storage classes, negative zero and NaN; compare indexed/unindexed, ANALYZE/no-ANALYZE, skip-scan on/off and RIGHT/FULL/LEFT JOIN results. EQP text assertions may vary by compile options/statistics and should be validated on the pinned build.

### P1 — Window RANGE boundary arithmetic, integer overflow and mixed numeric values
- `winrange.test` defines explicit ASC/DESC formulas for PRECEDING/FOLLOWING boundaries and tests floating-point rounding cases where algebraically equivalent additions differ at IEEE-754 precision.
- Coverage includes 2^53 boundaries, exact signed 64-bit integer extremes, integer overflow into REAL, ±Inf and NaN-as-NULL arithmetic behavior.
- Four deterministic datasets compare window results against a direct SQL oracle for integer-only, real-only, mixed values within exact range, and mixed values with real offsets beyond 2^53.
- A 200-iteration deterministic pseudo-random test generates mixed large integer/REAL datasets and checks every frame is a contiguous range with consistent row counts/min/max/sum. The header explicitly documents that exact membership may be implementation-dependent for mixed integer/REAL magnitudes above 2^53, but frame contiguity must hold.
- OPEN: run with floating-point compiler options/architectures, x86-64 and ARM64, 32-bit if supported, SQLITE_OMIT_FLOATING_POINT variants, debug/release, and sanitizers. Add NaN ordering/storage, NULL order keys, duplicate peers, text/blob keys, zero/negative offsets and expression affinity cases. Verify oracle assumptions and deterministic PRNG seeding across Tcl versions.

### P2 — UNION ALL subquery flattening with sibling parser-generated co-routines
- `unionall3.test` covers VALUES and compound SELECT subqueries in both FROM-clause orders, with parser-generated co-routines, LIMIT -1, multiple sibling VALUES terms, ordinary SELECT siblings and nested UNION ALL.
- It checks exact rows and aggregate counts (15/20/30) to catch missing, duplicated or mis-correlated output when flattening sibling co-routines.
- OPEN: add DISTINCT/ORDER BY/aggregate/window/outer-join/correlated references, LIMIT/OFFSET and empty-input cases; verify VDBE/TreeTrace plan and run with co-routine/flattening optimizations selectively disabled.

## Verification
- 5/5 3.55.0 snapshots passed canonical Git blob SHA-1 and byte-count checks against the complete two-tag inventory.
- 5/5 paths were confirmed absent from 3.54.1 (explicit inventory absence records; no fabricated empty source files).
- 5/5 new-file diffs passed SHA-256, byte-count and line-count checks.
- Archive CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans, independent TEMP extraction and revalidation are performed by the package builder.
- No SQLite TCL/C testfixture, C compilation, sanitizer, faultsim campaign, planner EQP execution or cross-architecture run was performed.
- No user database was opened or modified. No upstream SQLite source, platform production source, system configuration, PATH, ACL, service or deployment state was changed.

## Conclusion
R45 is PRELIMINARY / OPEN. Highest-risk validation areas are schema reset while statements/UDFs retain schema objects, OOM during multi-file TEMP-trigger commits, and numeric/outer-join planner correctness. The new tests provide meaningful regression intent but have not been executed. No P0 confirmed in this limited static review. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 5/5 3.55.0 test snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 5/5 3.54.1 absence records matched the complete inventory; no fabricated placeholder files.
- 5/5 new-file unified diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive: 16 entries; 30,902 bytes; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 5/5 source blobs, 5/5 absence records and 5/5 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, C compilation, sanitizer, faultsim campaign, planner EQP execution or cross-architecture run was performed.
