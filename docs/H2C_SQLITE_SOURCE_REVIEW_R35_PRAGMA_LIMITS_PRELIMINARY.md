# H2-C SQLite 3.54.1 → 3.55.0 R35 PRAGMA / Limits / Public API Review

Status: PRELIMINARY — static source/test review only; upstream SQLite tests have not run.

## Scope
- `src/pragma.c`, `src/sqliteLimit.h`, `src/sqlite.h.in`.
- `test/pragma6.test`, `test/pragmafault.test`, `test/sqllimits1.test`, `test/trustschema1.test`.
- 14 version/path manifest records, 14 real snapshots, 7 same-path unified diffs.

## Static review findings

### PRAGMA implementation
1. Changing `PRAGMA temp_store` is now rejected while the TEMP database is participating in an online backup, before closing/replacing the TEMP B-tree and resetting schemas.
2. `PRAGMA integrity_check` now counts partial-index qualifying rows while scanning table rows, then compares those counts with the corresponding partial-index entry counts to detect surplus entries as well as missing entries.
3. `integrityCheckResultRow()` can reload a selected table column after emitting a result row. This refreshes the VDBE cursor column cache that OP_ResultRow invalidates, so later datatype checks do not consume stale cached values.
4. The integrity-check path now forces a valid stored-column fetch for rowid tables using `nNVCol`; WITHOUT ROWID primary-key ordering checks are no longer skipped by quick-check-specific branching.
5. PRAGMA virtual-table argument rendering preserves numeric INTEGER/FLOAT values as SQL numeric literals and quotes non-numeric text/blob arguments. Hidden-column output indexing is corrected when the pragma has a result argument.
6. Integrity-check OOM while fetching overflow pages is expected to propagate as SQLITE_NOMEM rather than being misreported as database corruption.

### Limits and public API contract
1. `SQLITE_MAX_CTES` defaults to 50,000 and backs the new `SQLITE_LIMIT_CTES` limit. The limit is intended to constrain cursor/resource growth from hostile nested CTE joins; setting it to zero disables the restriction.
2. Public API adds internal-only `SQLITE_MOVED` result code 29 and `SQLITE_DBCONFIG_VDBE_TRACE` 1024. `SQLITE_DBCONFIG_FP_DIGITS` remains numerically defined but is documented as a no-op in 3.55.0; a test-control remains for internal tests.
3. Parser-depth documentation now states that the parser always has at least 50 stack entries, so smaller configured limits behave as 50.
4. Custom allocator documentation clarifies xRoundup requirements, zero-size behavior, and that xMalloc itself must reject oversized requests when memory statistics are disabled. `sqlite3_sleep()` is capped at 2,147,483 ms.
5. VFS documentation tightens xDelete return-code and syncDir durability requirements and clarifies that unregistering a VFS does not release the VFS object while open connections still reference it.
6. API documentation corrects the bind destructor parameter position, FLOAT-to-BLOB conversion description, accepted text encoding contract, and sqlite3_serialize allocation/I/O error note.

### Test changes
- `pragmafault.test` injects OOM while integrity_check reads an overflow page and expects successful faultsim classification as OOM rather than false corruption.
- `sqllimits1.test` adds a 500,000-term USING-clause case to verify expression-depth rejection before a deep expression walk can overflow the stack.
- `trustschema1.test` checks a function registered after schema load: DIRECTONLY and non-INNOCUOUS functions are blocked in index expressions, while INNOCUOUS is allowed with trusted_schema=OFF.
- `pragma6.test` disables cell_size_check before its integrity_check/quick_check probe after the preceding corruption setup.

## P1 OPEN
- Partial-index integrity_check needs a direct corruption matrix for missing entries, surplus entries, multiple partial indexes, expressions, generated columns, WITHOUT ROWID, and quick_check differences. The current R35 changed tests do not directly exercise the new count registers.
- TEMP-store change during active backup needs a concurrent online-backup regression covering backup start, active copy, completion, cancellation, and TEMP DB reopen behavior.
- PRAGMA virtual-table numeric argument rendering needs values of INTEGER/FLOAT/TEXT/BLOB/NULL, negative/scientific values, embedded quotes/NULs, and hidden-column mapping tests to confirm SQL construction and returned argument columns remain aligned.
- CTE limit needs target-version tests for default 50,000, explicit lower values, zero-disable behavior, nested CTE cursor growth, and interactions with view expansion. Existing R3 static review noted the expansion guard, but official testfixture evidence is still absent.
- FP_DIGITS no-op and VDBE_TRACE config behavior need direct API tests, including non-SQLITE_DEBUG builds and ensuring no stale index behavior can be re-enabled through the public config API.
- OOM during integrity_check should be exercised at every overflow-page fetch and message allocation boundary, including SQLITE_IOERR_NOMEM propagation.

## P2 OPEN
- Parser-depth limits below 50 should be tested to prove the documented floor and avoid disagreement between API contract and parser implementation.
- xDelete syncDir behavior and accepted result-code contract should be checked against representative VFS implementations, including Windows and Unix delete/sync failure paths.
- sqlite3_sleep cap needs boundary tests at 2,147,483 and 2,147,484 ms, including negative values and platform VFS sleep behavior.
- VFS unregister lifetime documentation should be cross-checked against open database, prepared statement, and close ordering.
- sqlite3_serialize I/O-error behavior and bind destructor fifth-parameter documentation should be checked against generated headers and API reference output.

## Verification limits
- Snapshot and diff identity checks are to be completed by the R35 package builder; no final archive hash is claimed in this preliminary report.
- Windows host lacks Git, Tcl/testfixture, POSIX shell, Chromium, althttpd, Emscripten, and Binaryen tools on PATH.
- No SQLite C build, TCL/C testfixture, ASAN/UBSAN/Valgrind, or PRAGMA-specific fault harness was run.
- No production code, runtime/user database, system configuration, service, ACL, or PATH was modified. No server, deployment, or transaction was started.
- Platform compileall/unittest results validate only the 轩哥 platform and do not substitute for SQLite upstream tests.

## Conclusion
R35 remains PRELIMINARY / OPEN. No P0 confirmed in this limited static review. P1/P2 items remain open pending target-version build and official testfixture evidence. SQLite 3.55.0 remains a candidate only; H2-C overall remains FAIL / OPEN.
