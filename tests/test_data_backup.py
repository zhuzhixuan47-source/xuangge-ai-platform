"""备份恢复与数据管理测试（离线、零成本）。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_core import AgentMemoryStore  # noqa: E402
from xg_platform.data_backup import (  # noqa: E402
    BackupError, apply_cleanup, collect_backups, create_backup,
    list_backups, plan_cleanup, restore_backup, restore_drill,
    verify_backup)
from xg_platform.observability import (  # noqa: E402
    AUDIT_CHAINS, AlertStore, chain_values, ensure_chain_columns)


def _make_root(base: Path) -> Path:
    root = base / "platform"
    (root / "data" / "paper_trading").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "skills").mkdir()
    (root / "config" / "agents.json").write_text(
        '{"agents": []}', encoding="utf-8")
    (root / "skills" / "demo.json").write_text(
        '{"name": "demo"}', encoding="utf-8")
    (root / "data" / "tasks.json").write_text(
        '{"schema_version": 1, "tasks": [], "audit": []}',
        encoding="utf-8")
    (root / "data" / "paper_trading" / "main.json").write_text(
        '{"equity": 10000}', encoding="utf-8")
    # 密钥类文件：绝不能入包
    (root / ".env").write_text("MODEL_API_KEY=should-not-leak",
                               encoding="utf-8")
    (root / "data" / ".local_token").write_text("tok", encoding="utf-8")
    (root / "config" / "api_secret.json").write_text(
        '{"k": "v"}', encoding="utf-8")
    (root / "data" / "agent_state.sqlite3-wal").write_text(
        "wal", encoding="utf-8")
    # 长期记忆库（含一条已过期）
    memory = AgentMemoryStore(root / "data" / "agent_memory.sqlite3")
    memory.remember("重要经验", importance=0.9)
    memory.remember("过期经验", ttl_days=-1)
    # 工具审计库（带哈希链，一条旧一条新）
    audit_db = root / "data" / "tool_audit.sqlite3"
    old_at = (datetime.now(timezone.utc)
              - timedelta(days=400)).isoformat()
    new_at = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(audit_db)) as db:
        db.execute("""
            CREATE TABLE tool_audit (
                audit_id TEXT PRIMARY KEY, at TEXT NOT NULL,
                finished_at TEXT, agent_id TEXT NOT NULL,
                tool_id TEXT NOT NULL, capability TEXT NOT NULL,
                arguments_digest TEXT NOT NULL, status TEXT NOT NULL,
                output_chars INTEGER NOT NULL)""")
        ensure_chain_columns(db, "tool_audit",
                             AUDIT_CHAINS["tool_audit"][1])
        for audit_id, at in (("a-old", old_at), ("a-new", new_at)):
            payload = {"audit_id": audit_id, "at": at,
                       "agent_id": "engineering",
                       "tool_id": "project.read_text",
                       "capability": "project.read",
                       "arguments_digest": "d" * 64}
            seq, prev, digest = chain_values(db, "tool_audit", payload)
            db.execute(
                "INSERT INTO tool_audit VALUES (?,?,NULL,?,?,?,?,?,0,?,?,?)",
                (audit_id, at, "engineering", "project.read_text",
                 "project.read", "d" * 64, "completed",
                 seq, prev, digest))
        db.commit()
    # 告警库（一条已确认旧告警）
    alerts = AlertStore(root / "data" / "agent_state.sqlite3")
    alert_id = alerts.raise_alert(
        source="health", severity="warning", category="disk",
        message="旧告警", dedupe_key="old-1")["alert_id"]
    alerts.acknowledge(alert_id)
    old_ack = (datetime.now(timezone.utc)
               - timedelta(days=200)).isoformat()
    with closing(sqlite3.connect(
            root / "data" / "agent_state.sqlite3")) as db:
        db.execute("UPDATE platform_alerts SET ack_at=?", (old_ack,))
        db.commit()
    return root


class DataBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = _make_root(self.base)

    def test_create_manifest_hashes_and_secret_exclusion(self):
        result = create_backup(self.root, keep=7)
        zip_path = Path(result["path"])
        self.assertTrue(zip_path.is_file())
        manifest = result["manifest"]
        self.assertFalse(manifest["secrets_included"])
        arcnames = {e["arcname"] for e in manifest["files"]}
        self.assertIn("data/agent_memory.sqlite3", arcnames)
        self.assertIn("data/tool_audit.sqlite3", arcnames)
        self.assertIn("config/agents.json", arcnames)
        self.assertIn("skills/demo.json", arcnames)
        self.assertIn("data/paper_trading/main.json", arcnames)
        for banned in (".env", "data/.local_token",
                       "config/api_secret.json",
                       "data/agent_state.sqlite3-wal"):
            self.assertNotIn(banned, arcnames)
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
            self.assertEqual(names, arcnames | {"manifest.json"})
            blob = b"".join(archive.read(n) for n in names)
            self.assertNotIn(b"should-not-leak", blob)
            for entry in manifest["files"]:
                raw = archive.read(entry["arcname"])
                self.assertEqual(len(raw), entry["size_bytes"])
                self.assertEqual(
                    hashlib.sha256(raw).hexdigest(), entry["sha256"])
        report = verify_backup(zip_path)
        self.assertTrue(report["ok"], report["issues"])

    def test_verify_detects_tampered_entry(self):
        result = create_backup(self.root)
        original = Path(result["path"])
        tampered = self.base / "tampered.zip"
        with zipfile.ZipFile(original) as src, \
                zipfile.ZipFile(tampered, "w") as dst:
            for name in src.namelist():
                raw = src.read(name)
                if name == "config/agents.json":
                    raw = b'{"agents": ["evil"]}'
                dst.writestr(name, raw)
        report = verify_backup(tampered)
        self.assertFalse(report["ok"])
        self.assertTrue(any("sha256" in i for i in report["issues"]))
        with self.assertRaises(BackupError):
            restore_drill(tampered, self.base / "drill-x")

    def test_restore_drill_checks_integrity_and_chains(self):
        result = create_backup(self.root)
        live_before = (self.root / "config" / "agents.json").read_bytes()
        drill = restore_drill(Path(result["path"]),
                              self.base / "drill")
        self.assertTrue(drill["ok"], drill["issues"])
        self.assertTrue(drill["integrity"])
        self.assertTrue(all(c["ok"] for c in drill["audit_chains"]))
        restored_memory = AgentMemoryStore(
            self.base / "drill" / "data" / "agent_memory.sqlite3")
        self.assertGreaterEqual(restored_memory.count(), 1)
        # 现网未被触碰
        self.assertEqual(
            (self.root / "config" / "agents.json").read_bytes(),
            live_before)
        # 非空目录拒绝演练
        with self.assertRaises(BackupError):
            restore_drill(Path(result["path"]), self.base / "drill")

    def test_real_restore_requires_force_and_pre_backups(self):
        result = create_backup(self.root)
        zip_path = Path(result["path"])
        (self.root / "config" / "agents.json").write_text(
            '{"agents": ["changed"]}', encoding="utf-8")
        with self.assertRaises(BackupError):
            restore_backup(zip_path, self.root)
        self.assertIn("changed", (self.root / "config" / "agents.json")
                      .read_text(encoding="utf-8"))
        restored = restore_backup(zip_path, self.root, force=True)
        self.assertTrue(restored["ok"])
        self.assertIn("config/agents.json", restored["restored"])
        self.assertEqual(
            (self.root / "config" / "agents.json").read_text(
                encoding="utf-8"),
            '{"agents": []}')
        pre = Path(restored["pre_restore_backup"])
        self.assertTrue(pre.is_file())
        self.assertTrue(verify_backup(pre)["ok"])
        # 恢复前备份里保存的是改动后的状态，可回滚
        with zipfile.ZipFile(pre) as archive:
            self.assertIn(b"changed",
                          archive.read("config/agents.json"))

    def test_rotation_keeps_latest_n(self):
        folder = self.base / "backups"
        for index in range(5):
            create_backup(
                self.root, folder, keep=3,
                now=datetime(2026, 12, 25, 10, 0, index,
                             tzinfo=timezone.utc))
        backups = list_backups(folder)
        self.assertEqual(len(backups), 3)
        names = [p.name for p in backups]
        self.assertTrue(all("10000" in n for n in names))
        summary = collect_backups(self.root / "data")
        self.assertEqual(summary["total"], 0)  # 自定义目录不在 data 下

    def test_cleanup_dry_run_changes_nothing(self):
        stale = self.root / "data" / "junk.tmp"
        stale.write_text("x" * 10, encoding="utf-8")
        old_time = time.time() - 30 * 86400
        os.utime(stale, (old_time, old_time))
        plan = plan_cleanup(self.root)
        self.assertEqual(plan["expired_memories"], 1)
        self.assertEqual(plan["audit_rows_to_archive"]
                         ["tool_audit"], 1)
        self.assertEqual(plan["acknowledged_alerts_to_delete"], 1)
        self.assertEqual(len(plan["temp_files"]), 1)
        result = apply_cleanup(self.root)  # dry-run 默认
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["applied"], {})
        self.assertTrue(stale.exists())
        self.assertFalse((self.root / "data" / "archive").exists())
        memory = AgentMemoryStore(
            self.root / "data" / "agent_memory.sqlite3")
        self.assertEqual(memory.count(), 2)

    def test_cleanup_apply_archives_audit_and_deletes_rest(self):
        stale = self.root / "data" / "junk.tmp"
        stale.write_text("x", encoding="utf-8")
        old_time = time.time() - 30 * 86400
        os.utime(stale, (old_time, old_time))
        fresh = self.root / "data" / "fresh.tmp"
        fresh.write_text("y", encoding="utf-8")
        result = apply_cleanup(self.root, dry_run=False)
        applied = result["applied"]
        self.assertEqual(applied["expired_memories_deleted"], 1)
        self.assertEqual(applied["acknowledged_alerts_deleted"], 1)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())  # 未过期临时文件保留
        archive = self.root / applied["audit_archive"]["path"]
        self.assertTrue(archive.is_file())
        lines = archive.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["table"], "tool_audit")
        self.assertEqual(record["audit_id"], "a-old")
        # 审计行不删，哈希链仍完整
        from xg_platform.observability import verify_audit_chains
        chains = verify_audit_chains(self.root / "data")
        self.assertTrue(all(c["ok"] for c in chains), chains)
        memory = AgentMemoryStore(
            self.root / "data" / "agent_memory.sqlite3")
        self.assertEqual(memory.count(), 1)

    def test_backup_cli_and_dashboard_section(self):
        env = dict(os.environ)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "backup.py"),
             "--root", str(self.root), "create", "--keep", "5"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("备份完成", proc.stdout)
        backups = list_backups(self.root / "data" / "backups")
        self.assertEqual(len(backups), 1)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "backup.py"),
             "--root", str(self.root), "drill", str(backups[0]),
             "--to", str(self.base / "cli-drill")],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("恢复演练通过", proc.stdout)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "backup.py"),
             "--root", str(self.root), "cleanup"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dry-run", proc.stdout)
        # 无 --force 的真实恢复被拒（退出码 2）
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "backup.py"),
             "--root", str(self.root), "restore", str(backups[0])],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, env=env)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("恢复预览（未执行）", proc.stdout)
        # 仪表盘备份区
        sys.path.insert(0, str(ROOT / "tools"))
        import dashboard
        data = dashboard.collect_dashboard(self.root / "data")
        self.assertEqual(data["backups"]["total"], 1)
        page = dashboard.render_html(data)
        self.assertIn("备份与恢复 BACKUP", page)
        self.assertIn(backups[0].name, page)


if __name__ == "__main__":
    unittest.main()
