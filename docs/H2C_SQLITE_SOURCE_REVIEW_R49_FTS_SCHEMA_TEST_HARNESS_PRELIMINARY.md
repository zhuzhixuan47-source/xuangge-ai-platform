# H2-C SQLite 3.54.1 → 3.55.0 R49 FTS / Generated Columns / Schema / CLI Harness Review

Status: PRELIMINARY / OPEN. Static source-test review only; no SQLite testfixture or CLI execution.

## Scope and identity
20 changed test/fixture paths, each snapshotted from both exact inventory commits:
- test/dblwidth-a.sql
- test/fts3aa.test
- test/fts3matchinfo.test
- test/fts4docid.test
- test/fts4merge2.test
- test/fts4onepass.test
- test/gencol1.test
- test/hook.test
- test/imposter1.sql
- test/merge1.test
- test/modeA.sql
- test/permutations.test
- test/schema.test
- test/schema2.test
- test/selectE.test
- test/speedtest.tcl
- test/speedtest1.c
- test/stat.test
- test/tkt3922.test
- test/vt100-a.sql

Git mirror commits:
- 3.54.1: 57520227c95396ce39ba6ecaac8d475b78dd3964
- 3.55.0: 65ceee7c97b1ec3db2c2e76a78f3c254abc1d473

40 snapshots downloaded and verified against canonical Git blob SHA-1 and byte length. 20 unified diffs generated.

## Findings

### P1 — FTS4 live MATCH cursor under concurrent same-connection writes
`fts4onepass.test` adds a cursor-while-writing helper. During an active MATCH scan, deleting a not-yet-visited row through the FTS virtual table must not turn a legitimate concurrent mutation into SQLITE_CORRUPT_VTAB; the missing content row is represented with NULL user columns, and auxiliary snippet/offsets/matchinfo calls remain safe. UPDATE can change a row so it no longer matches, and stale position lists must not cause invalid reads. A direct DELETE against the shadow %_content table bypassing xUpdate must still be reported as corruption.
Risk: stale FTS doclists/position lists and cursor snapshots may be dereferenced after virtual-table writes; incorrect broad tolerance could also hide actual shadow-table corruption.
OPEN: run FTS3/4 content, contentless, external-content, prefix, order-by-desc, OR phrase, snippet/offsets/matchinfo combinations; delete/update rows before/after cursor position; multiple cursors, savepoints, rollback, nested triggers, OOM and malformed shadow tables. ASAN/UBSAN/DEBUG with may_be_corrupt both enabled and disabled. Verify only legitimate xUpdate mutations receive NULL-row treatment.

### P1 — FTS4 incremental merge OOM must not overwrite an existing segment
`fts4merge2.test` constructs segments (0,0), (0,1), and (1,0), with the latter holding 16 of 18 documents. Fault injection during output-index selection for incremental merge must not allow the merge to overwrite the existing segment; all 18 documents must remain searchable and integrity-check must pass.
Risk: merge target allocation/selection failure can corrupt existing segment metadata or destroy documents if output publication happens before all prerequisites succeed.
OPEN: fault each allocation point, segment-count boundaries, merge=1,2 / 2,2 and full merge, rollback/reopen, WAL and rollback journal, disk-full/I/O error, malformed segment directory, ASAN/UBSAN and randomized document counts. Verify atomic publication and old-segment preservation.

### P1 — FTS3 matchinfo global-statistics restart invalidates cached OR docid
`fts3matchinfo.test` combines OR phrase queries with snippet()/offsets() and then matchinfo() global statistics. Gathering global stats restarts the expression; cached docid/phrase-position state must be cleared so sqlite3Fts3DoclistNext does not assert or use stale state.
OPEN: FTS3/4, OR phrase count and order, snippet/offsets before/after matchinfo, multiple rows, rowid gaps, descending scans, savepoint mutation, may_be_corrupt toggles, DEBUG/ASAN/UBSAN.

### P1 — FTS3/4 rowid/docid aliases and conflict semantics
`fts4docid.test` adds a broad matrix for FTS3 and FTS4 INSERT/REPLACE/UPDATE using rowid, docid, oid, both aliases, NULL and conflicting non-NULL values. It verifies integrity-check and searchable rows after each operation. For contentless/external-content FTS4, when both rowid and docid are specified with differing values, docid is used.
Risk: virtual table xUpdate mapping may disagree with SQLite rowid alias rules, causing silent row identity changes, duplicate-key handling errors or index/content divergence.
OPEN: run rowid/docid/oid permutations with NULL, integer, REAL/text coercion, negative/min/max rowid, conflict algorithms, triggers, contentless/external-content tables, UPDATE FROM/RETURNING, transaction rollback and integrity-check. Confirm FTS3 and FTS4 module behavior remains intentionally aligned where documented.

### P1 — Generated-column affinity and index-read correctness
`gencol1.test` adds:
- Virtual generated REAL column indexed and read both NOT INDEXED and INDEXED BY; value and typeof must remain REAL.
- Aggregate expressions over base-column expression `a+0` where a virtual generated TEXT column `g` has a different affinity. max/min/group_concat(typeof()) must return the same results through NOT INDEXED and a composite index on (b,g); planner must not incorrectly read the generated-column index entry as the aggregate argument.
The file also re-scopes test names using testprefix and updates a pragma_table_xinfo expected value to reflect the parsed type string for a deliberately unusual column declaration.
Risk: generated-column affinity/OP_RealAffinity and covering-index substitutions can change SQL-visible storage class or feed an aggregate a value with the wrong affinity.
OPEN: virtual/stored, REAL/INTEGER/TEXT/NUMERIC affinity, expression and partial indexes, aggregate FILTER/DISTINCT, min/max/group_concat/sum/avg, LEFT/RIGHT JOIN NULL extension, generated columns in USING, STRICT/ANY, REINDEX/VACUUM, malformed schema and integrity_check. Compare indexed/NOT INDEXED values, typeof(), EXPLAIN bytecode and raw serial types.

### P1 — Compound SELECT balanced merge must use whole-compound collation for duplicate elimination
`merge1.test` adds multi-way UNION/EXCEPT/INTERSECT compounds with balanced merge enabled/disabled and mixed BINARY/NOCASE/RTRIM collations. Smaller merge sub-compounds must deduplicate according to the collation of the whole compound, not the local SELECT arm's collation. UNION ALL rightmost operators and ORDER BY variants are included.
`selectE.test` adds EXCEPT/INTERSECT/UNION compounds with ORDER BY COLLATE NOCASE through direct query, CTE, MATERIALIZED CTE and views; mixed numeric/grouped/distinct branches ensure collation is attached to the compound result correctly.
Risk: balanced merge tree construction can change duplicate elimination or sort comparison semantics depending on tree shape and local arm collations.
OPEN: 3+ arms, nested parentheses, all operator combinations, left/right association, BINARY/NOCASE/RTRIM/custom collations, NULLs, mixed storage classes, ORDER BY ordinal/alias/expression, LIMIT/OFFSET, MATERIALIZED/NOT MATERIALIZED, views, optimizer toggles and VDBE comparison flags. Compare balanced merge on/off result multisets and deterministic explicit order.

### P1 — CLI QRF output width, limits, quoting and dump fidelity
`modeA.sql` expands shell regression coverage:
- Double-width and multibyte title width, wrap=1 and line/column mode narrow screen width; prevents infinite loops and lost characters.
- --titlelimit/--linelimit are stored in 16-bit fields; values 65537, 65540, 32769, 4294967297 and --limits tuple must not wrap into small/negative values.
- Control characters rendered as Control Pictures or ASCII escape forms, width counted as one display column, no incorrect wrapping.
- HTML mode NULL rendering, --null/.nullvalue, HTML escaping, reset-to-default after mode switch.
- .dump must ignore .mode's float/integer/textjsonb formatting and preserve round-trippable exact SQL values; .mode insert preserves full double precision.
- Relaxed quoting must quote text resembling .5, signed decimal forms and hex integer literals; avoid output ambiguity between text and numeric literals.
- --quote mode keywords csv/html/tcl/json, BLOB quoting in JSON/INSERT, CSV/TABS BLOB serialization, blob-quote and border error messages, jatom output, and special floating values.
Risk: integer narrowing/wrap in QRF spec fields can cause incorrect limits or non-termination; Unicode display-width and control-character accounting can corrupt output or hang; dump/insert formatting drift can make backups non-round-trippable or silently alter values; relaxed quoting ambiguity can turn text into numeric literals on re-import.
OPEN: run full CLI test script on Windows and POSIX, UTF-8/UTF-16 console and redirected output, widths 0/1/2, huge values around UINT16/UINT32/INT32 boundaries, negative/overflow inputs, combining marks, emoji, CJK, malformed UTF-8, ANSI/VT100, NUL/control chars, HTML escaping, NULL text collision, BLOBs, JSON/JSONB, Inf/NaN/subnormal/negative zero, .dump restore round-trip and exact REAL bitwise comparison. Test every output mode with --escape and quoting options.

### P2 — FTS3 virtual-table DDL and savepoint rollback
`fts3aa.test` creates an FTS3 virtual table and inserts rows inside a savepoint, rolls back to it, then commits the surrounding transaction; the unrelated table insert must survive. This covers virtual-table schema/transaction rollback interaction.
OPEN: nested savepoints, create/drop virtual table, shadow table cleanup, rollback/reopen, WAL/rollback journal, attached DB and fault injection.

### P2 — Preupdate hook values for transfer-optimized INSERT SELECT after ALTER ADD COLUMN
`hook.test` alters a source table to add a column, creates a destination with defaults, then INSERT SELECT uses the transfer optimization. sqlite3_preupdate_new() must report the synthesized source default values correctly, including WITHOUT ROWID tables. The xferopt counter confirms the optimized path is used.
OPEN: multiple added columns, constant/NULL/quoted defaults, generated columns, source rows created before/after ALTER, WITHOUT ROWID, triggers, FK, hook recursion, conflict handling and rollback. Compare hook values with row values from a non-optimized copy.

### P2 — 64 KiB page-size dbstat unused-byte accounting
`stat.test` creates a 65536-byte page and asserts dbstat unused bytes exceed 65000 and pgsize is 65536.
OPEN: 32/64 KiB page sizes, empty/root/interior/overflow pages, auto-vacuum, WITHOUT ROWID, reserved bytes, dbstat virtual table and integer-width boundaries.

### P2 — INT64_MIN INTEGER versus REAL equality
`tkt3922.test` adds a boundary case storing -9223372036854775808 as INTEGER and comparing to its floating-point literal. It expects typeof(b) integer and equality true, including a WHERE clause combined with typeof().
Risk: integer/REAL comparison boundary rounding may produce false negatives or inconsistent planner/index results.
OPEN: INT64_MIN/MAX and neighboring integers, +/-2^53, indexed and unindexed predicates, BETWEEN/IN/CASE, sorters, generated columns, STRICT and 32/64-bit builds. Compare against exact decimal/rational oracle.

### P2 — Schema test isolation
`schema.test` and `schema2.test` now delete stale test2.db before ATTACH invalidation tests, preventing residue from earlier scripts from changing results.
OPEN: run tests in randomized order, interrupted prior run, readonly directory, WAL/SHM/journal sidecars, attached schema and cleanup failure. Ensure forcedelete is test-harness-only and cannot target user data.

### P2 — CLI script isolation and display fixtures
`dblwidth-a.sql`, `imposter1.sql`, and `vt100-a.sql` now explicitly open :memory: before setting modes/testcases. This prevents inherited shell state or an unexpected prior database from contaminating fixtures. Verify .imposter and VT100 behavior remains isolated.
OPEN: run from arbitrary cwd, with an existing DB pre-opened, shell config files, output redirection, multiple scripts in one shell, and failure between scripts.

### P2 — Tcl test selection wildcard exclusion
`permutations.test` changes exclusion matching to iterate current test names and compare the basename with Tcl string match. This avoids assumptions about one-level paths and allows wildcard matching against nested paths.
OPEN: filenames with multiple directory levels, wildcard metacharacters, duplicate basenames, case-sensitive paths, slash/backslash, absolute-like patterns, empty patterns and include/exclude precedence. Ensure exclusions cannot unintentionally suppress unrelated suites.

### P2 — Speedtest journal mode option and OR-index benchmark
`speedtest.tcl` adds --journal MODE parsing and passes it through to the C benchmark.
`speedtest1.c` adds an orindex testset, builds controlled sqlite_stat1 estimates and compares result counts from optimized OR-index query with NOT INDEXED. It is included in mix1.
Risk: benchmark setup can produce invalid comparisons if query counts are zero or if journal option parsing mishandles missing/invalid values. Benchmark data is not a correctness test suite.
OPEN: option missing value, repeated --journal, invalid modes, quoting, dryrun, default WAL and mode-specific timing. Run benchmark with deterministic seed/data, compare result counts and query plans; record runtime distributions without treating performance as a correctness guarantee.

## Verification
- 20/20 changed paths had both 3.54.1 and 3.55.0 snapshots.
- 40/40 canonical Git blob SHA-1 and byte-count checks passed.
- 20/20 unified diffs generated with SHA-256, byte-count and line-count manifests.
- The previous inventory comparison had 20 paths not matched in R9–R48 audit artifacts; R49 covers all 20. The matching process is a path-presence check, not proof that all prior tests were substantively reviewed.
- No SQLite TCL/C testfixture, CLI test, DEBUG build, sanitizer, faultsim campaign, benchmark, planner execution, VDBE comparison or cross-platform run was performed.
- No SQLite upstream source, platform production source, user database, system configuration, PATH, ACL, service or deployment state was modified.

## Conclusion
R49 is PRELIMINARY / OPEN. Highest-risk subjects are FTS4 live cursor mutation and incremental merge OOM, FTS3 matchinfo cached-state invalidation, generated-column affinity through index/aggregate paths, compound SELECT collation across balanced merge trees, and CLI QRF integer-width/Unicode/dump round-trip correctness. Test additions are regression evidence only and do not prove implementation behavior. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 20/20 changed test/fixture paths had both 3.54.1 and 3.55.0 snapshots.
- 40/40 canonical Git blob SHA-1 and byte-count checks passed.
- 20/20 unified diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive was independently extracted and rechecked: 66 entries; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed; 40/40 source blobs and 20/20 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, CLI test, DEBUG build, sanitizer, faultsim campaign, benchmark, planner execution, VDBE comparison or cross-platform run was performed.
