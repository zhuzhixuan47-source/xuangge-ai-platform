"""原子写入的本地任务存储；不执行 shell 或外部动作。"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

try:
    import msvcrt
except ImportError:  # pragma: no cover - platform-specific fallback
    msvcrt = None
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

VALID_STATES = {"pending", "approved", "running", "completed", "failed", "blocked"}
ALLOWED_TRANSITIONS = {
    "pending": {"approved", "blocked"},
    "approved": {"running", "blocked"},
    "running": {"completed", "failed", "blocked"},
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskStore:
    _registry_guard = threading.Lock()
    _path_locks: dict[str, threading.RLock] = {}

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        lock_key = str(self.path.resolve()).casefold()
        with self._registry_guard:
            self._thread_lock = self._path_locks.setdefault(lock_key, threading.RLock())
        with self._exclusive_lock():
            if not self.path.exists():
                self._save_unlocked({"schema_version": 1, "tasks": [], "audit": []})

    @contextmanager
    def _exclusive_lock(self):
        """Serialize TaskStore access across threads and processes."""
        with self._thread_lock:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._lock_path, "a+b") as lock_file:
                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                if msvcrt is not None:
                    # LK_LOCK retries for a bounded period; fail closed if still busy.
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                    except OSError as exc:
                        raise TimeoutError("task store lock unavailable") from exc
                    try:
                        yield
                    finally:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                elif fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                else:  # pragma: no cover - unsupported platform
                    raise RuntimeError("no supported interprocess file locking backend")

    def _load_unlocked(self) -> dict:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if (data.get("schema_version") != 1
                or not isinstance(data.get("tasks"), list)
                or not isinstance(data.get("audit"), list)):
            raise ValueError("Task store schema is invalid")
        ids = [item.get("id") for item in data["tasks"]]
        if len(ids) != len(set(ids)):
            raise ValueError("Task store contains duplicate task IDs")
        return data

    def _load(self) -> dict:
        with self._exclusive_lock():
            return self._load_unlocked()

    def snapshot_bytes(self) -> bytes:
        """Return a validated point-in-time JSON snapshot under the store lock."""
        with self._exclusive_lock():
            data = self._load_unlocked()
            return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    def _save_unlocked(self, data: dict) -> None:
        fd, temp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            # Windows scanners/indexers may briefly hold the destination without
            # DELETE sharing. Retry only transient access/sharing violations.
            for attempt in range(6):
                try:
                    os.replace(temp_name, self.path)
                    break
                except PermissionError as exc:
                    winerror = getattr(exc, "winerror", None)
                    if os.name != "nt" or winerror not in {5, 32} or attempt == 5:
                        raise
                    time.sleep(0.02 * (2 ** attempt))
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def create(self, goal: str, created_by: str = "user",
               metadata: dict | None = None) -> dict:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Task goal must not be empty")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Task metadata must be an object")
        with self._exclusive_lock():
            return self._create_unlocked(goal, created_by, metadata)

    def _create_unlocked(self, goal: str, created_by: str, metadata: dict | None) -> dict:
        data = self._load_unlocked()
        task = {
            "id": str(uuid.uuid4()),
            "goal": goal.strip(),
            "state": "pending",
            "created_at": utc_now(),
            "created_by": created_by,
            "metadata": metadata or {},
            "result": None,
        }
        data["tasks"].append(task)
        data["audit"].append({
            "at": utc_now(), "event": "task.created",
            "task_id": task["id"], "actor": created_by,
        })
        self._save_unlocked(data)
        return task

    def get(self, task_id: str) -> dict:
        with self._exclusive_lock():
            data = self._load_unlocked()
        task = next((item for item in data["tasks"] if item["id"] == task_id), None)
        if task is None:
            raise KeyError(task_id)
        return task

    def list_tasks(self, state: str | None = None) -> list[dict]:
        if state is not None and state not in VALID_STATES:
            raise ValueError("Unknown task state")
        with self._exclusive_lock():
            tasks = self._load_unlocked()["tasks"]
        return [item for item in tasks if state is None or item["state"] == state]

    def audit_events(self, task_id: str | None = None) -> list[dict]:
        with self._exclusive_lock():
            events = self._load_unlocked()["audit"]
        return [event for event in events
                if task_id is None or event.get("task_id") == task_id]

    def transition(self, task_id: str, new_state: str, actor: str = "system",
                   result: str | None = None) -> dict:
        if new_state not in VALID_STATES:
            raise ValueError("Unknown task state")
        with self._exclusive_lock():
            return self._transition_unlocked(task_id, new_state, actor, result)

    def _transition_unlocked(self, task_id: str, new_state: str, actor: str,
                             result: str | None) -> dict:
        data = self._load_unlocked()
        task = next((item for item in data["tasks"] if item["id"] == task_id), None)
        if task is None:
            raise KeyError(task_id)
        old_state = task["state"]
        if new_state not in ALLOWED_TRANSITIONS.get(old_state, set()):
            raise ValueError(f"Invalid task transition: {old_state} -> {new_state}")
        task["state"] = new_state
        task["result"] = result
        data["audit"].append({
            "at": utc_now(), "event": "task.state_changed",
            "task_id": task_id, "actor": actor,
            "from": old_state, "to": new_state,
        })
        self._save_unlocked(data)
        return task
