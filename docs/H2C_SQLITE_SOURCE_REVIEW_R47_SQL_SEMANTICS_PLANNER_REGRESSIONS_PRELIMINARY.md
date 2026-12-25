# H2-C SQLite 3.54.1 → 3.55.0 R47 SQL Semantics / Numeric Representation / Regex / Vtab / Join Regression Review

Status: PRELIMINARY — static review of 12 changed upstream regression tests. No SQLite testfixture execution.

## Scope
Changed tests:
- `test/csv01.test`
- `test/e_select.test`
- `test/fpconv1.test`
- `test/intreal.test`
- `test/join.test`
- `test/nulls1.test`
- `test/qrf01.test`
- `test/regexp1.test`
- `test/regexp2.test`
- `test/substr.test`
- `test/upfrom2.test`
- `test/values.test`

For each path, both 3.54.1 and 3.55.0 source snapshots were downloaded from the exact inventory commits and independently verified against canonical Git blob SHA-1. 24 snapshots total; 12 unified diffs.

## Findings

### P1 — REAL/INTEGER exactness at the 2^53 boundary, IntReal lifetime, and index record representation
`intreal.test` adds three connected regression groups:
1. A partial-index predicate can replace a table column with a WHERE-clause constant. The OP_Affinity applied to that constant must produce a true REAL, not an internal IntReal later serialized as an integer in a sorter or ephemeral table.
2. An INTEGER value above 2^53 that is not exactly representable as binary64 must not compare equal to a nearby REAL. Equality, scalar IN-list, and IN-subquery must agree in both operand directions. Coverage includes indexed range/equality, mixed INTEGER/REAL IN sets, and foreign-key enforcement/check.
3. Integer-valued REAL values should be returned to SQL as REAL, while index entries and WITHOUT ROWID records may use compact integer serial encoding. Coverage distinguishes table reads from raw index/table records written by CREATE INDEX, INSERT and UPDATE, and includes STRICT virtual REAL generated columns plus integrity_check.

Risk: accidental conversion between REAL and IntReal can change equality results, produce sorter/ephemeral type drift, or make FK checks disagree with ordinary comparisons. Internal integer serial encoding for integer-valued REAL is not itself a bug; the externally visible SQL type and comparison semantics must remain correct.
OPEN: execute all cases on 32/64-bit builds where supported, with/without STAT4 and relevant optimizer flags; add ±2^53 boundaries, int64 extremes, subnormals, negative zero, infinities/NaN, REAL affinity through views/CTEs/sorters/compound SELECT, partial indexes, WITHOUT ROWID composite keys, STRICT generated columns, FK CASCADE and integrity_check after REINDEX/VACUUM. Compare result values, typeof(), bytecode and raw serial types.

### P1 — floating-point debug decoder signed-overflow boundary and test-control compatibility
`fpconv1.test` changes the test harness from `sqlite3_db_config(...FP_DIGITS...)` to `SQLITE_TESTCTRL_FP_DIGITS`, consistent with the 3.55.0 public DBCONFIG option becoming a no-op. It also adds DEBUG-only `fpdecode()` cases at precision INT_MIN, near INT_MIN, very negative precision, large positive exponent and negative tiny values.
OPEN: run SQLITE_DEBUG and non-DEBUG builds; fuzz precision INT_MIN/INT_MAX, exponent limits, sign, zero/subnormal/Inf/NaN and allocation failures. Verify no signed overflow, undefined behavior or unbounded allocation. Ensure no production code depends on the no-op DBCONFIG setting to control formatting.

### P1 — REGEXP anchor/alternation semantics, escapes, open-ended repetition and nesting limit
`regexp1.test` clarifies that a leading ^ anchors only its alternative: `^a|b` matches a b alternative anywhere, while `^a|^b` anchors both. It covers grouping, URL-like expressions and case-insensitive regex.
`regexp2.test` adds:
- Trailing backslash is an invalid escape, not an implicit end-of-string anchor.
- Open-ended repetition `{m,}`, including zero minimum, grouped repetition and invalid descending bounds.
- Dollar anchor as a zero-width assertion that may be followed by assertions/optional terms and repeated groups.
- Parenthesis nesting is capped at 1000 levels; deeper patterns must return a bounded error rather than recurse indefinitely.
OPEN: run both regex implementations (if optional/static extension variants exist), test UTF-8, embedded NUL, malformed pattern, empty input, repeated anchors, alternation/grouping precedence, quantifier overflow, deeply nested patterns around 999/1000/1001, OOM and stack limits. Add adversarial catastrophic-backtracking/runtime-budget tests; nesting limit alone does not establish a CPU-time bound. Confirm error text is stable only where API contract requires it.

### P1 — RIGHT JOIN nesting limit must clean up WHERE-clause ownership
`join.test` adds a reproducer where a deeply nested RIGHT JOIN reaches the join-count limit while an innermost WHERE clause is attached. It must return “too many RIGHT JOINs” without leaking the WHERE expression or corrupting parser/join state.
OPEN: run DEBUG/ASAN/UBSAN/LSAN; vary the failure point across nested RIGHT/FULL joins, ON/USING/WHERE, subqueries, CTEs, views, parser OOM and repeated prepare/finalize. Confirm error path frees expression lists exactly once and the connection remains usable after the failed prepare.

### P1 — CSV virtual-table failed cursor open cleanup and empty trailing fields
`csv01.test` reproduces a memory leak when a CSV cursor is opened for a file that cannot be read, then drops the TEMP virtual table. It also verifies CSV data ending in a comma preserves the trailing empty field for each row.
OPEN: execute under ASAN/LSAN with repeated failed xOpen/xFilter, DROP/recreate, missing/permission-denied/directory/short-read files, schema rollback and OOM. Verify cursor/vtab allocations and file handles are released exactly once. Test CRLF, quoted trailing empty fields, embedded newline, BOM, invalid UTF-8 and row-width mismatch.

### P2 — compound SELECT ordering expectation must not be mistaken for a SQL guarantee
`e_select.test` changes the expected row sequence for a compound expression involving UNION and UNION ALL. Without an explicit ORDER BY, SQL does not guarantee output order. Treat this as a regression expectation for the current implementation/testfixture, not an application-facing ordering contract.
OPEN: run across query plans, indexes, temp_store, ANALYZE, sorter/co-routine choices and compile options; assert row multiset and multiplicity separately from deterministic implementation-specific order. Add explicit ORDER BY where the application requires ordering.

### P2 — WITHOUT ROWID NULLS LAST after ALTER TABLE ADD COLUMN
`nulls1.test` covers WITHOUT ROWID primary-key rows after ADD COLUMN with no default or a constant default, explicit NULL insertion, IN predicates and ORDER BY NULLS LAST. It also protects ordinary rowid table ordering.
OPEN: add multiple composite primary keys, descending PK columns, generated/hidden columns, STRICT tables, default expressions, ALTER with active cursors, VACUUM and integrity_check. Verify old records synthesize defaults correctly without rewriting or misordering NULL values.

### P2 — CLI formatting output and empty multi-statement result sets
`qrf01.test` adds HTML `-null` rendering, multiinsert batching with rowcount, empty results across multiple statements, line mode with column names wider than screen width, wide Unicode display, and control characters in column names.
OPEN: run shell tests under UTF-8/UTF-16 console and redirected output, widths 0/1/edge cases, combining characters, East Asian width, emoji, tabs/newlines/control bytes, BLOB/NULL and multi-result statements. Ensure no terminal escape injection, truncation or rowcount drift. CLI formatting is not core SQL engine behavior.

### P2 — zero-length BLOB substr() must preserve BLOB type
`substr.test` verifies `substr(x'', ...)` and `substr(zeroblob(0),...)` return empty BLOB `X''`, not NULL, including a start beyond a one-byte BLOB.
OPEN: test TEXT/BLOB overloads, negative/zero/large offsets, NULL inputs, UTF-8 multibyte text, zeroblob, embedded NUL and OOM. Assert both value and typeof().

### P2 — UPDATE FROM view trigger under ORDER BY/LIMIT
`upfrom2.test` adds UPDATE against a UNION ALL view with an INSTEAD OF UPDATE trigger, joined to a source table, using ORDER BY DESC LIMIT 3. It protects `generateOutputSubroutine()` when destination is SRT_Table under UPDATE_DELETE_LIMIT and verifies trigger side effects follow the chosen order.
OPEN: run with UPDATE_DELETE_LIMIT enabled/disabled, duplicate source matches, NULL join keys, ties without a unique ORDER BY, LIMIT/OFFSET, RETURNING, trigger errors/ROLLBACK, attached databases and views with DISTINCT/aggregate/compound SELECT. Do not promise deterministic order for ties absent a unique sort key.

### P2 — correlated name resolution in first VALUES row
`values.test` verifies an identifier named `true` from an outer query is resolved consistently in the first VALUES row and later rows inside a row-value IN expression. It compares row order permutations and related IS TRUE / IS NOT FALSE expressions.
OPEN: add nested correlated subqueries, shadowed identifiers, quoted identifiers, CTE/VALUES nesting, aliases, compound SELECT, NULL and numeric affinity cases. Compare row-value IN list semantics with equivalent explicit SELECT forms.

## Verification
- 12/12 paths had both 3.54.1 and 3.55.0 snapshots.
- 24/24 canonical Git blob SHA-1 and byte-count checks passed.
- 12/12 unified diffs generated and SHA-256/byte/line manifests recorded.
- No SQLite TCL/C testfixture, CLI test, DEBUG build, sanitizer, planner execution, VDBE comparison or cross-architecture run was performed.
- No SQLite upstream source, platform production source, user database, system configuration, PATH, ACL, service or deployment state was modified.

## Conclusion
R47 is PRELIMINARY / OPEN. Highest-risk areas are REAL/IntReal comparison and serialization semantics around 2^53, REGEXP parser boundary handling, fpdecode signed overflow, and parser cleanup on RIGHT JOIN limit errors. Test changes are regression evidence only; they do not prove the implementation passes. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 12/12 changed test paths had both 3.54.1 and 3.55.0 snapshots.
- 24/24 canonical Git blob SHA-1 and byte-count checks passed.
- 12/12 unified diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive: 42 entries; 141,755 bytes; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 24/24 source blobs and 12/12 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, CLI test, DEBUG build, sanitizer, planner execution, VDBE comparison or cross-architecture run was performed.
