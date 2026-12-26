"""调度器真自动化准备：脚本生成/心跳/停滞告警/规则包。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from xg_platform.agent_scheduler import AgentScheduler  # noqa: E402
from xg_platform.automation_rules import RuleEngine  # noqa: E402
from xg_platform.observability import collect_alerts, collect_health  # noqa: E402
from xg_platform.scheduler_setup import (  # noqa: E402
    TASK_NAME, check_scheduler_stale, collect_scheduler_health,
    install_default_rule_pack, record_tick_heartbeat,
    render_install_script, render_uninstall_script,
    write_scheduler_scripts)

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)


class ScriptGenerationTests(unittest.TestCase):
    def test_install_script_content_auditable(self):
        script = render_install_script(
            r"C:\Users\Administrator\Desktop\轩哥AI智能体平台",
            interval_minutes=5)
        self.assertIn(TASK_NAME, script)
        self.assertIn("Register-ScheduledTask", script)
        self.assertIn("tools\\agent_scheduler.py tick --once", script)
        self.assertIn("RepetitionInterval", script)
        self.assertIn("Minutes $IntervalMinutes", script)
        self.assertIn("$IntervalMinutes = 5", script)
        self.assertIn("IgnoreNew", script)
        self.assertIn("RunLevel Limited", script)
        # 只挂 tick：不装服务、不联网、不提权
        for banned in ("New-Service", "sc.exe", "Invoke-WebRequest",
                       "RunLevel Highest", "Start-Service"):
            self.assertNotIn(banned, script)

    def test_uninstall_script_content(self):
        script = render_uninstall_script()
        self.assertIn(TASK_NAME, script)
        self.assertIn("Unregister-ScheduledTask", script)
        self.assertIn("SilentlyContinue", script)

    def test_interval_validation_and_quote_escape(self):
        for bad in (0, -5, 1441, "5", 5.0, True):
            with self.assertRaises(ValueError):
                render_install_script(ROOT, interval_minutes=bad)
        script = render_install_script(r"C:\it's\platform")
        self.assertIn(r"'C:\it''s\platform'", script)

    def test_write_scripts_to_data_not_executed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = write_scheduler_scripts(
                root, root / "data", interval_minutes=5)
            self.assertFalse(result["executed"])
            for name in ("install_scheduler_task.ps1",
                         "uninstall_scheduler_task.ps1"):
                path = root / "data" / name
                self.assertTrue(path.is_file())
                info = result["scripts"][name]
                self.assertEqual(info["path"], str(path))
                self.assertEqual(len(info["sha256"]), 64)
                text = path.read_text(encoding="utf-8-sig")
                self.assertIn(TASK_NAME, text)


class HeartbeatTests(unittest.TestCase):
    def test_scheduler_tick_records_heartbeat_even_when_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            scheduler = AgentScheduler(data / "agent_state.sqlite3")
            outcomes = scheduler.tick(lambda job: None, now=NOW)
            self.assertEqual(outcomes, [])
            health = collect_scheduler_health(data, now=NOW)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["heartbeat_count"], 1)
            self.assertEqual(health["last_source"], "scheduler")
            self.assertEqual(
                health["next_expected_at"],
                (NOW + timedelta(minutes=5)).isoformat())
            self.assertFalse(health["stale"])

    def test_never_ticked_is_not_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            health = collect_scheduler_health(Path(tmp), now=NOW)
            self.assertEqual(health["status"], "never")
            self.assertFalse(health["stale"])
            result = check_scheduler_stale(Path(tmp), now=NOW)
            self.assertFalse(result["alerted"])

    def test_stale_alert_once_per_episode(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            record_tick_heartbeat(
                data / "agent_state.sqlite3", now=NOW,
                detail="到期任务 0 个")
            later = NOW + timedelta(minutes=45)
            health = collect_scheduler_health(data, now=later)
            self.assertTrue(health["stale"])
            self.assertEqual(health["age_seconds"], 45 * 60)
            first = check_scheduler_stale(data, now=later)
            self.assertTrue(first["alerted"])
            alerts = collect_alerts(data)
            stale_alerts = [a for a in alerts["alerts"]
                            if a["category"] == "tick_stale"]
            self.assertEqual(len(stale_alerts), 1)
            self.assertEqual(stale_alerts[0]["source"], "scheduler")
            # 同一次停滞重复检查只合并计数，不刷屏新告警
            check_scheduler_stale(
                data, now=later + timedelta(minutes=5))
            alerts = collect_alerts(data)
            stale_alerts = [a for a in alerts["alerts"]
                            if a["category"] == "tick_stale"]
            self.assertEqual(len(stale_alerts), 1)
            self.assertEqual(stale_alerts[0]["occurrences"], 2)
            # 恢复 tick 后不再停滞
            record_tick_heartbeat(
                data / "agent_state.sqlite3",
                now=later + timedelta(minutes=6))
            self.assertFalse(collect_scheduler_health(
                data, now=later + timedelta(minutes=7))["stale"])

    def test_health_check_scheduler_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "agents.json").write_text(
                (ROOT / "config" / "agents.json").read_text(
                    encoding="utf-8"), encoding="utf-8")
            data = root / "data"
            data.mkdir()
            # 从未 tick：调度项 ok 不扣分
            health = collect_health(root, data)
            item = [c for c in health["checks"]
                    if c["name"] == "调度心跳"][0]
            self.assertEqual(item["status"], "ok")
            # 曾经 tick 且停滞（真实时钟下 2 小时前）：warn
            record_tick_heartbeat(
                data / "agent_state.sqlite3",
                now=datetime.now().astimezone()
                - timedelta(hours=2))
            health = collect_health(root, data)
            item = [c for c in health["checks"]
                    if c["name"] == "调度心跳"][0]
            self.assertEqual(item["status"], "warn")


class RulePackAndStaleEventTests(unittest.TestCase):
    def test_rule_pack_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            engine = RuleEngine(data / "agent_state.sqlite3",
                                root=ROOT, data_dir=data)
            first = install_default_rule_pack(engine, now=NOW)
            self.assertEqual(len(first["added"]), 3)
            self.assertEqual(first["skipped"], [])
            names = {r.name for r in engine.list_rules()}
            self.assertEqual(
                names, {"每日备份", "健康告警巡检", "队列空闲报告"})
            second = install_default_rule_pack(engine, now=NOW)
            self.assertEqual(second["added"], [])
            self.assertEqual(len(second["skipped"]), 3)
            self.assertEqual(len(engine.list_rules()), 3)
            # 用户改过的同名规则不被覆盖
            engine.set_enabled("每日备份", False, now=NOW)
            install_default_rule_pack(engine, now=NOW)
            self.assertFalse(engine.get_rule("每日备份").enabled)

    def test_scheduler_stale_rule_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            engine = RuleEngine(data / "agent_state.sqlite3",
                                root=ROOT, data_dir=data)
            engine.add_rule(
                "调度停滞通知", "scheduler_stale", "notify_alert",
                condition={"stale_after_seconds": 1800},
                params={"message": "调度器停滞，请检查计划任务",
                        "severity": "warning"},
                cooldown_seconds=3600, daily_limit=5, now=NOW)
            # 从未 tick：不触发
            self.assertEqual(engine.tick(now=NOW), [])
            record_tick_heartbeat(
                data / "agent_state.sqlite3", now=NOW)
            # 刚 tick：不触发
            self.assertEqual(
                engine.tick(now=NOW + timedelta(minutes=10)), [])
            # 停滞超阈值：触发通知
            results = engine.tick(now=NOW + timedelta(minutes=45))
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["status"], "executed")
            alerts = collect_alerts(data)
            self.assertTrue(any(
                a["source"] == "rules" for a in alerts["alerts"]))


class CliAndDashboardTests(unittest.TestCase):
    def _run(self, *args, cwd=ROOT):
        return subprocess.run(
            [sys.executable, *args], cwd=cwd, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=120)

    def test_cli_scripts_status_rule_pack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            proc = self._run(
                "tools/scheduler_setup.py", "--root", str(root),
                "--data-dir", str(data), "scripts")
            self.assertEqual(proc.returncode, 0, proc.stdout
                             + proc.stderr)
            self.assertIn("未执行、未安装", proc.stdout)
            self.assertTrue(
                (data / "install_scheduler_task.ps1").is_file())
            self.assertTrue(
                (data / "uninstall_scheduler_task.ps1").is_file())
            proc = self._run(
                "tools/scheduler_setup.py", "--root", str(root),
                "--data-dir", str(data), "status", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"],
                             "never")
            for _ in range(2):
                proc = self._run(
                    "tools/scheduler_setup.py", "--root", str(root),
                    "--data-dir", str(data), "rule-pack")
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("跳过", proc.stdout)

    def test_dashboard_and_console_scheduler_section(self):
        import dashboard as dashboard_tool
        from xg_platform.local_console import collect_overview
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            record_tick_heartbeat(
                data / "agent_state.sqlite3",
                now=datetime.now().astimezone(),
                detail="到期任务 1 个，失败 0 个")
            board = dashboard_tool.collect_dashboard(data)
            self.assertEqual(board["scheduler"]["status"], "ok")
            page = dashboard_tool.render_html(board)
            self.assertIn("调度健康 SCHEDULER", page)
            self.assertIn("上次 tick", page)
            overview = collect_overview(ROOT, data)
            self.assertEqual(overview["scheduler"]["status"], "ok")
            from xg_platform.local_console import _PAGE
            self.assertIn("sec-scheduler", _PAGE)
            self.assertIn("调度健康 SCHEDULER", _PAGE)


if __name__ == "__main__":
    unittest.main()
