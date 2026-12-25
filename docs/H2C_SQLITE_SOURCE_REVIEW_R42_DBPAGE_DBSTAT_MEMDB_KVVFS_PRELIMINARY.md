# H2-C SQLite 3.54.1 → 3.55.0 R42 DBPAGE / DBSTAT / MEMDB / KVVFS Source Review

Status: PRELIMINARY — focused static source review only; no SQLite build or testfixture execution.

## Scope
- `src/dbpage.c`
- `src/dbstat.c`
- `src/memdb.c`
- `src/os_kv.c`
- 8 source snapshots (two versions per path), 4 unified diffs.
- No new upstream test snapshots were added in this source-only batch. Existing dbpagefault coverage was already reviewed in R36 and is not duplicated here.

## Findings

### P1 — dbpage schema constraint pushdown must honor collation
- The DBPAGE virtual-table planner now uses the schema equality constraint only when its collation is BINARY or NOCASE, because schema names are matched case-insensitively. Other collations are left for SQLite to evaluate rather than being incorrectly pushed into the virtual table.
- The rowid/page argument is now accepted only when `sqlite3_value_numeric_type()` yields SQLITE_INTEGER; other numeric classes become an invalid page request rather than being silently truncated through sqlite3_value_int64().
- OPEN: run DBPAGE query matrices for BINARY/NOCASE/RTRIM/custom collations, mixed-case schema names, integer/text-numeric/REAL/blob/NULL page arguments, and constraints combined with ORDER BY/LIMIT. Verify planner estimates and result filtering are equivalent with pushdown enabled/disabled.

### P1 — DBSTAT schema identity must survive DETACH renumbering
- StatTable now stores the selected schema name rather than a numeric database index. A DETACH can renumber attached schemas; retaining the name avoids later reading a different database through a stale index.
- On cursor filter, DBSTAT resolves the current schema index by the stored name. If the schema has been detached, it returns an explicit “no such database” error rather than silently switching to main or another attached database.
- DBSTAT schema pushdown is limited to BINARY/NOCASE collation; name pushdown is limited to BINARY, avoiding incorrect virtual-table filtering under incompatible collations.
- The schema name is copied into storage allocated with the StatTable object; OOM is propagated.
- OPEN: create DBSTAT cursor, detach/re-attach databases in different orders, reuse cursor, and verify stable schema identity; include case variants, schema name reuse, DETACH failure due active statements, OOM during allocation, and collation differential plans.

### P1 — DBSTAT free-byte accounting for 64KiB pages
- Page header free-byte count 0 is now interpreted as 65536 before subtracting header and cell-pointer overhead. This handles the special 64KiB page representation rather than reporting an underflowed/incorrect unused-byte count.
- OPEN: 64KiB page tests across leaf/interior/index/overflow/freelist pages, fragmented freeblocks, reserved bytes, empty pages, malformed headers, and both auto-vacuum modes. Confirm unused + payload + header + pointer + reserved accounting never exceeds page size.

### P1 — MEMDB serialization must not silently turn I/O errors into zero pages
- `sqlite3_serialize()` still zero-fills the pending-byte page, which is intentionally unused by SQLite.
- For any other pager page read failure, the new code frees the output buffer, sets the result to NULL and resets page count rather than fabricating a zero-filled page and returning a seemingly valid serialized database.
- The public comment now explicitly says NULL is returned on OOM or I/O error.
- API armor additionally rejects `szBuf < szDb` in sqlite3_deserialize(), preventing an undersized backing allocation from being advertised as a larger database.
- OPEN: inject IOERR/NOMEM at every page read, pending-byte page boundaries, sparse memory databases, zero-page/large-page databases, FREEONCLOSE/RESIZEABLE combinations, and deserialize size mismatch under API armor. Confirm output pointer/size ownership and cleanup for all failures.

### P1 — KVVFS journal format and hot-journal lifecycle changes
- Journal size prefix separator changes from space to colon. The decoder deliberately rejects the pre-3.55 JS format because 3.53.x/3.54.x JS builds did not delete committed journals and did not recover hot journals; legacy-format records are treated as malformed/empty.
- New `kvvfsLoadJrnl()` loads an existing journal record for newly opened journal handles. Missing/malformed records are treated as empty; allocation failure returns SQLITE_NOMEM.
- xRead and xFileSize now load the journal before reporting size/content. Short reads zero-fill the requested tail and return SQLITE_IOERR_SHORT_READ.
- xSync no longer deletes an existing journal record when the current handle has not written a journal; this preserves a hot journal that must be rolled back.
- On DB writes that extend the file, the new size is recorded immediately, not only at commit, so rollback of a hot journal knows about newly created page records and can delete them.
- Truncate attempts to read page size from the DB header when no page size has yet been learned, then deletes page records beyond the new file size.
- Base-26 decode now guards multiplier growth and decode length to prevent integer overflow/oversized journal allocation; negative decode lengths are normalized to zero for short-read behavior.
- OPEN (high priority): cross-version migration/recovery proof for legacy space-separated journal records. Because the new decoder intentionally ignores the old format, test a database produced by old JS builds with clean commit, interrupted transaction, stale journal, partially written page records, and restart under 3.55.0. Establish that ignoring the legacy record cannot expose partially committed data or lose required rollback.
- OPEN: fault-inject every xRcrdRead/xRcrdWrite boundary, especially DB page record write succeeding while immediate file-size record update fails; verify recovery, page-count consistency and deletion of orphan pages. Test malformed base-26 prefixes, maximum 0x0fffffff boundary, overflow, truncated encoded payload, empty/missing records, allocation failure, short read, repeated xSync, truncate before first page read/write, and concurrent/reopened handles.

### P2 — KVVFS decoder and offset arithmetic boundaries
- The base-26 decoder checks both accumulated length and multiplier against output capacity before multiplication, and validates decoded length before accepting a journal.
- OPEN: fuzz prefix lengths and values near unsigned-int wrap; validate iOfst+iAmt arithmetic for negative/near-INT64_MAX offsets and short-read zero fill; ensure malformed records cannot cause large allocation or out-of-range memory access.

## Verification limits
- 8/8 source snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 4/4 unified diffs were generated; SHA-256, byte-count and line-count checks will be validated by the package builder.
- No SQLite TCL/C testfixture, C compilation, KVVFS JS runtime, storage-provider fault injection, sanitizer, or cross-version migration test was run.
- No user database was opened or modified. No upstream SQLite source, platform production source, system configuration, PATH, ACL, service or deployment state was changed.

## Conclusion
R42 is PRELIMINARY / OPEN. The highest-risk area is KVVFS journal lifecycle and the deliberate rejection of legacy journal encoding; it needs cross-version crash/recovery testing before any compatibility claim. DBSTAT schema identity and MEMDB serialization error propagation are also important correctness/security changes. No P0 confirmed in this limited source review. H2-C remains FAIL / OPEN; SQLite 3.55.0 remains a candidate only.


## Verification results (2026-12-20)
- 8/8 source snapshots passed canonical Git blob SHA-1 and byte-count checks.
- 4/4 unified diffs passed SHA-256, byte-count and line-count checks.
- Checkpoint archive: 18 entries; 75,290 bytes; ZIP CRC/full reads, duplicate/unsafe path and sensitive/runtime-file scans passed.
- Independent TEMP extraction: PASS; 8/8 source blobs and 4/4 diffs revalidated from the extracted archive.
- No SQLite TCL/C testfixture, C compilation, KVVFS JS runtime, storage-provider fault injection, sanitizer, or cross-version migration test was run.
