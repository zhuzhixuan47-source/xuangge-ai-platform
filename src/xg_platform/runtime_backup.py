"""Component-consistent backup/restore for runtime SQLite and TaskStore state.

The caller must choose a destination parent with an independently verified ACL.
SQLite and TaskStore snapshots are individually consistent, not one cross-store
atomic transaction. TaskStore lock files are recreated on restore, never copied.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKUP_VERSION = 1
SQLITE_NAME = "memory.sqlite3"
TASKS_NAME = "tasks.json"
MANIFEST_NAME = "manifest.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_tasks(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("TaskStore snapshot is invalid") from exc
    if (not isinstance(data, dict) or data.get("schema_version") != 1
            or not isinstance(data.get("tasks"), list)
            or not isinstance(data.get("audit"), list)):
        raise ValueError("TaskStore snapshot schema is invalid")
    ids: list[str] = []
    for item in data["tasks"]:
        if not isinstance(item, dict):
            raise ValueError("TaskStore snapshot task IDs are invalid")
        task_id = item.get("id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("TaskStore snapshot task IDs are invalid")
        ids.append(task_id)
    if len(ids) != len(set(ids)):
        raise ValueError("TaskStore snapshot task IDs are invalid")
    if any(not isinstance(event, dict) for event in data["audit"]):
        raise ValueError("TaskStore snapshot audit entries are invalid")
    return data


def _sqlite_integrity(path: Path) -> None:
    try:
        with closing(sqlite3.connect(str(path), timeout=10)) as db:
            result = db.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise ValueError("SQLite backup integrity check failed")
    except sqlite3.DatabaseError as exc:
        raise ValueError("SQLite backup is invalid") from exc


def create_runtime_backup(memory_db_path: str | Path, task_store: Any,
                          destination: str | Path) -> dict[str, Any]:
    """Create a new backup directory; never overwrite an existing destination."""
    raw_destination = Path(destination)
    if raw_destination.is_symlink():
        raise ValueError("Backup destination must not be a symbolic link")
    memory_db = Path(memory_db_path).resolve(strict=True)
    dest = raw_destination.resolve(strict=False)
    parent = dest.parent
    if not parent.is_dir():
        raise ValueError("Backup destination parent must already exist")
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("Backup destination already exists")
    if not memory_db.is_file():
        raise ValueError("Runtime SQLite database is not a regular file")
    if not callable(getattr(task_store, "snapshot_bytes", None)):
        raise TypeError("TaskStore must provide a lock-protected snapshot_bytes()")

    started_at = _utc_now()
    staging = Path(tempfile.mkdtemp(prefix=".xg-runtime-backup-", dir=parent))
    try:
        sqlite_target = staging / SQLITE_NAME
        with closing(sqlite3.connect(str(memory_db), timeout=10)) as source:
            with closing(sqlite3.connect(str(sqlite_target), timeout=10)) as target:
                source.backup(target)
                target.commit()
        _sqlite_integrity(sqlite_target)
        sqlite_captured_at = _utc_now()

        tasks_raw = task_store.snapshot_bytes()
        _validate_tasks(tasks_raw)
        tasks_captured_at = _utc_now()
        tasks_target = staging / TASKS_NAME
        with tasks_target.open("xb") as handle:
            handle.write(tasks_raw)
            handle.flush()
            os.fsync(handle.fileno())

        manifest = {
            "backup_version": BACKUP_VERSION,
            "created_at": started_at,
            "sqlite_captured_at": sqlite_captured_at,
            "tasks_captured_at": tasks_captured_at,
            "completed_at": _utc_now(),
            "consistency": "component_consistent_not_cross_store_atomic",
            "components": {
                SQLITE_NAME: {"sha256": _sha256(sqlite_target), "integrity": "ok"},
                TASKS_NAME: {"sha256": _sha256(tasks_target), "schema_version": 1},
            },
            "task_store_lock": "recreated_on_restore_not_backed_up",
            "secrets_included": False,
        }
        with (staging / MANIFEST_NAME).open("x", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, dest)
        return manifest
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def restore_runtime_backup(backup_dir: str | Path, target_dir: str | Path) -> dict[str, Any]:
    """Verify a backup and restore it into a brand-new directory only."""
    raw_target = Path(target_dir)
    raw_source = Path(backup_dir)
    if raw_target.is_symlink():
        raise ValueError("Restore target must not be a symbolic link")
    if raw_source.is_symlink():
        raise ValueError("Backup source must not be a symbolic link")
    source = raw_source.resolve(strict=True)
    target = raw_target.resolve(strict=False)
    if not source.is_dir():
        raise ValueError("Backup source must be a directory")
    if target.exists() or target.is_symlink():
        raise FileExistsError("Restore target must not already exist")
    if not target.parent.is_dir():
        raise ValueError("Restore target parent must already exist")
    expected = {SQLITE_NAME, TASKS_NAME, MANIFEST_NAME}
    entries = list(source.iterdir())
    actual = {item.name for item in entries}
    if actual != expected:
        raise ValueError("Backup contents do not match the required file set")
    # Do not follow symlinks: every backup component must be a regular file
    # physically contained in the backup directory.
    if any(item.is_symlink() or not item.is_file() for item in entries):
        raise ValueError("Backup components must be regular non-symlink files")

    try:
        manifest = json.loads((source / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Backup manifest is invalid") from exc
    manifest_keys = {
        "backup_version", "created_at", "sqlite_captured_at", "tasks_captured_at",
        "completed_at", "consistency", "components", "task_store_lock", "secrets_included",
    }
    if not isinstance(manifest, dict) or set(manifest) != manifest_keys:
        raise ValueError("Backup manifest fields are invalid")
    if (type(manifest["backup_version"]) is not int
            or manifest["backup_version"] != BACKUP_VERSION
            or manifest["consistency"] != "component_consistent_not_cross_store_atomic"
            or manifest["task_store_lock"] != "recreated_on_restore_not_backed_up"
            or manifest["secrets_included"] is not False
            or any(not isinstance(manifest[key], str) or not manifest[key]
                   for key in ("created_at", "sqlite_captured_at", "tasks_captured_at", "completed_at"))):
        raise ValueError("Unsupported backup manifest")
    components = manifest["components"]
    if not isinstance(components, dict) or set(components) != {SQLITE_NAME, TASKS_NAME}:
        raise ValueError("Backup manifest components are invalid")
    sqlite_entry = components[SQLITE_NAME]
    tasks_entry = components[TASKS_NAME]
    if (not isinstance(sqlite_entry, dict) or set(sqlite_entry) != {"sha256", "integrity"}
            or sqlite_entry.get("integrity") != "ok"
            or not isinstance(tasks_entry, dict) or set(tasks_entry) != {"sha256", "schema_version"}
            or type(tasks_entry.get("schema_version")) is not int
            or tasks_entry.get("schema_version") != 1):
        raise ValueError("Backup manifest component metadata is invalid")
    for name, entry in ((SQLITE_NAME, sqlite_entry), (TASKS_NAME, tasks_entry)):
        expected_hash = entry.get("sha256")
        if (not isinstance(expected_hash, str) or len(expected_hash) != 64
                or any(ch not in "0123456789abcdef" for ch in expected_hash)
                or expected_hash != _sha256(source / name)):
            raise ValueError("Backup checksum verification failed")
    _sqlite_integrity(source / SQLITE_NAME)
    tasks_raw = (source / TASKS_NAME).read_bytes()
    _validate_tasks(tasks_raw)

    staging = Path(tempfile.mkdtemp(prefix=".xg-runtime-restore-", dir=target.parent))
    try:
        shutil.copyfile(source / SQLITE_NAME, staging / SQLITE_NAME)
        with (staging / TASKS_NAME).open("xb") as handle:
            handle.write(tasks_raw)
            handle.flush()
            os.fsync(handle.fileno())
        _sqlite_integrity(staging / SQLITE_NAME)
        _validate_tasks((staging / TASKS_NAME).read_bytes())
        from .task_store import TaskStore
        TaskStore(staging / TASKS_NAME)  # creates a fresh .lock file
        os.replace(staging, target)
        return manifest
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
