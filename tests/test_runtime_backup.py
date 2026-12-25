import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from xg_platform.memory_store import ProjectMemory
from xg_platform.runtime_backup import create_runtime_backup, restore_runtime_backup
from xg_platform.task_store import TaskStore


class RuntimeBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.memory_path = self.data / "memory.sqlite3"
        self.memory = ProjectMemory(self.memory_path)
        self.memory.add("test", "non-sensitive fixture", source="unit-test")
        self.tasks = TaskStore(self.data / "tasks.json")
        self.tasks.create("fixture task")
        self.backups = self.root / "backups"
        self.backups.mkdir()
        self.restores = self.root / "restores"
        self.restores.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_backup_restore_round_trip_and_recreates_lock(self):
        backup = self.backups / "snapshot"
        manifest = create_runtime_backup(self.memory_path, self.tasks, backup)
        self.assertEqual(manifest["consistency"], "component_consistent_not_cross_store_atomic")
        self.assertEqual({p.name for p in backup.iterdir()}, {"memory.sqlite3", "tasks.json", "manifest.json"})
        restored = self.restores / "restored"
        restore_runtime_backup(backup, restored)
        self.assertTrue((restored / "tasks.json.lock").exists())
        with closing(sqlite3.connect(restored / "memory.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1)
        restored_tasks = TaskStore(restored / "tasks.json")
        self.assertEqual(len(restored_tasks.list_tasks()), 1)
        self.assertEqual(len(restored_tasks.audit_events()), 1)

    def test_backup_refuses_overwrite(self):
        backup = self.backups / "snapshot"
        create_runtime_backup(self.memory_path, self.tasks, backup)
        with self.assertRaises(FileExistsError):
            create_runtime_backup(self.memory_path, self.tasks, backup)

    def test_restore_refuses_existing_target(self):
        backup = self.backups / "snapshot"
        create_runtime_backup(self.memory_path, self.tasks, backup)
        target = self.restores / "existing"
        target.mkdir()
        with self.assertRaises(FileExistsError):
            restore_runtime_backup(backup, target)

    def test_tampered_backup_is_rejected_without_creating_target(self):
        backup = self.backups / "snapshot"
        create_runtime_backup(self.memory_path, self.tasks, backup)
        with (backup / "tasks.json").open("a", encoding="utf-8") as handle:
            handle.write(" ")
        target = self.restores / "tampered"
        with self.assertRaisesRegex(ValueError, "checksum"):
            restore_runtime_backup(backup, target)
        self.assertFalse(target.exists())

    def test_invalid_sqlite_backup_is_rejected(self):
        backup = self.backups / "snapshot"
        create_runtime_backup(self.memory_path, self.tasks, backup)
        (backup / "memory.sqlite3").write_bytes(b"not a database")
        manifest_path = backup / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["components"]["memory.sqlite3"]["sha256"] = hashlib.sha256((backup / "memory.sqlite3").read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SQLite backup"):
            restore_runtime_backup(backup, self.restores / "bad-sqlite")


    def test_manifest_rejects_unknown_fields(self):
        backup = self.backups / "snapshot"
        create_runtime_backup(self.memory_path, self.tasks, backup)
        manifest_path = backup / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["unexpected"] = "must-not-be-ignored"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "manifest fields"):
            restore_runtime_backup(backup, self.restores / "unknown-manifest")

    def test_task_snapshot_rejects_unhashable_or_non_string_ids(self):
        from xg_platform.runtime_backup import _validate_tasks
        for bad_id in ([], {}, 123, ""):
            with self.subTest(task_id=bad_id):
                raw = json.dumps({
                    "schema_version": 1,
                    "tasks": [{"id": bad_id}],
                    "audit": [],
                }).encode("utf-8")
                with self.assertRaisesRegex(ValueError, "task IDs"):
                    _validate_tasks(raw)

    def test_restore_rejects_symlink_component(self):
        backup = self.backups / "snapshot"
        create_runtime_backup(self.memory_path, self.tasks, backup)
        outside = self.root / "outside-tasks.json"
        outside.write_bytes((backup / "tasks.json").read_bytes())
        component = backup / "tasks.json"
        component.unlink()
        try:
            component.symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlink creation unavailable on this Windows account: {exc}")
        with self.assertRaisesRegex(ValueError, "symlink"):
            restore_runtime_backup(backup, self.restores / "symlink-restore")
        self.assertFalse((self.restores / "symlink-restore").exists())

    def test_restore_rejects_symlink_backup_directory(self):
        backup = self.backups / "snapshot"
        create_runtime_backup(self.memory_path, self.tasks, backup)
        alias = self.backups / "snapshot-alias"
        try:
            alias.symlink_to(backup, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Directory symlink creation unavailable on this Windows account: {exc}")
        with self.assertRaisesRegex(ValueError, "source"):
            restore_runtime_backup(alias, self.restores / "alias-restore")


if __name__ == "__main__":
    unittest.main()
