# H2-C SQLite Delta Checkpoint Packaging Correction r3

Date: 2026-12-20

## Why r2 is superseded

The first r2 packaging attempt correctly excluded the entire `data/` tree and SQLite database signatures, but its over-broad filename filter also excluded legitimate source/test modules named `credential_store.py` and `test_credential_store.py`. The resulting independent suite ran 685 tests rather than the expected 686. That archive is not an acceptable full-suite checkpoint and is superseded by r3.

## Corrected allowlist/denylist rule

- Include all regular files under exactly `config/`, `docs/`, `src/`, and `tests/`.
- Exclude the entire `data/` tree and known runtime/cache directories only.
- Exclude files by known sensitive exact names (`.env`, `.local_token`) and runtime/cache/database suffixes (`.db`, `.sqlite`, `.sqlite3`, `.db3`, `.pyc`, `.pyo`, `.log`, plus `-wal`, `-shm`, `-journal`).
- Do not exclude code based on words such as `token`, `secret`, or `credential` in a filename. Source modules and tests with those names are legitimate code and must remain in the full-suite snapshot.
- Post-package validation checks ZIP path safety, CRC, exact top-level allowlist, no `data/` entries, no runtime database suffixes/sidecars, and no SQLite file signature in any member.

## r3 result

The r3 archive is the only checkpoint in this sequence eligible for independent full-suite review. It restores `src/xg_platform/credential_store.py` and `tests/test_credential_store.py`, excludes `data/memory.sqlite3`, and must independently pass warnings-as-errors compileall plus all 686 platform tests. If the count is not exactly 686, the package is rejected.
