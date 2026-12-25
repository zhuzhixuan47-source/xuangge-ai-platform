# H2-C SQLite 3.54.1 → 3.55.0 R33 WASM Docs / Tester Review

Status: PRELIMINARY — static source/test review only; not an upstream test PASS.

## Scope
- `ext/wasm/README.md`
- `ext/wasm/api/README.md`
- `ext/wasm/tester1-worker.c-pp.html`
- `ext/wasm/tester1.c-pp.html`
- `ext/wasm/tester1.c-pp.js`
- `ext/wasm/tester1-headless.sh` (added in 3.55.0)
- 11 version/path manifest records, 5 same-path unified diffs, 10 versioned source snapshots plus one added-file snapshot.

## Static findings

### Positive coverage added or clarified
1. The tester adds JS-value coverage for `sqlite3_bind_text()` and `sqlite3_bind_blob()`: strings, arrays, typed arrays, ArrayBuffer, empty values, explicit lengths, and invalid object inputs.
2. New OO1 transaction/savepoint cases cover SQLITE_FULL, ON CONFLICT ROLLBACK, callback exceptions, nested savepoints, and a rollback failure path.
3. New KVVFS tests cover hot-journal rollback and export/import preserving sparse page-record positions.
4. New disposal-notification tests exercise DB/Stmt pointer cleanup, duplicate OO1 wrappers, callback validation, and cleanup of an installed WASM function.
5. The pointer test now treats 0xffffffff as a valid unsigned 32-bit pointer and rejects 0x100000000.
6. Worker tester coverage now exercises the relative `sqlite3.dir=jswasm` path and a deliberately rejected absolute-URL case in a disabled test branch.

### P1 OPEN
- The new `sqlite3_bind_text/blob()` test helper does not assert the return code of `q.step()` before reading the row. A failed step may therefore be reported indirectly as a row/value mismatch rather than a precise execution failure. This is a test-diagnostic weakness, not evidence that the binding implementation is defective.
- The disposal test's expected callback cardinality and wrapper invalidation depend on the precise close_v2/finalize disposal-notification ordering. It remains unexecuted in a target 3.55.0 WASM build; validate DB disposal, outstanding statements, duplicate wrappers, callback exceptions/re-registration, and wasm function uninstall under the official browser/worker harness.
- KVVFS hot-journal and sparse-page round-trip tests have not run. Their assumptions about persisted journal/page records and crash simulation require the actual 3.55.0 JS/WASM build and browser storage implementation.

### P2 OPEN
- `ext/wasm/api/README.md` contains apparent filename/documentation typos: `sqlite3-api-worker1.jc-pp.s`, stale `post-js-{header,footer}.js` naming despite the surrounding `.c-pp.js` convention, and a trailing “and.” in the build-tool sentence. Confirm intended generated/source filenames before correcting documentation.
- `ext/wasm/README.md` states WABT 1.0.36+ near the top but later says 1.36.0+, an inconsistent version string. Verify the intended release version against the pinned toolchain.
- The new headless runner uses external `althttpd`, Chromium, `pkill`, `mktemp`, and POSIX shell utilities. It has not been run here; validate port-range selection, timeout behavior, signal cleanup, Chromium child-process cleanup, parallel profile isolation, and propagation of all variant failures on its supported host.
- The worker HTML emits `console.warn("workerArgs =", workerArgs)`; the logged URL is currently test configuration, but confirm no future query parameter can carry sensitive data.
- The worker path guard discussed in earlier WASM reviews rejects colon and double-slash forms but does not by itself establish canonical path containment for dot segments. Keep the existing R30 path-traversal OPEN item; R33 does not close it.

## Verification limits
- Snapshot and diff manifests are present but this preliminary report does not claim their cryptographic verification until the R33 package builder completes.
- Windows host has Python 3.12.10, but no `git`, POSIX shell, Chromium, althttpd, Emscripten `emcc`, or Binaryen `wasm-opt` found on PATH.
- No SQLite/WASM build, official tester1 browser/worker run, KVVFS browser storage run, Emscripten/WASI build, or upstream test suite was run.
- No user database was opened or modified. No service, external server, remote test push, or deployment was started. No toolchain or system configuration was installed/changed.
- Platform compileall/unittest results, if run, validate only the 轩哥 platform repository and do not substitute for SQLite's upstream WASM tests.

## Conclusion
R33 remains PRELIMINARY / OPEN. No P0 confirmed in this limited static review. P1 and P2 items above remain open pending target-version build and official browser/worker tests. SQLite 3.55.0 remains a candidate only; H2-C overall remains FAIL / OPEN.


## Verification results (2026-12-20)
- Source manifest: 12 records; 11 real source snapshots passed canonical Git blob SHA-1 and byte-count checks; the remaining record correctly marks `tester1-headless.sh` as added in 3.55.0 and confirms it is absent from the 3.54.1 snapshot.
- Diff manifest: 5/5 SHA-256, byte-count, and line-count checks passed.
- Checkpoint archive: 22 entries; ZIP CRC and full member reads passed; duplicate-path, unsafe-path, and sensitive/runtime-file scans passed.
- Independent temporary extraction: PASS; rechecked 11/11 source blob identities, 5/5 diff hashes, source manifest and report presence.
- Platform Python compileall with warnings treated as errors: PASS.
- Platform offline unittest: 686/686 PASS in 33.151 seconds. This is a platform regression result only, not a SQLite upstream/WASM result.
- The R33 archive is a static evidence package. It does not contain a built SQLite binary or claim browser/WASM tests passed.
