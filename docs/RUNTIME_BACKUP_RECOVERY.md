# Runtime Backup and Recovery

## Scope

This workflow backs up only `data/memory.sqlite3` and the validated TaskStore `data/tasks.json`. It does not include `.env`, `.local_token`, API keys, credentials, process state, or unrelated workspace files.

## Consistency model

- SQLite is captured with SQLite's online backup API and then checked with `PRAGMA integrity_check`.
- TaskStore JSON is serialized from a validated in-memory snapshot while holding the same thread/process lock used by normal TaskStore operations.
- These are individually consistent component snapshots, **not one cross-store atomic transaction**. The manifest states this explicitly. If a future feature requires a single logical point-in-time across both stores, all writers must first participate in a shared maintenance barrier.
- The `.lock` file is not copied. It represents transient OS coordination state; restore creates a fresh lock file before publishing the restored directory.

## Destination security

The caller must pre-create the backup parent directory and independently verify its Windows ACL before calling `create_runtime_backup`. The function refuses to overwrite an existing destination and stages the backup beside the final destination before an atomic directory rename. A destination inherits the parent directory's ACL. Never use the current project `backups` directory until its unknown inherited SID entries have been resolved. A protected user-owned location such as a pre-verified `%TEMP%` subdirectory is suitable for isolated tests, not a durable retention policy.

## Restore policy

`restore_runtime_backup` verifies the exact file set, manifest version, SHA-256 hashes, SQLite integrity, and TaskStore schema before restoring. It only restores into a new, non-existing directory; it never merges or overwrites. It creates a new TaskStore lock file and atomically publishes the restored directory after validation. Recovery must first be rehearsed in an isolated directory; production data paths are not overwritten by this utility.

## Current limitations

- No global transaction spans SQLite and TaskStore; cross-store ordering is not guaranteed.
- ACL inspection/provisioning is an operator prerequisite, not performed by this Python module.
- The current project backup directory still has two unresolved inherited SID entries and must not receive runtime user data.
- A durable backup destination and retention policy remain to be selected and ACL-verified.


## Restore validation hardening

The restore path rejects a symbolic-link backup directory and rejects any symbolic-link or non-regular component file before reading backup contents. This prevents a backup component from resolving outside the selected backup directory.

The manifest is now validated against an exact top-level field set and exact component metadata field sets. Version, consistency marker, lock-file policy, secret-exclusion flag, timestamps, component names, schema version, integrity marker, and lowercase SHA-256 format are validated before restore.

TaskStore snapshot validation now requires every task ID to be a non-empty string before duplicate detection, avoiding type errors from unhashable or unexpected ID values. Audit entries must be objects.

Regression coverage includes malformed task IDs, unknown manifest fields, a symlinked component, and a symlinked backup directory. Symlink tests skip only when the Windows account cannot create symlinks.
