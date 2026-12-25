# H2-C SQLite 3.54.1 → 3.55.0 R43 Hash / Treeview / Walker / Numeric Conversion Review

Status: PRELIMINARY — focused static source and upstream test review; no SQLite build or testfixture execution.

## Scope
- Source: `src/hash.c`, `src/treeview.c`, `src/walker.c`, `src/util.c`.
- Test: `test/decimal.test`.
- 10 source/test snapshots (both versions), 5 unified diffs.
- Snapshot identities checked against the two-tag complete Git tree inventory.

## Findings

### P1 — floating-point parser exponent width and overflow handling
- `sqlite3Fp10Convert2()` widens decimal exponent input from int to i64; `sqlite3AtoF()` stores decimal exponent in i64 and parses exponent digits into u64.
- The exponent accumulation uses a high-bit feedback term and later masks to 48 bits before applying the sign, avoiding the previous narrow-int behavior for very long exponents.
- `sqlite3AtoF()` adds explicit Inf recognition and returns a status bitmask identifying a special value; comments now distinguish text that disqualifies an integer parse and special values.
- The binary-to-decimal conversion changes the internal precision request from 18 / iRound+1 to 18 / iRound+3 for the bounded precision path.
- OPEN: exhaustive parser fuzzing for exponent lengths 1..thousands, signs, leading zeros, decimal point/exponent combinations, INT64 exponent boundaries, overflow/underflow, Inf/NaN, trailing junk and negative zero. Compare exact result bits and status flags across 3.54.1/3.55.0 and verify all callers interpret the new special-value bit consistently.

### P1 — decimal extension NULL semantics and collation correctness
- `decimal.test` adds tests that decimal_add/sub/mul with NULL arguments return SQL NULL, not an OOM error; mixed NULL and numeric/text inputs are covered.
- `decimal_cmp()` and decimal collation tests cover leading zeros in integer portions after exponent application, zero with positive/negative exponents, negative ordering, equivalent decimal spellings, UNIQUE enforcement and ordered index scans.
- It verifies uniqueness rejects numerically equal but textually different values such as `1e28` and `0.000001E+34`, and that DELETE with a decimal-collated range leaves integrity_check OK.
- OPEN: run the decimal extension testfixture and test collation with indexes before/after REINDEX, mixed storage classes, very long exponent/leading-zero inputs, negative zero, infinities/NaN, malformed numeric text and OOM at each parse/compare allocation.

### P1 — OOM handling in decimal() and ieee754 zeroblob expansion
- New fault simulations inject OOM while decimal() expands zeroblob and converts REAL/BLOB IEEE754 values; expected behavior is a controlled SQL result/error rather than NULL-pointer dereference or wrong numeric output.
- A second fault simulation covers ieee754_from_blob(zeroblob(8)) and ieee754(zeroblob(8)).
- OPEN: run every OOM injection point on target builds with lookaside disabled, then repeat with lookaside enabled, different zeroblob sizes, short/oversized BLOBs, NULLs, malformed IEEE754 bit patterns and OOM during result construction.

### P2 — debug SQL reconstruction in treeview.c
- Adds `sqlite3ShowSelectAsSql()`, a debugger-only helper that reconstructs approximate SQL from a Select AST: expression precedence, resolved column aliases, joins/ON/USING, CTEs/materialization, windows, compound SELECT, ORDER BY/LIMIT, VALUES, functions and literals.
- Source comments explicitly state this is not an API, is absent from production builds, is not used by SQLite core, and may emit non-SQL placeholders for unknown/transformed AST nodes.
- main.c wires it into debug explain/test control output.
- OPEN: compile under SQLITE_DEBUG with OMIT_WINDOWFUNC/OMIT_SUBQUERY feature combinations; run AST reconstruction against parser corpus covering quoted identifiers, Unicode, nested scopes, generated expressions, window rewrites, VALUES co-routines, NATURAL/RIGHT/FULL joins and malformed/partially resolved nodes. Ensure sqlite3_str OOM is handled and debugger output never gets mistaken for executable canonical SQL.

### P2 — shared expression-walker abort callback
- `walker.c` adds `sqlite3SelectWalkFail()`, which sets `pWalker->eCode=0` and returns WRC_Abort. It is intended for expression walkers that need any encountered SELECT node to terminate traversal.
- OPEN: audit all call sites and ensure callers distinguish this deliberate zero result from normal no-match/continue semantics; test nested SELECT, EXISTS, scalar subquery and compound SELECT cases.

### P3 — hash.c whitespace-only change
- The only hash.c diff removes a trailing blank line; no executable code changed.

## Verification limits
- 10/10 source/test snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 5/5 unified diffs were generated; SHA-256, byte-count and line-count checks will be validated by the package builder.
- No SQLite TCL/C testfixture, C compilation, decimal extension test, parser fuzzing, sanitizer or debug build was run.
- No user database was opened or modified. No upstream SQLite source, platform production source, system configuration, PATH, ACL, service or deployment state was changed.

## Conclusion
R43 is PRELIMINARY / OPEN. Highest-priority validation is the widened exponent parser and decimal extension's NULL/collation/OOM behavior. The large treeview addition is explicitly debug-only, but needs feature-matrix compilation and AST corpus tests. No P0 confirmed in this limited review. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 10/10 source/test snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 5/5 unified diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive: 21 entries; 104,935 bytes; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 10/10 source blobs and 5/5 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, C compilation, decimal extension test, parser fuzzing, sanitizer or debug build was run.
