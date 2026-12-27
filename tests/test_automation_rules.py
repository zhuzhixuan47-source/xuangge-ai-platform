"""事件驱动自动化规则测试（全离线、单步 tick、零成本）。"""
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.automation_rules import (
    RuleEngine, RuleError, collect_rules, format_rules)
from xg_platform.observability import AlertStore
from xg_platform.task_queue import TaskQueue

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AutomationRulesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        self.db = self.data / "agent_state.sqlite3"
        self.engine = RuleEngine(self.db, root=self.root,
                                 data_dir=self.data)

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_no_rules_no_execution(self):
        self.assertEqual(self.engine.tick(now=NOW), [])
        data = collect_rules(self.data)
        self.assertEqual(data["total"], 0)
        self.assertIn("尚无自动化规则", format_rules(data))
        # 缺失数据目录降级不建表
        missing = collect_rules(self.root / "nope")
        self.assertFalse(missing["available"])

    def test_alert_raised_enqueues_task_and_watermark(self):
        rule = self.engine.add_rule(
            "告警巡检", "alert_raised", "enqueue_task",
            condition={"severity": "critical"},
            params={"payload": "查看项目结构"},
            cooldown_seconds=3600, now=NOW)
        self.assertEqual(self.engine.tick(now=NOW), [])
        store = AlertStore(self.db)
        store.raise_alert(source="health", severity="warning",
                          category="health_check", message="小问题",
                          dedupe_key="health:x", now=NOW)
        self.assertEqual(self.engine.tick(now=NOW), [])  # 级别不匹配
        store.raise_alert(source="health", severity="critical",
                          category="health_check", message="审计链断裂",
                          dedupe_key="health:y", now=NOW)
        results = self.engine.tick(now=NOW)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "executed")
        queue = TaskQueue(self.db)
        tasks = queue.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].payload, "查看项目结构")
        self.assertTrue(tasks[0].source.startswith("rule:"))
        # 同事件水位：重复 tick 不再触发
        self.assertEqual(self.engine.tick(now=NOW), [])
        # 告警再次发生（occurrences+1）但冷却内跳过
        store.raise_alert(source="health", severity="critical",
                          category="health_check", message="审计链断裂",
                          dedupe_key="health:y",
                          now=NOW + timedelta(minutes=5))
        skipped = self.engine.tick(now=NOW + timedelta(minutes=5))
        self.assertEqual(skipped[0]["status"], "skipped_cooldown")
        self.assertEqual(len(queue.list_tasks()), 1)
        # 冷却过后同事件可触发
        later = self.engine.tick(now=NOW + timedelta(hours=2))
        self.assertEqual(later[0]["status"], "executed")
        self.assertEqual(len(queue.list_tasks()), 2)
        self.assertEqual(
            self.engine.get_rule(rule.rule_id).trigger_count, 2)
        statuses = [e["status"] for e in self.engine.executions()]
        self.assertIn("skipped_cooldown", statuses)

    def test_schedule_cooldown_and_daily_limit(self):
        self.engine.add_rule(
            "间隔通知", "schedule", "notify_alert",
            condition={"interval_seconds": 300},
            params={"message": "定时提醒"},
            cooldown_seconds=60, daily_limit=1, now=NOW)
        self.assertEqual(self.engine.tick(now=NOW), [])  # 未到期
        first = self.engine.tick(now=NOW + timedelta(seconds=300))
        self.assertEqual(first[0]["status"], "executed")
        alerts = AlertStore(self.db).list_alerts()
        self.assertEqual(alerts[0]["source"], "rules")
        # 冷却已过但每日上限 1：跳过且不更新水位
        second = self.engine.tick(now=NOW + timedelta(seconds=900))
        self.assertEqual(second[0]["status"], "skipped_daily_limit")
        # 次日恢复触发
        third = self.engine.tick(now=NOW + timedelta(days=1))
        self.assertEqual(third[0]["status"], "executed")

    def test_daily_schedule(self):
        self.engine.add_rule(
            "每日备份", "schedule", "notify_alert",
            condition={"daily_at": "03:00"},
            params={"message": "凌晨三点"}, now=NOW)
        # NOW 是 12:00 UTC，已过 03:00 -> 触发一次
        self.assertEqual(self.engine.tick(now=NOW)[0]["status"],
                         "executed")
        self.assertEqual(
            self.engine.tick(now=NOW + timedelta(hours=3)), [])
        nxt = self.engine.tick(now=NOW + timedelta(days=1))
        self.assertEqual(nxt[0]["status"], "executed")

    def test_privileged_actions_and_params_rejected(self):
        for action in ("shell", "write_file", "okx_order",
                       "restore_backup", "approve_write",
                       "delete_file"):
            with self.assertRaises(RuleError):
                self.engine.add_rule("x", "queue_idle", action,
                                     params={}, now=NOW)
        with self.assertRaises(RuleError):  # 入队写意图
            self.engine.add_rule(
                "x", "queue_idle", "enqueue_task",
                params={"payload": "帮我删除文件 README.md"}, now=NOW)
        with self.assertRaises(RuleError):  # 入队交易意图
            self.engine.add_rule(
                "x", "queue_idle", "enqueue_task",
                params={"payload": "BTC 下单做多"}, now=NOW)
        with self.assertRaises(RuleError):  # 伪造 critical
            self.engine.add_rule(
                "x", "queue_idle", "notify_alert",
                params={"message": "hi", "severity": "critical"},
                now=NOW)
        with self.assertRaises(RuleError):  # 报告路径越界
            self.engine.add_rule(
                "x", "queue_idle", "generate_report",
                params={"output_path": "config/evil.md"}, now=NOW)
        with self.assertRaises(RuleError):  # 未知事件
            self.engine.add_rule("x", "price_pump", "notify_alert",
                                 params={"message": "hi"}, now=NOW)
        with self.assertRaises(RuleError):  # 条件未知字段
            self.engine.add_rule(
                "x", "health_below", "notify_alert",
                condition={"threshold": 80, "shell": "id"},
                params={"message": "hi"}, now=NOW)
        with self.assertRaises(RuleError):  # 冷却下限防风暴
            self.engine.add_rule(
                "x", "queue_idle", "notify_alert",
                params={"message": "hi"}, cooldown_seconds=1, now=NOW)
        with self.assertRaises(RuleError):  # 每日上限
            self.engine.add_rule(
                "x", "queue_idle", "notify_alert",
                params={"message": "hi"}, daily_limit=10000, now=NOW)
        self.assertEqual(self.engine.list_rules(), [])

    def test_tampered_rule_rejected_at_tick(self):
        rule = self.engine.add_rule(
            "空闲通知", "queue_idle", "notify_alert",
            params={"message": "队列空了"}, now=NOW)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "UPDATE automation_rules SET action_type='shell', "
                "params_json=? WHERE rule_id=?",
                (json.dumps({"command": "id"}), rule.rule_id))
            db.commit()
        results = self.engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "rejected_invalid")
        self.assertEqual(AlertStore(self.db).list_alerts(), [])

    def test_task_failed_and_queue_idle_events(self):
        queue = TaskQueue(self.db)
        queue.submit("查看系统信息", source="test", now=NOW)
        self.engine.add_rule(
            "失败通知", "task_failed", "notify_alert",
            params={"message": "有任务失败了"}, now=NOW)
        self.engine.add_rule(
            "空闲通知", "queue_idle", "notify_alert",
            params={"message": "队列空闲"}, now=NOW)
        # 队列有任务：空闲不触发；无失败：失败不触发
        self.assertEqual(self.engine.tick(now=NOW), [])
        outcome = queue.tick(
            lambda task: {"status": "failed", "summary": "boom"},
            now=NOW)
        self.assertEqual(outcome.status, "failed")
        results = self.engine.tick(now=NOW + timedelta(minutes=1))
        statuses = {r["name"]: r["status"] for r in results}
        self.assertEqual(statuses["失败通知"], "executed")
        self.assertEqual(statuses["空闲通知"], "executed")
        # 规则自产告警不触发 alert_raised（防自循环）
        # 只盯 automation 类别：该类别告警全由规则自产
        # （source=rules），被排除后永不触发，防自循环。
        self.engine.add_rule(
            "告警再通知", "alert_raised", "notify_alert",
            condition={"category": "automation"},
            params={"message": "又来告警"}, now=NOW)
        results = self.engine.tick(now=NOW + timedelta(hours=2))
        self.assertNotIn("告警再通知",
                         [r["name"] for r in results
                          if r["status"] == "executed"])

    def test_health_below_backup_and_report_actions(self):
        # 健康分：临时根无配置 -> 低于 100，触发备份
        self.engine.add_rule(
            "健康备份", "health_below", "create_backup",
            condition={"threshold": 100}, params={"keep": 3},
            now=NOW)
        results = self.engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "executed")
        backups = list((self.data / "backups").glob("*.zip"))
        self.assertEqual(len(backups), 1)
        # 报告动作走审批门：无始终允许策略 -> pending 不落盘
        self.engine.add_rule(
            "空闲报告", "queue_idle", "generate_report",
            params={}, now=NOW)
        results = self.engine.tick(now=NOW + timedelta(minutes=1))
        report = [r for r in results if r["name"] == "空闲报告"][0]
        # R6：审批 pending 不是 executed，不计成功不传播链。
        self.assertEqual(report["status"], "pending_approval")
        self.assertIn("pending", report["outcome"])
        self.assertFalse(
            (self.data / "reports" / "platform_report.md").exists())

    def test_enable_disable_remove_and_duplicate_name(self):
        rule = self.engine.add_rule(
            "空闲通知", "queue_idle", "notify_alert",
            params={"message": "空"}, enabled=False, now=NOW)
        self.assertEqual(self.engine.tick(now=NOW), [])  # 禁用不评估
        with self.assertRaises(RuleError):
            self.engine.add_rule(
                "空闲通知", "queue_idle", "notify_alert",
                params={"message": "空"}, now=NOW)
        self.engine.set_enabled(rule.rule_id, True, now=NOW)
        self.assertEqual(self.engine.tick(now=NOW)[0]["status"],
                         "executed")
        self.engine.remove_rule("空闲通知")
        self.assertEqual(self.engine.list_rules(), [])
        with self.assertRaises(RuleError):
            self.engine.remove_rule("不存在")

    def test_chat_rules_command_and_tick_all(self):
        from xg_platform.agent_chat import build_chat_service
        service = build_chat_service(
            root=ROOT, data_dir=self.data,
            registry_path=ROOT / "config" / "agents.json")
        self.assertIn("尚无自动化规则",
                      service.handle_command("/rules"))
        self.assertIn("/rules", service.handle_command("/help"))
        service.rules.add_rule(
            "空闲入队", "queue_idle", "enqueue_task",
            params={"payload": "查看项目结构"}, now=NOW)
        self.assertIn("空闲入队", service.handle_command("/rules"))
        result = service.tick_all(now=NOW)
        self.assertEqual(result["rules"][0]["status"], "executed")
        # 规则入队的任务同一格被队列消费
        self.assertIsNotNone(result["queue"])
        self.assertEqual(result["queue"].status, "done")

    def test_cli_add_list_tick_and_dashboard(self):
        def run(*args):
            return subprocess.run(
                [sys.executable, str(ROOT / "tools" / "rules.py"),
                 "--root", str(self.root),
                 "--data-dir", str(self.data), *args],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)

        added = run("add", "--name", "每日备份", "--event",
                    "schedule", "--daily-at", "03:00",
                    "--action", "create_backup")
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertIn("规则已添加", added.stdout)
        rejected = run("add", "--name", "坏规则", "--event",
                       "queue_idle", "--action", "shell")
        self.assertEqual(rejected.returncode, 2)
        listed = run("list", "--json")
        data = json.loads(listed.stdout)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["enabled_count"], 1)
        ticked = run("tick", "--json")
        self.assertEqual(ticked.returncode, 0, ticked.stderr)
        # 真实当前时间是否过 03:00 不定：只验结构与无崩溃
        self.assertIn("results", json.loads(ticked.stdout))
        disabled = run("disable", "每日备份")
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertIn("已禁用", disabled.stdout)
        dashboard = _load_dashboard()
        html = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        self.assertIn("自动化规则 RULES", html)
        self.assertIn("每日备份", html)


if __name__ == "__main__":
    unittest.main()
