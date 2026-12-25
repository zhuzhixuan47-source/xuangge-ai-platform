# H2-C SQLite 3.54.1 → 3.55.0 R39 Memory / Journal / Numeric Regression Test Review

Status: PRELIMINARY — upstream test source review only; the SQLite TCL/CLI test harness has not run.

## Scope
- `test/mjournal.test`
- `test/subjournal.test`
- `test/misc8.test`
- `test/zeroblob.test`
- `test/nan.test`
- `test/notify2.test`
- `test/reprepare.test`
- `test/overflow1.sql` (added in 3.55.0)
- `test/pcacheleak.test` (added in 3.55.0)
- 18 version/path manifest records; 16 real snapshots and two added-file markers; 7 same-path unified diffs.

## Coverage findings

### Rollback journal / super-journal
1. `mjournal.test` builds stale journals that reference a super-journal file that no longer exists, then checks TRUNCATE, PERSIST, DELETE, and exclusive-locking modes truncate/zero the stale journal before a later rollback can be skipped.
2. It creates non-ASCII UTF-8 super-journal names and computes both signed-char and unsigned-char checksums. Recovery must accept either valid checksum and roll back when both are wrong.
3. It injects an attached-database write failure during multi-database COMMIT while a file-backed TEMP database is dirty. It verifies main/attached/TEMP data are rolled back and no TEMP super-journal file is emitted.
4. `subjournal.test` corrects test cleanup to remove the actual backup target filename before partial backup tests.

### Malformed-page / cache leak regression
- New `pcacheleak.test` builds a deliberately corrupted B-tree page with a fake cell pointer at the page end and a varint that runs beyond the page buffer.
- With cell_size_check OFF, the malformed page can appear to contain a third row; with cell_size_check ON, it must be rejected as malformed.
- Four byte-identical copies are opened simultaneously. If heap-address bytes leak through the rowid overread, results differ across allocations; expected result is a single stable value, zero.
- This is a targeted regression for the R10 pcache page-header layout mitigation and corrupted-page overread disclosure.

### Numeric / encoding / VM behavior
- `overflow1.sql` tests decimal_pow2 int32 range errors, decimal/dtostr output-length caps, and canonical positive zero from decimal_add('-1234','1234').
- `nan.test` changes the expected tiny-negative floating result from +0.0 to -0.0, matching negative-zero preservation.
- `zeroblob.test` checks zeroblob-to-TEXT semantics in UTF-16LE/BE: the zero bytes must remain identical to BLOB literals, stored values, materialized CTE results, and zeroblob bind APIs; it also compares inlined/materialized CTE plans and upper/lower behavior.
- `misc8.test` adds an eval() error case where a prior result row was accumulated before a later statement fails; output must not leak the earlier result.
- `notify2.test` now asserts sqlite3_close() returns SQLITE_OK before reopening after SQLITE_LOCKED, and at final close.
- `reprepare.test` creates a partial index after a statement is prepared, then rebinds a parameter; the statement must reprepare again because the plan depends on that value.

## P1 OPEN
- Stale super-journal recovery, signedness compatibility, and multi-database TEMP rollback tests have not run in the official testfixture; validate under Unix and Windows VFS and with injected IOERR at each journal/super-journal write/sync boundary.
- `pcacheleak.test` is a focused proof against the specific page-overread disclosure. Run under ASAN/UBSAN and allocator variation, and test cell_size_check ON/OFF across page sizes and malformed varint lengths.
- `misc8.test` eval() output isolation needs nested eval, callback error, OOM, and partial-result error injection to ensure no prior output buffer is exposed or retained.
- `zeroblob.test` needs target UTF-16LE/BE builds with CTE inlining/materialization and bind_zeroblob/64 paths executed; current evidence is test source only.
- `reprepare.test` needs VDBE/EXPLAIN evidence and actual testfixture execution for parameter changes across schema/index creation.

## P2 OPEN
- `nan.test` changes a single negative-zero expected value; add signbit and storage/serialization round-trip cases across REAL, TEXT, JSON and aggregate paths.
- `notify2.test` checks close result codes but needs stress/repeat runs to prove no lingering locked statements or cleanup leaks.
- `overflow1.sql` should run with the actual decimal extension and CLI harness, including length-limit boundaries and integer overflow cases.
- `subjournal.test` cleanup correction should be checked for repeated and parallel test execution.

## Verification limits
- Snapshot and diff identity checks are to be completed by the R39 package builder.
- No SQLite TCL/C testfixture, CLI test, ASAN/UBSAN/Valgrind, Windows VFS, or power-loss/fault harness was run.
- No user database was opened or modified. No SQLite build, service, external server, deployment, system configuration, ACL, PATH, or production source was changed.
- Platform test results do not substitute for SQLite upstream tests.

## Conclusion
R39 remains PRELIMINARY / OPEN. The tests add meaningful source-level coverage for stale journal cleanup, cross-platform super-journal checksum interpretation, multi-database TEMP rollback, corrupted-page overread disclosure, UTF-16 zeroblob conversion, negative zero, eval() output isolation, and statement reprepare. No P0 confirmed in this limited test-source review. H2-C overall remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- Source manifest: 18 records; 16 real snapshots passed canonical Git blob SHA-1 and byte-count checks; two added-file markers correctly confirm the 3.54.1 files are absent and 3.55.0 files are present.
- Diff manifest: 7/7 SHA-256, byte-count, and line-count checks passed.
- Checkpoint archive: ZIP CRC/full reads, duplicate/unsafe path, and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 16/16 source blobs and 7/7 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, CLI test, ASAN/UBSAN/Valgrind, Windows VFS, or power-loss/fault harness was run.
