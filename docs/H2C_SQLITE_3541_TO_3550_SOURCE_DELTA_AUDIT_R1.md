# H2-C SQLite 3.54.1 → 3.55.0 Source Delta Audit r1

Date: 2026-12-20
Status: READ-ONLY SOURCE REVIEW; 3.55.0 remains PROVISIONAL / NOT PINNED.

## 1. Compared identities and method

- Base tag: `version-3.54.1`, Git mirror commit `57520227c95396ce39ba6ecaac8d475b78dd3964`, official Fossil origin `555e07ef33f69a0957d24d8e555b702464a131d6f1607f4c3c1e4551e8e6ca76`.
- Candidate tag: `version-3.55.0` / release, Git mirror commit `65ceee7c97b1ec3db2c2e76a78f3c254abc1d473`, official Fossil source ID `c63252be05c68d554991a6c822b67595ea358916c16f2c27d1c611000e56a985`.
- GitHub compare reports 974 commits ahead and exposes at most 300 file entries in the response. The visible compare set includes 64 `src/` files and 43 `test/` files. This is a large release delta, not a single patch. Do not treat the capped file list as a complete inventory.
- Exact fetched file blob SHA comparison:
  - `src/os_win.c`: identical blob `8c6b258094b1b0c72648f01e55fcdeea9f62fe36`.
  - `tool/mksqlite3h.tcl`: identical blob `8ba00ab4c71e0a080c783f37f65bede3e0ef4bbc`.
  - `src/wal.c`: changed (`77161f3df91ff37fe5174a64c3e5c9062707bba7` → `9ede17c6c79268e70ea9685883ba4d5333a7375b`).
  - `src/sqlite.h.in`: changed (`38432a75b0c842b9e03e9fb4d939e1067f274950` → `4411cc1d0f6caeaa666797deeb38948a692ed6fc`).
  - `src/sqliteLimit.h`: changed (`ff67a3df1e7219f4e515b366e2db9258c723ad53` → `6a1e48b8358cfce6127df3528a5bb5f68cedd6d4`).
  - `Makefile.msc`: changed (`4e4dca400e56666a9a19a6c1715a7e279fff7a9c` → `88b067d6531a5db4f932f081d3c0838d62b733ee`).
  - `VERSION` and `manifest.uuid` changed as expected.

## 2. Windows VFS and WAL contract

### `src/os_win.c`

- Exact Git blob SHA is identical across both tags. This means upstream's Windows VFS implementation itself has no source delta between these two tags.
- This does NOT validate the project's custom VFS, handle-relative path strategy, partial-range `UnlockFileEx`, or cross-process lock behavior. The project's r6 Native proof gate remains mandatory.

### `src/wal.c`

The file changes and requires review before pinning:

1. `walWriteOneFrame()` changes the ordinary WAL frame write order. Outside the sync-boundary special case, it writes page data first and the frame header last. If a frame crosses the sync point, it preserves the order needed to write/sync the portion before the boundary before later bytes. Upstream comments explain this is intended to avoid relying on checksums to detect stale pages after a process exit; checksums still protect the power-loss/system-crash case. The custom VFS must preserve SQLite's exact `xWrite`/`xSync` ordering and durability semantics. Add fault injection around partial writes, sync boundaries, process termination and simulated power-loss recovery.
2. Read-only WAL-index recovery changes: when a read-only connection obtains the shared WRITE lock after an initial bad header read, 3.55.0 retries the header under that lock before deciding that recovery is required. In another read-only branch, if no usable read-mark slot exists, it uses a WAL shared-memory barrier and compares the header snapshot; it returns `SQLITE_READONLY_CANTINIT` only when the header is unchanged, otherwise retries. The custom VFS `xShmBarrier`, lock ordering and mapped-memory visibility are therefore security/correctness-critical, not optional stubs.
3. WAL frame checksum initialization and sync-boundary write code also changed. These areas need full release-source review and regression tests; this memo does not claim every `wal.c` hunk has been exhaustively audited.
4. The eight-lock-slot assertions and `WALINDEX_LOCK_OFFSET==120` remain in the reviewed source. The 3.55.0 `wal.c` explicitly asserts `SQLITE_SHM_NLOCK==8` and slot offsets 120..127. This is consistent with the project's r4/r5 contract; still re-verify against the exact final pinned source.

## 3. Public API and security-limit changes

### `src/sqlite.h.in` / `src/sqliteLimit.h`

- New `SQLITE_LIMIT_CTES` constant is 15. `SQLITE_MAX_CTES` defaults to 50,000. It limits approximate CTE cursor usage to reduce resource exhaustion from hostile nested CTE joins. This is a useful hardening control. The platform should set an explicit lower application limit appropriate to its SQL workloads rather than relying on the library maximum.
- `SQLITE_DBCONFIG_FP_DIGITS` is now a no-op as of 3.55.0. SQLite states that changing the setting can create stale indexes; the setting was removed for ordinary application use, with a test-only control remaining. The platform must not depend on this option and should test that configuration attempts cannot change FP conversion semantics.
- `SQLITE_DBCONFIG_VDBE_TRACE` was added, but is available only in `SQLITE_DEBUG` builds. It is not a production feature and must not be used as an observability dependency.
- `SQLITE_LIMIT_EXPR_DEPTH` now also counts nested subqueries and generated-column chains. This can cause formerly accepted complex SQL to hit the configured depth cap; test application-generated SQL and choose explicit limits.

## 4. Runtime, I/O and integrity behavior changes from 3.55.0 release notes

- `SQLITE_MAX_MMAP_SIZE` ceiling rises to 64 GiB on 64-bit builds. `SQLITE_DEFAULT_MMAP_SIZE` remains zero by default, so this is a larger permitted ceiling, not an automatic 64 GiB mapping. For this custom VFS, keep `xFetch/xUnfetch` unadvertised under `sqlite3_io_methods.iVersion=2` and explicitly consider compiling with `SQLITE_MAX_MMAP_SIZE=0` to remove accidental mmap enablement as a capability.
- `sqlite3_serialize()` returns NULL if an I/O error occurs while reading a file-backed database. Callers must check the return value and distinguish a legitimate empty/zero-size case from I/O failure according to the API contract; never treat NULL as a successful snapshot.
- `PRAGMA integrity_check` detects surplus entries in partial indexes; `PRAGMA quick_check` detects out-of-order PRIMARY KEY entries in WITHOUT ROWID tables. Include both in recovery/integrity validation.
- Defensive mode blocks `CREATE INDEX` on shadow tables.
- DDL is blocked when another statement on the same connection is part-way through writing the target table, and while prepare is running reentrantly on the same connection (including virtual-table callbacks). Add compatibility tests if platform code uses reentrant SQLite callbacks or schema mutation.
- 3.55.0 release also tightens FTS5 secure-delete option handling on contentless-delete tables, changes JSON handling for large integer literals, and updates ALTER TABLE RENAME handling for USING/NATURAL JOIN. These are not currently central to the Guardian ledger but remain part of the full release regression inventory.

## 5. Windows build-system changes

- `Makefile.msc` changes include a `tuning-verify` target wired into `srctree-check` / `releasetest`, which checks `Tuning(D,ID)` macros against `sqlite3Tuning[]` in `src/global.c`.
- The build target lists for tool ZIPs no longer include removed `dbdump.c`/`vtshim.c` tools; these removals are explicitly noted in 3.55.0 release notes. The `mksqlite3h.tcl` generator is byte-for-byte identical between the two tags.
- SQLite source README says MSVC + `nmake /f Makefile.msc` is supported; TCL is not required to build the core deliverables but TCL 8.6+ is required for many generated-source/test targets. The current Windows host has neither MSVC/NMake nor TCL; no installation was performed.

## 6. Version assessment

- 3.54.1 is a patch release with a 32-bit heap-buffer-overflow fix explicitly stated not to affect 64-bit builds, plus other user-reported fixes. It already requires Windows Vista or later and uses SRW locks for non-recursive mutexes; Windows 11 is within that stated OS floor.
- 3.55.0 contains meaningful hardening (`SQLITE_LIMIT_CTES`, expanded expression-depth accounting, stricter defensive/DDL behavior, index integrity checks) and a correctness-oriented WAL write-order change. These are positive for the Guardian threat model, provided the custom VFS implements the I/O/locking/barrier contracts correctly.
- 3.55.0 also changes public configuration behavior (`FP_DIGITS` becomes no-op) and raises the 64-bit mmap ceiling. The latter is not enabled by default, but the project's custom VFS should explicitly keep mmap unavailable unless separately implemented and tested.
- Recommendation: retain 3.55.0 as the preferred provisional candidate, not as a final pin. The extra security/correctness fixes are attractive, and the reviewed `os_win.c` is unchanged. Before final pin: complete all-file release diff inventory, review every changed core file and WAL hunk, validate all relevant regression tests, then obtain official source artifacts and verify `manifest`, `manifest.uuid`, `sqlite3.c`, generated `sqlite3.h`, `SQLITE_SOURCE_ID`, build options and compiler/SDK identity. Do not build from the Python 3.12 bundled SQLite 3.49.1.

## 7. Required next validation

- Full diff inventory: `src/`, `ext/`, `tool/`, `test/`, `Makefile.msc`, `manifest*`, `VERSION`, `README`, release notes. The GitHub compare response was capped at 300 files and 974 commits; a complete official Fossil checkout or official release source archives are required to close this inventory.
- VFS-specific tests: `xWrite` order and sync boundary; xShmBarrier visibility; read-only header retry; xShmLock slot contention; partial-range unlock; crash/power-loss recovery; WAL/SHM sidecar identity; mmap rejection.
- API tests: CTE limit, expression-depth limit, FP_DIGITS no-op, serialize NULL on I/O error, integrity_check/quick_check, defensive shadow-table behavior, reentrant DDL rejection.
- Build identity: official Fossil `manifest.uuid`, `manifest`, `VERSION`, `sqlite3.c` SHA3-256, generated `sqlite3.h` SHA-256, `sqlite3_sourceid()`, `sqlite3_compileoption_get()` output, MSVC toolset version, Windows SDK version, x64 target and exact compiler flags.

## 8. Sources

- https://www.sqlite.org/releaselog/3_54_1.html
- https://www.sqlite.org/releaselog/3_55_0.html
- https://sqlite.org/c3ref/c_dbconfig_defensive.html
- https://chromium.googlesource.com/external/github.com/sqlite/sqlite/+/refs/tags/version-3.54.1/src/os_win.c
- https://chromium.googlesource.com/external/github.com/sqlite/sqlite/+/refs/tags/release/src/os_win.c
- https://chromium.googlesource.com/external/github.com/sqlite/sqlite/+/refs/tags/version-3.54.1/src/wal.c
- https://chromium.googlesource.com/external/github.com/sqlite/sqlite/+/refs/tags/release/src/wal.c
- https://chromium.googlesource.com/external/github.com/sqlite/sqlite/+/refs/tags/version-3.54.1/src/sqlite.h.in
- https://chromium.googlesource.com/external/github.com/sqlite/sqlite/+/refs/tags/release/src/sqlite.h.in
