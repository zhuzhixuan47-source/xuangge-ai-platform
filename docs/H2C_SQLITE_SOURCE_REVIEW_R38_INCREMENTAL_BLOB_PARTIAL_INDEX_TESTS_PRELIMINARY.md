# H2-C SQLite 3.54.1 → 3.55.0 R38 Incremental Blob / Partial Index / Schema Regression Tests

Status: PRELIMINARY — upstream test source review only; the SQLite TCL testfixture has not run.

## Scope
Eight changed upstream regression tests:
- `test/incrblob.test`
- `test/incrblob3.test`
- `test/index6.test`
- `test/indexA.test`
- `test/indexexpr1.test`
- `test/hidden.test`
- `test/strict1.test`
- `test/view.test`

16 version/path manifest records; 16 real snapshots; 8 same-path unified diffs. These tests were not in the R34/R35 selected test evidence packages.

## Coverage findings

### Incremental BLOB cursor restore / SQLITE_MOVED
- `incrblob.test` adds ROLLBACK and ROLLBACK TO cases where the blob length changes from a large value back to a smaller one; stale offsets must not read beyond the refreshed payload.
- It covers a handle opened on a row inserted inside a transaction that is later rolled back; the handle must not read a neighboring row.
- It covers rollback changing the size of a preceding column while the target BLOB remains readable with correct content, directly exercising recomputation of the BLOB's row offset.
- It distinguishes ordinary cursor save/restore caused by writes to other rows from rollback invalidation.
- It covers rollback changing the target column from BLOB to INTEGER, including error-code/message propagation and subsequent SQLITE_ABORT after handle invalidation.

### Partial-index write protection
- `incrblob3.test` verifies that a writable incremental-BLOB handle cannot open a column used by a partial-index WHERE clause, including a column used only by an expression predicate.
- It verifies unrelated BLOB columns remain writable and integrity_check stays OK.
- It verifies CREATE INDEX is rejected while a writable incremental-BLOB handle is open, but allowed with a read-only handle.

### Partial-index covering / integrity_check
- `index6.test` checks covering-index selection when a partial-index predicate implies a WHERE term, while preserving storage-class semantics for a column with no declared type.
- It verifies the optimization is not used if that column is projected, compared, ordered, or used on the nullable side of a LEFT JOIN.
- It deliberately edits sqlite_schema to create both surplus and missing partial-index entries; integrity_check must report both even when index cardinality is misleading.
- It covers table-specific integrity_check, row-count limits, quick_check behavior, WITHOUT ROWID partial indexes, mixed missing/surplus entries, and a database containing views/virtual tables.

### Partial-index implication / expression and LEFT JOIN semantics
- `indexA.test` checks partial-index implication across AND/OR and rowid terms, CAST/affinity edge cases, and LEFT JOIN behavior where OP_Once/IF_NULL_ROW must not leak a constant into unmatched rows.
- `indexexpr1.test` exercises indexed expressions inside scalar subqueries used by aggregates/GROUP BY, FILTER, nested subqueries, correlated subqueries, group_concat ORDER BY, and sorter paths. It also checks stale index cursor values do not leak across outer-loop iterations.

### Schema/rowid and nesting limits
- `hidden.test` covers hidden columns before an INTEGER PRIMARY KEY in INSERT without a column list, and generated columns in the same layout.
- `strict1.test` covers STRICT ALTER TABLE ADD COLUMN scan avoidance for no/NULL defaults, lossless default affinity conversions, generated-column type validation, CHECK validation, and authorizer interaction.
- `view.test` covers nested FROM subqueries and view chains at the SQLITE_LIMIT_EXPR_DEPTH boundary.

## Cross-batch impact
- R34's P1 item “incremental-blob retry lacks a dedicated regression test” is closed at the test-source coverage level by `incrblob.test` cases 10.1–10.7; runtime execution remains OPEN.
- R34's partial-index write restriction is covered by `incrblob3.test` cases 9.1–9.5 and 10.1–10.4; runtime execution remains OPEN.
- R35's partial-index integrity_check missing/surplus matrix is present in `index6.test` cases 21.0–21.32; runtime execution remains OPEN.
- R13 hidden-column/rowid and generated-column insertion behavior has additional test coverage in `hidden.test`; runtime execution remains OPEN.

## P1 OPEN
- All eight test files remain unexecuted in the official 3.55.0 testfixture. In particular, R34's SQLITE_MOVED retry behavior and R35's partial-index integrity_check logic still need target-build execution, not just source review.
- Incremental BLOB tests need fault injection around blobSeekToRow failure, VDBE finalize, repeated cursor restore, and statement lifetime; existing tests exercise normal rollback/reseek paths.
- Partial-index integrity_check tests use writable_schema to manufacture mismatch states; validate behavior under SQLITE_DBCONFIG_DEFENSIVE / trusted_schema and corruption/fault injection configurations.
- LEFT JOIN partial-index implication and OP_Once/IF_NULL_ROW cases need VDBE/TreeTrace evidence to confirm the intended optimized and non-optimized paths are both exercised.

## P2 OPEN
- The incremental BLOB tests are primarily read-only handle rollback cases; add writable-handle rollback and concurrent writer/reader lifetime tests if supported by the API contract.
- Partial-index implication coverage should include collations, expression indexes with nondeterministic/innocuous functions, NULL/NaN, and multi-column partial predicates.
- Hidden-column tests should include multiple generated STORED/VIRTUAL columns and WITHOUT ROWID tables.
- STRICT ALTER tests use page-fetch counts as a proxy for scan avoidance; run on multiple page sizes/cache states and validate exact scan behavior.
- View nesting tests depend on SQLITE_LIMIT_EXPR_DEPTH being enabled; confirm behavior in builds where expression depth is disabled.

## Verification limits
- Snapshot and diff identity checks are to be completed by the R38 package builder.
- No SQLite TCL/C testfixture, ASAN/UBSAN/Valgrind, Windows native build, or VDBE trace run was performed.
- No user database was opened or modified. No SQLite build, service, external server, deployment, system configuration, ACL, PATH, or production source was changed.
- Platform test results are not a substitute for these SQLite upstream tests.

## Conclusion
R38 remains PRELIMINARY / OPEN. It supplies concrete upstream test-source coverage for several R34/R35 findings, but does not close runtime validation. No P0 confirmed in this limited test-source review. H2-C overall remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- Source manifest: 16/16 snapshots passed canonical Git blob SHA-1 and byte-count checks.
- Diff manifest: 8/8 SHA-256, byte-count, and line-count checks passed.
- Checkpoint archive: 30 entries; ZIP CRC/full reads, duplicate/unsafe path, and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 16/16 source blobs and 8/8 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture or platform test suite was run in this test-source-only batch.
