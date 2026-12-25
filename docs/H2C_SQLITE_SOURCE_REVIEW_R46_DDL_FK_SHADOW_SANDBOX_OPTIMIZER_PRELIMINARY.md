# H2-C SQLite 3.54.1 → 3.55.0 R46 ALTER DROP / Foreign-Key Affinity / Shadow Tables / Sandbox AST / HAVING Pushdown / FTS3 Corruption Review

Status: PRELIMINARY — focused static review of seven newly added upstream regression assets; no SQLite testfixture execution.

## Scope
- Newly added in 3.55.0: `test/alterdropcol3.test`, `test/fkey08.sql`, `test/fkey09.sql`, `test/shadowname.test`, `test/sandbox1.sql`, `test/havingtowhere.sql`, `test/fts3corrupt8.test`.
- 7 present 3.55.0 snapshots, 7 explicit 3.54.1 absence records, 7 new-file diffs.
- No production source changes. Static review only.

## Findings

### P1 — ALTER TABLE DROP COLUMN while a same-connection statement is scanning
- `alterdropcol3.test` steps a SELECT, then attempts `ALTER TABLE ... DROP COLUMN` from the same connection while the SELECT is still active.
- The DDL must return SQLITE_LOCKED, and the original SELECT must continue with correct column values. Coverage includes rowid and WITHOUT ROWID tables, full scans, non-covering index scans, rowid lookups driven by an outer loop, dropping the last column, and the direct sqlite3_prepare/sqlite3_step C API.
- It also scans a different table on the same connection; the active-reader check is connection-wide, so ALTER must still fail rather than risk invalidating shared schema/table state.
- OPEN: run under DEBUG/ASAN/UBSAN, test multiple active readers/cursors, RETURNING, virtual tables, generated/hidden columns, triggers, attached schemas and concurrent second connections. Verify SQLITE_LOCKED extended codes and that DDL does not mutate schema or invalidate active cursor column offsets.

### P1 — Foreign-key comparison must apply parent-key affinity correctly
- `fkey08.sql` covers parent/child affinity mismatches (TEXT/INTEGER/REAL/BLOB), parent numeric affinity, child values stored as text/numbers, NOCASE collation, CASCADE/SET NULL/no-action constraints, and child indexes both absent and present.
- `fkey09.sql` focuses on the optimization in `fkChildKeyIsIndexed()`: if parent-vs-child equality does not naturally apply parent affinity, an extra IN term may be generated only when a suitable child-key index exists (child key is the left-most index column, index is non-partial, and collation matches). The extra IN term is visible as OP_Cast in the FK action subprogram.
- It explicitly rejects unsuitable indexes: wrong left-most column, child key not left-most, partial index, wrong collation, or composite-key order not matching the full child key. It checks EXPLAIN QUERY PLAN, bytecode, actual CASCADE results, no-action FK enforcement and PRAGMA foreign_key_check. The IN optimization is intentionally limited to BINARY parent collation; NOCASE/RTRIM cases do not use it even with a matching child index.
- OPEN: run on all supported storage classes and collations; add composite parent keys with mixed collations/affinities, WITHOUT ROWID parents/children, partial-index predicates, expression indexes, NULL child keys, deferred constraints, ON UPDATE/DELETE actions and malformed schema. Compare optimized/unoptimized execution results and ensure the optimization never changes constraint semantics.

### P1 — Defensive mode must reserve virtual-table shadow names across schema load/order
- `shadowname.test` creates an FTS3 virtual table, drops its shadow table, then enables DEFENSIVE mode. Ordinary table/view/index creation using the reserved shadow name must be rejected even when schema has not yet been loaded.
- It covers main schema, TEMP objects, TEMP triggers attempting to write a shadow table, and a virtual table in an attached database. A TEMP shadow-like name is allowed when no virtual table with the corresponding name exists in TEMP; main.v_segments is allowed when only aux.v exists.
- OPEN: extend to FTS4/FTS5/RTree/other virtual tables, case-folding, quoted identifiers, attached-schema reorder/detach/reattach, schema reload, malformed sqlite_schema and defensive-mode toggles. Verify no cross-schema false positive or bypass.

### P1 — HAVING-to-WHERE and window predicate pushdown must preserve group-key value distinctions
- `havingtowhere.sql` demonstrates that GROUP BY considers numeric values such as 1 and 1.0 equal, while expressions such as typeof(), arithmetic, CAST/TEXT-affinity comparisons, functions and non-BINARY collations can distinguish them.
- Moving such a HAVING term into WHERE, or pushing an outer WHERE term beneath a window PARTITION BY, can drop rows from a group/partition and change aggregates. Tests 200–214 cover terms that must not move; disabling the optimization is used as the semantic reference.
- Tests 300–322 cover terms that should move, using partial indexes whose WHERE clause matches the HAVING predicate; EQP must show the covering partial index. Test 400 covers a conservative TK_IN case that must not be moved.
- OPEN: run the SQL script and add generated columns, STRICT/ANY, expression GROUP BY, collations, NULLs, subqueries, aggregate FILTER, window frames, DISTINCT and partial-index implication interactions. Differentially compare optimization enabled/disabled results and inspect VDBE/TreeTrace; ensure plan assertions are stable under pinned compile options/statistics.

### P1 — FTS3/4 incremental merge must reject corrupt signed 64-bit segment ranges
- `fts3corrupt8.test` creates four level-0 segments, creates a partial level-1 merge, then corrupts `%_segdir.start_block/end_block` with INT64_MIN/INT64_MAX, negative or inverted ranges, and overflowing leaf-data byte counts.
- Each incremental merge must return SQLITE_CORRUPT (“database disk image is malformed”) rather than overflowing signed integer arithmetic, wrapping a block ID or proceeding with invalid segment state.
- OPEN: run under UBSAN/ASAN and 32/64-bit builds where supported; fuzz start/end/leaf-byte encodings around INT64_MIN/MAX, malformed token counts, zero/negative ranges, missing segment blocks, repeated merge steps, savepoint rollback and database reopen. Confirm no writes are committed after corruption detection.

### P2 — SQLITE_ENABLE_SANDBOX_FUNCTION is an AST expression rewrite, not an OS sandbox
- `sandbox1.sql` is a CLI regression script gated by `ENABLE_SANDBOX_FUNCTION`. It expects unsupported signatures, multiple or inconsistent sandbox calls and expressions outside the allowed predicate shape to raise “sandbox violation”; a constrained predicate with matching identifiers/arguments is accepted and can still use an index.
- This is SQL expression/AST rewriting behavior only. It does not isolate native extensions, UDFs, file access, process execution, memory, or OS capabilities. It must not be treated as a security boundary or substitute for process isolation.
- OPEN: run only in a dedicated CLI build with the feature enabled; test nested expressions, aliases, CTEs, views, triggers, parameters, collations, query rewrites, malformed ASTs and optimizer interactions. Verify the feature is absent when disabled and does not accidentally become enabled in production builds.

## Verification
- 7/7 3.55.0 snapshots passed canonical Git blob SHA-1 and byte-count checks against the complete two-tag inventory.
- 7/7 paths were confirmed absent from 3.54.1 (explicit inventory absence records; no fabricated empty files).
- 7/7 new-file diffs passed SHA-256, byte-count and line-count checks.
- Archive CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans, independent TEMP extraction and revalidation are performed by the package builder.
- No SQLite TCL/C testfixture, CLI script execution, C compilation, sanitizer, FK bytecode/EQP runtime, FTS corruption campaign or planner differential run was performed.
- No user database was opened or modified. No upstream SQLite source, platform production source, system configuration, PATH, ACL, service or deployment state was changed.

## Conclusion
R46 is PRELIMINARY / OPEN. Highest-risk areas are FK affinity/collation optimization correctness, schema/active-cursor safety during ALTER DROP COLUMN, HAVING/window pushdown semantic preservation and corrupt FTS segment integer bounds. The sandbox function is not an OS security sandbox. No P0 confirmed in this limited static review. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 7/7 3.55.0 snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 7/7 3.54.1 absence records matched the complete inventory; no fabricated placeholder files.
- 7/7 new-file diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive: 20 entries; 36,287 bytes; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 7/7 source blobs, 7/7 absence records and 7/7 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, CLI script execution, C compilation, sanitizer, FK bytecode/EQP runtime, FTS corruption campaign or planner differential run was performed.
