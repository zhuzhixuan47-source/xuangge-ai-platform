"""v0.8 自动化深化测试：规则链防环、日历投影、效果评估。

全离线、零成本；CLI 子进程 encoding=utf-8，sqlite closing。
"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.agent_scheduler import AgentScheduler
from xg_platform.automation_deepening import (
    analyze_rule_chains, build_schedule_calendar,
    collect_rule_chains, evaluate_automation_effectiveness,
    format_effectiveness, format_rule_chains,
    format_schedule_calendar)
from xg_platform.automation_rules import (
    MAX_CHAIN_DEPTH, RuleEngine, RuleError, validate_condition)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


class AutomationDeepeningTests(unittest.TestCase):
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

    def _notify(self, name, event, condition=None, **kw):
        return self.engine.add_rule(
            name, event, "notify_alert", condition=condition or {},
            params={"message": f"{name}触发"},
            cooldown_seconds=60, now=NOW, **kw)

    # ------------------------------------------------------ 规则链
    def test_chain_propagates_same_tick_regardless_of_order(self):
        # 先加下游、后加上游：拓扑排序保证同 tick 逐级传播。
        self._notify("下游报告", "rule_executed",
                     {"source_rule": "上游巡检"})
        self._notify("上游巡检", "queue_idle")
        results = self.engine.tick(now=NOW)
        by_name = {r["name"]: r for r in results}
        self.assertEqual(by_name["上游巡检"]["status"], "executed")
        self.assertEqual(by_name["上游巡检"]["chain_depth"], 0)
        self.assertEqual(by_name["下游报告"]["status"], "executed")
        self.assertEqual(by_name["下游报告"]["chain_depth"], 1)
        self.assertEqual(by_name["上游巡检"]["chain_id"],
                         by_name["下游报告"]["chain_id"])
        executions = self.engine.executions()
        child = [e for e in executions
                 if e["event_type"] == "rule_executed"][0]
        self.assertEqual(child["parent_execution_id"],
                         by_name["上游巡检"]["execution_id"])
        # 水位：重复 tick 不再触发链
        self.assertEqual(self.engine.tick(now=NOW), [])

    def test_chain_condition_validation_and_self_never_triggers(self):
        self.assertEqual(
            validate_condition("rule_executed", {}),
            {"status": "executed"})
        with self.assertRaises(RuleError):
            validate_condition("rule_executed", {"status": "skipped"})
        with self.assertRaises(RuleError):
            validate_condition("rule_executed",
                               {"source_rule": "x" * 81})
        with self.assertRaises(RuleError):
            validate_condition("rule_executed", {"shell": "id"})
        # 通配链规则：自己执行后不触发自己
        self._notify("通配链", "rule_executed")
        self._notify("链根", "queue_idle")
        first = self.engine.tick(now=NOW)
        self.assertEqual(
            {r["name"]: r["status"] for r in first},
            {"链根": "executed", "通配链": "executed"})
        # 下一 tick：通配链最新上游是链根（已消费水位）或自己
        # （排除），不得自触发再跑
        second = self.engine.tick(now=NOW + timedelta(hours=2))
        self.assertNotIn("通配链",
                         [r["name"] for r in second
                          if r["status"] == "executed"])

    def test_chain_cycle_bounded_by_visited(self):
        # 两条通配链规则互为上游成环：同链每条只执行一次，
        # 之后 skipped_chain_cycle 有界终止，不无限循环。
        self._notify("链甲", "rule_executed")
        self._notify("链乙", "rule_executed")
        self._notify("链根", "queue_idle")
        first = self.engine.tick(now=NOW)
        executed = [r["name"] for r in first
                    if r["status"] == "executed"]
        self.assertEqual(sorted(executed), ["链乙", "链根", "链甲"])
        second = self.engine.tick(now=NOW + timedelta(hours=2))
        statuses = {r["name"]: r["status"] for r in second}
        # 甲/乙先后随机：后执行者先撞防环，任一 skipped 即可
        self.assertIn("skipped_chain_cycle", statuses.values())
        self.assertNotIn("executed",
                         [r["status"] for r in second])
        # 再 tick 不刷屏：同事件同跳过只记一次
        before = len(self.engine.executions(limit=50))
        self.engine.tick(now=NOW + timedelta(hours=4))
        after = len(self.engine.executions(limit=50))
        self.assertLessEqual(after - before, 1)
        analysis = collect_rule_chains(self.data)
        self.assertTrue(any("通配" in w
                            for w in analysis["warnings"]))

    def test_chain_depth_cap(self):
        self._notify("链根", "queue_idle")
        prev = "链根"
        for i in range(1, MAX_CHAIN_DEPTH + 2):
            self._notify(f"链{i}", "rule_executed",
                         {"source_rule": prev})
            prev = f"链{i}"
        results = self.engine.tick(now=NOW)
        by_name = {r["name"]: r for r in results}
        self.assertEqual(
            by_name[f"链{MAX_CHAIN_DEPTH}"]["status"], "executed")
        self.assertEqual(
            by_name[f"链{MAX_CHAIN_DEPTH}"]["chain_depth"],
            MAX_CHAIN_DEPTH)
        over = by_name[f"链{MAX_CHAIN_DEPTH + 1}"]
        self.assertEqual(over["status"], "skipped_chain_depth")
        self.assertEqual(over["chain_depth"], MAX_CHAIN_DEPTH + 1)

    def test_chain_failed_status_and_missing_upstream(self):
        def boom(rule, event_key, detail):
            if rule.name == "会失败":
                raise RuntimeError("boom")
            return "ok"

        engine = RuleEngine(self.db, root=self.root,
                            data_dir=self.data, action_runner=boom)
        engine.add_rule("失败后通知", "rule_executed", "notify_alert",
                        condition={"source_rule": "会失败",
                                   "status": "failed"},
                        params={"message": "上游失败了"},
                        cooldown_seconds=60, now=NOW)
        engine.add_rule("会失败", "queue_idle", "notify_alert",
                        params={"message": "x"},
                        cooldown_seconds=60, now=NOW)
        results = engine.tick(now=NOW)
        by_name = {r["name"]: r["status"] for r in results}
        self.assertEqual(by_name["会失败"], "failed")
        self.assertEqual(by_name["失败后通知"], "executed")
        # 上游不存在：分析警告 + 永不触发
        self._notify("孤儿链", "rule_executed",
                     {"source_rule": "不存在的规则"})
        analysis = collect_rule_chains(self.data)
        self.assertTrue(any("不存在" in w
                            for w in analysis["warnings"]))
        self.assertIn("孤儿链", format_rule_chains(analysis))

    def test_analyze_rule_chains_cycle_and_longest(self):
        def rule(rid, name, source=None):
            cond = {"status": "executed"}
            if source:
                cond["source_rule"] = source
            return {"rule_id": rid, "name": name,
                    "event_type": "rule_executed", "condition": cond}

        rules = [
            {"rule_id": "r0", "name": "根", "event_type": "queue_idle",
             "condition": {}},
            rule("r1", "一", "根"), rule("r2", "二", "一"),
            rule("r3", "三", "二"),
            rule("ra", "环甲", "环乙"), rule("rb", "环乙", "环甲"),
        ]
        data = analyze_rule_chains(rules)
        self.assertTrue(data["has_cycle"])
        self.assertEqual(len(data["cycles"]), 1)
        self.assertIn("环甲", data["cycles"][0])
        self.assertEqual(data["longest_chain_nodes"], 4)
        self.assertEqual(data["chain_rules"], 5)
        self.assertEqual(analyze_rule_chains([])["edges"], [])

    def test_legacy_executions_table_migrated(self):
        legacy_db = self.data / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_db)) as db:
            db.execute(
                "CREATE TABLE rule_executions ("
                "execution_id TEXT PRIMARY KEY, rule_id TEXT NOT NULL,"
                " at TEXT NOT NULL, event_type TEXT NOT NULL,"
                " event_key TEXT NOT NULL, action_type TEXT NOT NULL,"
                " status TEXT NOT NULL,"
                " detail TEXT NOT NULL DEFAULT '')")
            db.execute(
                "INSERT INTO rule_executions VALUES "
                "('exec-old','rule-x',?,'queue_idle','idle:1',"
                "'notify_alert','executed','旧记录')",
                (NOW.isoformat(),))
            db.commit()
        engine = RuleEngine(legacy_db, root=self.root,
                            data_dir=self.data)
        rows = engine.executions()
        self.assertEqual(rows[0]["execution_id"], "exec-old")
        self.assertIsNone(rows[0]["chain_id"])
        self.assertEqual(rows[0]["chain_depth"], 0)

    # ------------------------------------------------------ 日历
    def test_calendar_projection_jobs_and_rules(self):
        scheduler = AgentScheduler(self.db)
        scheduler.add_job(
            name="每日巡检", goal="巡检",
            tool_id="project.list_directory", daily_time="09:00",
            job_id="daily-job", now=NOW)
        scheduler.add_job(
            name="每小时系统", goal="系统",
            tool_id="project.system_info", interval_seconds=3600,
            job_id="hourly-job", now=NOW)
        scheduler.add_job(
            name="停用任务", goal="x",
            tool_id="project.system_info", daily_time="10:00",
            job_id="off-job", enabled=False, now=NOW)
        self.engine.add_rule(
            "每日备份", "schedule", "create_backup",
            condition={"daily_at": "03:00"}, params={"keep": 3},
            now=NOW)
        self.engine.add_rule(
            "间隔通知", "schedule", "notify_alert",
            condition={"interval_seconds": 86400},
            params={"message": "日提醒"}, now=NOW)
        cal = build_schedule_calendar(self.data, days=3, now=NOW)
        self.assertTrue(cal["available"])
        self.assertEqual(len(cal["day_views"]), 3)
        names = [e["name"] for v in cal["day_views"]
                 for e in v["entries"]]
        # R6 M5：daily 任务 next_run 为明日 09:00，今日已过
        # 时刻不虚构投影，3 天窗口内实际发生 2 次。
        self.assertEqual(names.count("每日巡检"), 2)
        self.assertEqual(names.count("每日备份"), 3)
        self.assertEqual(names.count("停用任务"), 3)
        # 每小时任务：锚点为下次运行 13:00，窗口内 59 次
        # （间隔型不回溯投影过去发生，每日型含今日已过时刻）
        self.assertEqual(names.count("每小时系统"), 59)
        off = [e for v in cal["day_views"] for e in v["entries"]
               if e["name"] == "停用任务"]
        self.assertTrue(all(not e["enabled"] for e in off))
        self.assertIsNotNone(cal["next_upcoming"])
        self.assertIn("定时日历", format_schedule_calendar(cal))
        with self.assertRaises(ValueError):
            build_schedule_calendar(self.data, days=32, now=NOW)
        with self.assertRaises(ValueError):
            build_schedule_calendar(self.data, days=0, now=NOW)

    def test_calendar_truncation_missing_and_corrupt(self):
        missing = build_schedule_calendar(
            self.root / "nope", days=2, now=NOW)
        self.assertFalse(missing["available"])
        self.assertEqual(missing["total_entries"], 0)
        self.assertEqual(len(missing["day_views"]), 2)
        scheduler = AgentScheduler(self.db)
        scheduler.add_job(
            name="分钟任务", goal="x",
            tool_id="project.system_info", interval_seconds=60,
            job_id="minute-job", now=NOW)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "INSERT INTO scheduled_jobs VALUES "
                "('bad-job','坏任务','interval','oops',NULL,'x',"
                "'project.system_info','{}',1,?,NULL,?,NULL)",
                (NOW.isoformat(), NOW.isoformat()))
            db.commit()
        cal = build_schedule_calendar(self.data, days=31, now=NOW)
        self.assertTrue(cal["truncated"])
        self.assertLessEqual(cal["total_entries"], 2000)
        self.assertTrue(any("坏任务" in w
                            for w in cal["warnings"]))

    # ------------------------------------------------------ 效果评估
    def test_effectiveness_metrics_and_time_saved(self):
        self._notify("下游", "rule_executed",
                     {"source_rule": "链根"})
        self.engine.add_rule(
            "链根", "queue_idle", "create_backup",
            params={"keep": 3}, cooldown_seconds=60, now=NOW)
        self.engine.tick(now=NOW)
        scheduler = AgentScheduler(self.db)
        scheduler.add_job(
            name="巡检", goal="x", tool_id="project.system_info",
            interval_seconds=3600, job_id="job-1", now=NOW)
        with closing(sqlite3.connect(self.db)) as db:
            for i, status in enumerate(
                    ("completed", "completed", "failed")):
                db.execute(
                    "INSERT INTO scheduled_runs VALUES "
                    "(?,?,?,?,?,'',NULL,NULL)",
                    (f"run-{i}", "job-1", NOW.isoformat(),
                     NOW.isoformat(), status))
            # 窗口外旧记录不计
            db.execute(
                "INSERT INTO rule_executions (execution_id, rule_id,"
                " at, event_type, event_key, action_type, status,"
                " detail, chain_id, chain_depth,"
                " parent_execution_id) VALUES ('exec-old','rule-x',"
                "?,'queue_idle','k','notify_alert','executed','',"
                "NULL,0,NULL)",
                ((NOW - timedelta(days=90)).isoformat(),))
            db.commit()
        data = evaluate_automation_effectiveness(
            self.data, days=30, now=NOW)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["rules"]["triggers"], 2)
        self.assertEqual(data["rules"]["executed"], 2)
        self.assertEqual(data["rules"]["success_rate"], 1.0)
        self.assertEqual(data["chains"]["chains"], 1)
        self.assertEqual(data["chains"]["chained_executions"], 1)
        self.assertEqual(data["chains"]["max_depth"], 1)
        self.assertEqual(data["scheduled_jobs"]["completed"], 2)
        self.assertEqual(data["scheduled_jobs"]["failed"], 1)
        saved = data["time_saved_estimate"]
        # 备份 10 + 通知 2 + 定时完成 2*10 - 失败处理 5 = 27
        self.assertEqual(saved["net_minutes"], 27)
        self.assertTrue(saved["estimate"])
        self.assertIn("节省时间估算", format_effectiveness(data))
        # 自定义假设覆盖
        custom = evaluate_automation_effectiveness(
            self.data, days=30, now=NOW,
            manual_minutes={"create_backup": 60})
        self.assertEqual(
            custom["time_saved_estimate"]["net_minutes"], 77)
        with self.assertRaises(ValueError):
            evaluate_automation_effectiveness(
                self.data, days=30, now=NOW,
                manual_minutes={"shell": 5})
        with self.assertRaises(ValueError):
            evaluate_automation_effectiveness(
                self.data, days=366, now=NOW)

    def test_effectiveness_empty_insufficient_data(self):
        data = evaluate_automation_effectiveness(
            self.root / "nope", days=7, now=NOW)
        self.assertEqual(data["status"], "insufficient_data")
        self.assertIsNone(data["rules"]["success_rate"])
        self.assertEqual(
            data["time_saved_estimate"]["net_minutes"], 0)

    # ------------------------------------------------------ CLI
    def test_cli_chain_calendar_effectiveness(self):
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
        chained = run("add", "--name", "备份后报告", "--event",
                      "rule_executed", "--source-rule", "每日备份",
                      "--action", "generate_report")
        self.assertEqual(chained.returncode, 0, chained.stderr)
        bad = run("add", "--name", "坏链", "--event",
                  "rule_executed", "--chain-status", "skipped",
                  "--action", "notify_alert", "--message", "x")
        self.assertEqual(bad.returncode, 2)
        chains = run("chains", "--json")
        self.assertEqual(chains.returncode, 0, chains.stderr)
        payload = json.loads(chains.stdout)
        self.assertEqual(payload["chain_rules"], 1)
        self.assertEqual(payload["edges"][0]["from_name"], "每日备份")
        calendar = run("calendar", "--days", "2", "--json")
        self.assertEqual(calendar.returncode, 0, calendar.stderr)
        cal = json.loads(calendar.stdout)
        self.assertEqual(len(cal["day_views"]), 2)
        self.assertGreaterEqual(cal["total_entries"], 2)
        bad_days = run("calendar", "--days", "99")
        self.assertEqual(bad_days.returncode, 2)
        ticked = run("tick", "--json")
        self.assertEqual(ticked.returncode, 0, ticked.stderr)
        effect = run("effectiveness", "--days", "30")
        self.assertEqual(effect.returncode, 0, effect.stderr)
        self.assertIn("自动化效果评估", effect.stdout)
        # 只读命令不建库
        fresh = self.root / "fresh-data"
        readonly = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "rules.py"),
             "--root", str(self.root), "--data-dir", str(fresh),
             "calendar", "--json"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertEqual(readonly.returncode, 0, readonly.stderr)
        self.assertFalse((fresh / "agent_state.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
