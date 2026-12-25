# H2-C SQLite 3.54.1 → 3.55.0 R48 Collation / IN / Planner / ORDER BY / WITHOUT ROWID Regression Review

Status: PRELIMINARY / OPEN. Static source-test review only; no SQLite testfixture execution.

## Scope and identity
15 changed test paths, each snapshotted from both exact inventory commits:
- test/collate4.test
- test/collateB.test
- test/enc.test
- test/in.test
- test/in7.test
- test/indexedby.test
- test/insert4.test
- test/orderby1.test
- test/orderbyB.test
- test/rowvalue9.test
- test/rowvalueA.test
- test/seekscan1.test
- test/where9.test
- test/with1.test
- test/without_rowid3.test

Git mirror commits:
- 3.54.1: 57520227c95396ce39ba6ecaac8d475b78dd3964
- 3.55.0: 65ceee7c97b1ec3db2c2e76a78f3c254abc1d473

30 snapshots downloaded and verified against canonical Git blob SHA-1 and byte length. 15 unified diffs generated.

## Findings

### P1 — Collation precedence and flattening invariance
`collate4.test` adds a scalar IN-subquery case where the RHS projection carries explicit NOCASE. The expected result must remain identical before and after creating an index on the left table.
`collateB.test` verifies that a subquery result expression `x||''` has BINARY collation; when it is the left operand, its collation takes precedence over the right NOCASE column. Reversing operands changes the applicable collation. The same semantics must hold with query-flattener enabled and disabled.
Risk: planner flattening or index selection must not silently change expression collation or operand precedence. An index-assisted IN implementation must preserve the same comparison semantics as a scan.
OPEN: run with flattening on/off, automatic indexes, covering/non-covering indexes, composite indexes, partial indexes, views/CTEs, unary +, CAST, explicit COLLATE on both operands, nested IN/EXISTS, NOCASE/RTRIM/custom collations, UTF-8 edge cases and STAT4. Compare result sets and VDBE comparison opcodes.

### P1 — Empty IN-list semantics, NULL sorting, and scalar/vector IN NULL-vs-FALSE distinction
`in.test` adds ORDER BY of an expression involving `IN ()` and `NOT IN ()`, with rows 1, text and NULL. It also checks that `0 IN ()` is integer false and that IS comparisons do not collapse into an incorrect result. A test harness NULL representation is explicitly set.
`in7.test` adds a vector NOT IN case with a DESC composite index and a NULL-bearing row; result must distinguish NULL from FALSE consistently with and without the index. It also adds trigger/view combinations where IN-subquery execution occurs in trigger programs, including nested scalar predicates and multiple trigger statements.
Risk: optimized vector IN/NOT IN may mishandle NULL propagation, DESC index traversal, composite key comparison or trigger subprogram state. Empty IN lists have special deterministic semantics and must not accidentally inherit NULL behavior.
OPEN: test vector arity 1–4, NULL in each left/right component, duplicate keys, mixed storage classes, ASC/DESC permutations, partial/covering indexes, WITHOUT ROWID, correlated subqueries, trigger recursion, WHEN clauses, multiple trigger statements, statement rollback and query-plan variations. Compare indexed execution against NOT INDEXED/full-scan oracle.

### P1 — Scalar-subquery collation must not leak into surrounding comparison context
`rowvalueA.test` adds explicit contrasts:
- A scalar subquery returning a NOCASE expression compares using the scalar-subquery expression's effective collation behavior, which differs from a direct parenthesized expression.
- The distinction is exercised for scalar equality, row-value equality, CASE base expression, row-value CASE, BETWEEN and row-value BETWEEN.
Risk: name/expression resolution or collation propagation may incorrectly preserve or discard a collation through scalar-subquery and row-value expression boundaries. A local rewrite that treats a scalar subquery like its selected expression could change results.
OPEN: test multi-column subqueries, correlated scalar subqueries, aliases, views/CTEs, nested row-values, mixed explicit/default collations, NULLs, CASE with multiple WHEN arms, BETWEEN asymmetric bounds and optimizer flattening/materialization. Confirm expression collation metadata and VDBE compare flags.

### P1 — ORDER BY collation of inner subquery must not satisfy incompatible outer ORDER BY
`orderbyB.test` covers inner ORDER BY terms referenced by output alias or column number with a COLLATE different from the output column's collation. An outer ORDER BY must still apply its own collation and, where needed, use a second sorter. It tests ascending/descending order, view expansion, and the reverse direction where the declared column is NOCASE but inner sort is BINARY. EQP expectations distinguish a required outer temp B-tree from a case where sort reuse is safe.
Risk: sorter elimination/reuse can produce a valid inner ordering but violate outer ordering semantics, especially when LIMIT makes the inner order observable. Alias and ordinal resolution are separate planner paths.
OPEN: add NULLS FIRST/LAST, LIMIT/OFFSET, DISTINCT, compound SELECT, window ORDER BY, collations with custom implementations, expressions with CAST/concatenation, ties with explicit unique tiebreakers, views/CTEs and reverse_unordered_selects. Verify both row order and EQP without overfitting unstable subquery IDs.

### P1 — WHERE OR candidate-set eviction can select a materially worse join order
`where9.test` constructs controlled sqlite_stat1 estimates and multiple OR branches. When the WhereOrSet is full, the planner should evict the most expensive candidate, retaining a candidate that allows the large table to become the innermost loop. EQP expects multi-index OR searches and a bloom filter/automatic index on the large table; a second query compares result counts against NOT INDEXED.
Risk: a cost-ranking inversion can create severe plan regressions or choose a bad join order while still returning correct rows.
OPEN: run exact EQP on 3.55.0 and 3.54.1; vary statistics, table cardinalities, duplicate OR branches, NULL selectivity, partial indexes, covering indexes, automatic indexes, bloom filter capability, STAT4 and no_optimization permutations. Compare result equality with NOT INDEXED and record runtime/loop counts. Do not treat exact EQP text as a stable public contract.

### P1 — WITHOUT ROWID INSERT transfer optimization requires compatible physical index layouts
`insert4.test` creates source and destination WITHOUT ROWID tables with same logical column count but different primary/unique index column order. It asserts INSERT SELECT must not use the direct transfer optimization when storage layouts differ; integrity_check and selected rows must still match. A same-definition destination remains eligible and increments xferopt_count.
Risk: copying raw index records across incompatible primary/secondary index layouts could produce corrupt or mis-associated records even if column order in SELECT appears compatible.
OPEN: test multiple unique indexes, collations, DESC key terms, generated/hidden columns, STRICT, nullable/non-null constraints, differing affinities, WITHOUT ROWID composite PK permutations, triggers, foreign keys, conflict clauses, attached DB and schema changes. Assert optimization eligibility only for proven layout identity and run integrity_check/quick_check after insert, delete, update, REINDEX and VACUUM.

### P1 — Row-value IN with ANALYZE and join constraints must preserve multiplicity and correct table references
`rowvalue9.test` adds an ANALYZE case with two tables, equality join and a multi-row row-value IN list. It verifies COUNT, each table projection and SELECT * all return the expected single matching row.
Risk: row-value IN loop/index planning may bind a vector to the wrong table cursor or duplicate/drop rows after statistics-driven plan changes.
OPEN: composite indexes, WITHOUT ROWID, multiple matching rows, duplicate IN tuples, correlated subqueries, LEFT/RIGHT joins, NULLs, mixed affinities, ANALYZE/STAT4 and forced join orders. Compare each projection with an equivalent explicit OR/EXISTS reference query.

### P2 — UTF-16 ALTER TABLE ADD COLUMN BLOB default conversion
`enc.test` adds UTF16 database encoding, a BLOB default x'9e2e', ALTER TABLE ADD COLUMN and a separately created table with the same default. Casting both values to TEXT must match.
Risk: default value materialization for an ALTER-added column may differ from a value stored at CREATE TABLE/INSERT time when encoding conversion is involved.
OPEN: UTF16LE/BE, BLOB defaults of odd/even length, empty and multi-byte BLOBs, NULL/default expression cases, VACUUM, backup/restore, schema reload, generated columns and integrity_check. Verify byte sequences and typeof() before/after CAST.

### P2 — NOT INDEXED on WITHOUT ROWID primary key table
`indexedby.test` adds a WITHOUT ROWID table with PRIMARY KEY and UNIQUE index; SELECT NOT INDEXED must return the correct row and EQP must show SCAN t1, not use a secondary index.
Risk: planner may treat the primary-key storage b-tree as an ordinary selectable index despite NOT INDEXED, or misreport the plan.
OPEN: composite PK, secondary UNIQUE indexes, ORDER BY, covering columns, joins, INDEXED BY/NOT INDEXED conflicts and EQP across builds. Confirm NOT INDEXED means table scan semantics for WITHOUT ROWID.

### P2 — ORDER BY constant expression must not trigger unwanted row reordering
`orderby1.test` adds `ORDER BY 123 ISNULL` with reverse_unordered_selects=OFF and expects insertion order. Since this ORDER BY term is constant, it does not define a meaningful tie-breaker; applications must not rely on row order without a unique ordering term.
OPEN: reverse_unordered_selects ON/OFF, indexes, WITHOUT ROWID, LIMIT/OFFSET and explicit secondary keys. Separate regression test expectation from SQL ordering guarantees.

### P2 — Seek-scan OR expression on WITHOUT ROWID composite primary key
`seekscan1.test` adds a WITHOUT ROWID composite PK with OR branches: `a=2 OR (a=1 AND b IN (1,2))`, after ANALYZE. It protects seek-scan/index selection while returning both matching rows.
OPEN: reverse branch order, larger composite keys, DESC PK columns, NULLs, duplicate IN values, STAT4, no_optimization, skip-scan disabled and forced scans. Compare with NOT INDEXED reference.

### P2 — CTE/subquery FROM-term limit error classification
`with1.test` updates a deeply nested CTE/subquery test's expected error from “VIEWs and/or subqueries nested too deep” to “too many FROM clause terms, max: 200”.
Risk: parser/semantic analysis resource limit classification changed; callers/tests may depend on exact error class or message. This does not by itself prove a vulnerability or regression.
OPEN: test 199/200/201 FROM terms, nested CTEs/views, joins, compound SELECT, recursive CTE, OOM and error recovery. Verify bounded resource use and connection usability after prepare failure.

### P2 — ALTER REFERENCES default test now uses a quoted constant
`without_rowid3.test` changes three test variants from `DEFAULT CURRENT_TIME REFERENCES` to `DEFAULT 'CURRENTTIME' REFERENCES` while expecting the non-NULL default restriction. The new form unambiguously tests a non-NULL literal default rather than a time keyword expression; it is not equivalent coverage of CURRENT_TIME behavior.
OPEN: preserve separate cases for CURRENT_TIME, CURRENT_DATE, CURRENT_TIMESTAMP, quoted text, numeric and NULL defaults across rowid/WITHOUT ROWID, TEMP/attached schema and foreign_keys on/off. Verify parser classification of constant/non-constant defaults and ALTER TABLE FK restriction.

## Verification
- 15/15 changed paths had both 3.54.1 and 3.55.0 snapshots.
- 30/30 canonical Git blob SHA-1 and byte-count checks passed.
- 15/15 unified diffs generated with SHA-256, byte-count and line-count manifests.
- The R48 candidate scan found 205 changed test paths in the complete inventory, 170 represented in prior R9–R47 audit artifacts, and 35 not matched in those records before this batch. R48 selects 15 of those 35; 20 remain unmatched for subsequent batches. This is a manifest-text coverage comparison, not proof that all prior tests were substantively audited.
- No SQLite TCL/C testfixture, CLI test, DEBUG build, sanitizer, planner execution, VDBE comparison, performance benchmark or cross-architecture run was performed.
- No SQLite upstream source, platform production source, user database, system configuration, PATH, ACL, service or deployment state was modified.

## Conclusion
R48 is PRELIMINARY / OPEN. Highest-risk subjects are collation stability across flattening/index paths, NULL semantics in vector IN with DESC indexes and trigger subprograms, ORDER BY collation/sorter reuse, OR planner candidate eviction, and WITHOUT ROWID transfer optimization layout checks. Test additions are regression evidence only and do not prove implementation behavior. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 15/15 changed test paths had both 3.54.1 and 3.55.0 snapshots.
- 30/30 canonical Git blob SHA-1 and byte-count checks passed.
- 15/15 unified diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive was independently extracted and rechecked: 51 entries; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed; 30/30 source blobs and 15/15 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, CLI test, DEBUG build, sanitizer, planner execution, VDBE comparison, performance benchmark or cross-architecture run was performed.
