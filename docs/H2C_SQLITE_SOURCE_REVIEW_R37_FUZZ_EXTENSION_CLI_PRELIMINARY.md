# H2-C SQLite 3.54.1 → 3.55.0 R37 Fuzz Harness / Extension / CLI Test Review

Status: PRELIMINARY — static source/test review only; upstream testfixture and fuzz campaigns have not run.

## Scope
- `test/fuzz4.test`
- `test/fuzzcheck.c`
- `test/fuzzinvariants.c`
- `test/extension01.test`
- `test/symlink.test`
- `test/dotcmd01.sql`
- `test/import01.sql`
- `test/dump.sql` (added in 3.55.0)
- 16 version/path manifest records; 15 real snapshots and one added-file marker; 7 same-path unified diffs.
- A small Python arithmetic probe reproduces the 64-bit option-mask decoding expression from `fuzzcheck.c`.

## P1 FINDING — 64-bit fuzz optimization mask is assembled from the wrong byte offsets
In 3.55.0 `test/fuzzcheck.c`, the low 32-bit mask is assembled from `aDb[76..79]`. The high 32-bit mask is then assembled as:

```c
if( nDb>=83 ){
  dbOpt |= ((u64)aDb[80]<<56) + ((u64)aDb[77]<<48)
         + ((u64)aDb[78]<<40) + ((u64)aDb[79]<<32);
}
```

The documented header field is bytes 76..83. The high word should use bytes 80,81,82,83 at shifts 56,48,40,32, and the length guard must ensure byte 83 exists (`nDb>=84`). The current expression duplicates bytes 77..79 from the low word and ignores bytes 81..83.

The independent arithmetic probe with bytes `11 22 33 44 55 66 77 88` produced:
- low32: `0x11223344`
- current expression: `0x5522334411223344`
- expected 76..83: `0x5566778811223344`
- mismatch: true

This is a confirmed static arithmetic defect in the fuzz harness, not a confirmed defect in the SQLite library. It can cause high optimization-control bits encoded in fuzz inputs to be applied incorrectly, weakening or distorting optimizer differential/invariant coverage. Do not treat fuzzcheck results using these high bits as reliable until corrected and retested.

## Other source/test observations
1. `fuzzinvariants.c` widens optimizer flags to `sqlite3_uint64` and prints 64-bit masks. This matches the intended width, but depends on the corresponding input decoder being correct.
2. `fuzz4.test` now skips the case until local hour 02:00 because it depends on CURRENT_TIME; this avoids a time-dependent boundary but leaves a daily interval with no coverage.
3. `extension01.test` adds readfile() coverage for FIFO/pipe input where ftell() may return -1, `/proc/self/status` where reported size may be zero, and SQLITE_LIMIT_LENGTH overflow. FIFO tests are Unix-only.
4. `symlink.test` corrects journal/WAL sidecar names for linked database paths and cleans sidecars/directories between tests.
5. `dotcmd01.sql` adds extensive `.check` whitespace, substring-glob, whole-output-glob, negative-match, and `.open --deserialize` with omitted filename coverage.
6. `import01.sql` skips virtual-table-only import tests when vtab is unavailable and resets box mode before the TEMP-schema import.
7. New `dump.sql` tests `.dump --preserve-rowids` by checking emitted _rowid_ values.

## P1 OPEN
- Correct the `fuzzcheck.c` byte layout/length guard in a separate upstream fix and add boundary tests for nDb lengths 79, 80, 82, 83, 84; verify all eight bytes map to their exact bit positions. This review does not modify upstream SQLite files.
- Cross-check the 64-bit input layout against the intended dbsqlfuzz producer/consumer format; the in-tree test comment says the settings must remain in sync.
- Run the fuzzcheck/invariant harness with high optimization bits set individually and in combinations; verify toggled optimizer masks and differential query outcomes.
- Run extension readfile FIFO/proc and size-limit tests on Unix with the actual extension build; add Windows pipe/device coverage if supported.

## P2 OPEN
- `fuzz4.test` skips before 02:00 local time; consider making its time input deterministic rather than suppressing a test interval.
- `dotcmd01.sql` `.check` normalization and glob options need actual CLI output comparison on all supported shells/terminal encodings.
- `.open --deserialize` with no filename should be checked for clean error/usage semantics and no NULL fopen path.
- Symlink sidecar cleanup should be run on Windows and Unix VFS variants, including WAL, rollback journal, and batch-atomic-write modes.
- `.dump --preserve-rowids` should be tested for WITHOUT ROWID tables, shadow tables, generated columns, and conflicting explicit rowid aliases.

## Verification limits
- Snapshot and diff identity checks are to be completed by the R37 package builder.
- The arithmetic probe is a deterministic model of the source expression; no C compiler or fuzzcheck binary was available, and no SQLite fuzz campaign was run.
- No SQLite TCL/C testfixture, CLI test harness, extension build, ASAN/UBSAN/Valgrind, or fuzz corpus run was performed.
- No production code, user database, runtime data, system configuration, ACL, PATH, service, or deployment was modified.
- Platform test results do not substitute for SQLite's upstream fuzz/CLI/extension tests.

## Conclusion
R37 remains PRELIMINARY / OPEN with one confirmed P1 static defect in the 3.55.0 fuzz harness option decoder. No P0 confirmed in this limited review. SQLite 3.55.0 remains a candidate only; H2-C overall remains FAIL / OPEN.


## Verification results (2026-12-20)
- Source manifest: 16 records; 15 real snapshots passed canonical Git blob SHA-1 and byte-count checks; the remaining record correctly marks `test/dump.sql` as added in 3.55.0.
- Diff manifest: 7/7 SHA-256, byte-count, and line-count checks passed.
- Checkpoint archive: 29 entries; ZIP CRC/full reads, duplicate/unsafe path, and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 15/15 source blobs and 7/7 diffs revalidated from the extracted archive.
- `probe_r37_dbopt.py` ran under Python 3.12 and deterministically confirmed the source expression differs from the intended bytes-76..83 64-bit mask.
- No platform compileall/unittest was rerun for this test-source-only batch; no SQLite C compile, TCL/C testfixture, CLI test, extension build, or fuzz campaign ran.
