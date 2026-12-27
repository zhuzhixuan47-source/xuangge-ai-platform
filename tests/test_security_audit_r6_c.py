"""安全审计 R6 C 路回归：calendar/effectiveness/chains。

覆盖 M1 sqlite URI 转义、M2 失败不洗白、M3 无界读取、
M4 损坏行不崩溃、M5 calendar 定义复验、L1-L5 低危打包。
全离线零成本；CLI 子进程 encoding=utf-8，sqlite closing。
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

from xg_platform.acceptance import _r5_report_structured
from xg_platform.automation_deepening import (
    MAX_OCCURRENCES_TOTAL, MAX_PER_RULE_ROWS, analyze_rule_chains,
    build_schedule_calendar, collect_rule_chains,
    evaluate_automation_effectiveness, format_effectiveness,
    format_rule_chains, format_schedule_calendar)
from xg_platform.doctor import collect_doctor

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
STAMP = NOW.isoformat()

SCHEMA = """
CREATE TABLE scheduled_jobs (
    job_id TEXT PRIMARY KEY, name TEXT, schedule_type TEXT,
    interval_seconds INTEGER, daily_time TEXT, goal TEXT,
    tool_id TEXT, arguments_json TEXT, enabled INTEGER,
    created_at TEXT, last_run_at TEXT, next_run_at TEXT,
    last_status TEXT);
CREATE TABLE scheduled_runs (
    run_id TEXT PRIMARY KEY, job_id TEXT, started_at TEXT,
    finished_at TEXT, status TEXT, summary TEXT,
    audit_id TEXT, verdict TEXT);
CREATE TABLE automation_rules (
    rule_id TEXT PRIMARY KEY, name TEXT, event_type TEXT,
    condition_json TEXT, action_type TEXT, params_json TEXT,
    enabled INTEGER, cooldown_seconds INTEGER,
    daily_limit INTEGER, created_at TEXT, updated_at TEXT,
    last_triggered_at TEXT, last_event_key TEXT,
    trigger_count INTEGER);
CREATE TABLE rule_executions (
    execution_id TEXT PRIMARY KEY, rule_id TEXT, at TEXT,
    event_type TEXT, event_key TEXT, action_type TEXT,
    status TEXT, detail TEXT, chain_id TEXT,
    chain_depth INTEGER, parent_execution_id TEXT);
"""


class R6CTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        self.db = self.data / "agent_state.sqlite3"
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript(SCHEMA)
            db.commit()

    def tearDown(self):
        self._tmp.cleanup()

    def _exec(self, sql, params=()):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(sql, params)
            db.commit()

    def _job(self, job_id="job-1", name="巡检", schedule_type="daily",
             interval=None, daily="09:00",
             tool="project.system_info", enabled=1,
             next_run=STAMP):
        self._exec(
            "INSERT INTO scheduled_jobs VALUES "
            "(?,?,?,?,?,'目标',?,'{}',?,?,NULL,?,NULL)",
            (job_id, name, schedule_type, interval, daily, tool,
             enabled, STAMP, next_run))

    def _rule(self, rule_id="rule-1", name="备份",
              event="schedule", condition='{"daily_at": "03:00"}',
              action="create_backup", enabled=1, cooldown=3600,
              daily_limit=10, created=STAMP, last=None):
        self._exec(
            "INSERT INTO automation_rules VALUES "
            "(?,?,?,?,?,'{}',?,?,?,?,?,?,NULL,0)",
            (rule_id, name, event, condition, action, enabled,
             cooldown, daily_limit, created, created, last))

    def _execution(self, eid, status, action="notify_alert",
                   rule_id="rule-1", at=STAMP, event_key=None,
                   chain_id=None, depth=0):
        self._exec(
            "INSERT INTO rule_executions VALUES "
            "(?,?,?,'schedule',?,?,?,'',?,?,NULL)",
            (eid, rule_id, at, event_key or f"key:{eid}", action,
             status, chain_id, depth))

    def _run(self, rid, status, started=STAMP):
        self._exec(
            "INSERT INTO scheduled_runs VALUES "
            "(?,'job-1',?,?,?,'',NULL,NULL)",
            (rid, started, started, status))

    # ---------------------------------------------------------- M1
    def test_m1_sqlite_uri_escaping_special_path(self):
        # ? 不能作 Windows 文件名；#/%/空格同为 URI 特殊字符
        special = self.root / "da#ta%x y" / "data"
        special.mkdir(parents=True)
        with closing(sqlite3.connect(
                special / "agent_state.sqlite3")) as db:
            db.executescript(SCHEMA)
            db.execute(
                "INSERT INTO scheduled_jobs VALUES "
                "('job-1','特殊路径任务','daily',NULL,'09:00','x',"
                "'project.system_info','{}',1,?,NULL,?,NULL)",
                (STAMP, STAMP))
            db.execute(
                "INSERT INTO rule_executions VALUES "
                "('e1','rule-1',?,'schedule','k','notify_alert',"
                "'executed','',NULL,0,NULL)", (STAMP,))
            db.commit()
        before = sorted(p.name for p in self.root.iterdir())
        calendar = build_schedule_calendar(special, days=2, now=NOW)
        self.assertTrue(calendar["available"])
        self.assertEqual(calendar["total_entries"], 2)
        effect = evaluate_automation_effectiveness(
            special, days=7, now=NOW)
        self.assertTrue(effect["available"])
        self.assertEqual(effect["rules"]["executed"], 1)
        chains = collect_rule_chains(special)
        self.assertTrue(chains["available"])
        # 不在截断路径处创建外部文件
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir()), before)

    def test_m1_empty_db_tables_missing_warning(self):
        empty = self.root / "empty-data"
        empty.mkdir()
        with closing(sqlite3.connect(
                empty / "agent_state.sqlite3")) as db:
            db.execute("CREATE TABLE t (x INTEGER)")
            db.commit()
        calendar = build_schedule_calendar(empty, days=2, now=NOW)
        self.assertFalse(calendar["available"])
        self.assertTrue(any("表皆缺失" in w
                            for w in calendar["warnings"]))
        effect = evaluate_automation_effectiveness(
            empty, days=7, now=NOW)
        self.assertFalse(effect["available"])
        self.assertTrue(any("表皆缺失" in w
                            for w in effect["warnings"]))
        chains = collect_rule_chains(empty)
        self.assertFalse(chains["available"])
        self.assertTrue(chains["warnings"])

    # ---------------------------------------------------------- M2
    def test_m2_failures_not_washed_to_100_percent(self):
        self._rule()
        self._execution("e-ok", "executed")
        self._execution("e-fail", "failed")
        self._execution("e-rej1", "rejected_invalid")
        self._execution("e-rej2", "rejected_invalid")
        self._execution("e-detect", "detect_failed")
        self._execution("e-skip", "skipped_cooldown")
        self._execution("e-unknown-status", "mystery")
        self._execution("e-bad-action", "executed",
                        action="shell.exec")
        self._execution("e-unknown", "unknown")
        self._execution("e-pending-approval", "pending_approval")
        stale = (NOW - timedelta(hours=3)).isoformat()
        self._execution("e-pending", "pending", at=stale)
        # 窗口外拒绝不计
        self._execution(
            "e-old", "rejected_invalid",
            at=(NOW - timedelta(days=90)).isoformat())
        self._run("r-ok", "completed")
        self._run("r-fail", "failed")
        self._run("r-blocked", "blocked")
        self._run("r-error", "error")
        self._run("r-other", "cancelled")
        self._run("r-running-stale", "running", started=stale)
        self._run("r-running", "running")
        data = evaluate_automation_effectiveness(
            self.data, days=30, now=NOW)
        rules = data["rules"]
        # 分母 = 成功1+失败1+拒绝2+检测1+未知1+非法动作1+unknown1
        self.assertEqual(rules["attempts"], 8)
        self.assertEqual(rules["executed"], 1)
        self.assertEqual(rules["success_rate"], 0.125)
        self.assertEqual(rules["rejected_invalid"], 2)
        self.assertEqual(rules["detect_failed"], 1)
        self.assertEqual(rules["skipped_total"], 1)
        self.assertEqual(rules["pending"], 1)
        self.assertEqual(rules["pending_stale"], 1)
        self.assertEqual(rules["pending_approval"], 1)
        jobs = data["scheduled_jobs"]
        self.assertEqual(jobs["terminal"], 5)
        self.assertEqual(jobs["failed_like"], 4)
        self.assertEqual(jobs["success_rate"], 0.2)
        self.assertEqual(jobs["running"], 2)
        self.assertEqual(jobs["running_stale"], 1)
        saved = data["time_saved_estimate"]
        # 毛 = 通知2 + 定时完成10；失败类 7 规则 + 4 定时 = 11*5
        self.assertEqual(saved["gross_minutes"], 12)
        self.assertEqual(saved["failure_handling_minutes"], 55)
        self.assertEqual(saved["net_minutes"], -43)
        text = format_effectiveness(data)
        for marker in ("拒绝无效 2", "检测失败 1", "blocked 1",
                       "error 1", "疑似卡死", "pending"):
            self.assertIn(marker, text)
        day = data["rules"]["executions_by_day"]["2026-12-26"]
        self.assertEqual(day["executed"], 1)
        self.assertEqual(day["rejected_invalid"], 2)
        self.assertEqual(
            data["rules"]["executions_per_day"]["2026-12-26"], 8)

    # ---------------------------------------------------------- M3
    def test_m3_calendar_source_and_total_budget(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.executemany(
                "INSERT INTO scheduled_jobs VALUES "
                "(?,'任务','daily',NULL,'09:00','x',"
                "'project.system_info','{}',1,?,NULL,?,NULL)",
                [(f"job-{i}", STAMP, STAMP) for i in range(250)])
            db.commit()
        calendar = build_schedule_calendar(self.data, days=7, now=NOW)
        self.assertTrue(calendar["truncated"])
        self.assertLessEqual(calendar["total_entries"],
                             MAX_OCCURRENCES_TOTAL)
        self.assertTrue(any("源数量" in w
                            for w in calendar["warnings"]))
        # 总量预算：分钟级任务 31 天不超总量
        self._exec("DELETE FROM scheduled_jobs")
        with closing(sqlite3.connect(self.db)) as db:
            db.executemany(
                "INSERT INTO scheduled_jobs VALUES "
                "(?,'分钟任务','interval',60,NULL,'x',"
                "'project.system_info','{}',1,?,NULL,?,NULL)",
                [(f"min-{i}", STAMP, STAMP) for i in range(10)])
            db.commit()
        calendar = build_schedule_calendar(
            self.data, days=31, now=NOW)
        self.assertTrue(calendar["truncated"])
        self.assertEqual(calendar["total_entries"],
                         MAX_OCCURRENCES_TOTAL)

    def test_m3_huge_name_and_per_rule_cap(self):
        self._job(name="x" * 200_000)
        calendar = build_schedule_calendar(self.data, days=2, now=NOW)
        self.assertEqual(calendar["invalid_count"], 1)
        self.assertEqual(calendar["total_entries"], 0)
        self.assertLess(
            len(json.dumps(calendar, ensure_ascii=False)), 20000)
        with closing(sqlite3.connect(self.db)) as db:
            db.executemany(
                "INSERT INTO rule_executions VALUES "
                "(?,?,?,'schedule',?,'notify_alert','executed','',"
                "NULL,0,NULL)",
                [(f"e{i}", f"rule-{i}", STAMP, f"k{i}")
                 for i in range(150)])
            db.commit()
        effect = evaluate_automation_effectiveness(
            self.data, days=30, now=NOW)
        self.assertEqual(effect["rules"]["executed"], 150)
        self.assertEqual(len(effect["rules"]["per_rule"]),
                         MAX_PER_RULE_ROWS)
        self.assertEqual(effect["rules"]["per_rule_total"], 150)
        self.assertTrue(effect["rules"]["per_rule_truncated"])
        # 大量行 SQL 聚合计数准确（不全表加载）
        with closing(sqlite3.connect(self.db)) as db:
            db.executemany(
                "INSERT INTO rule_executions VALUES "
                "(?,'rule-1',?,'schedule',?,'notify_alert',"
                "'failed','',NULL,0,NULL)",
                [(f"f{i}", STAMP, f"fk{i}") for i in range(5000)])
            db.commit()
        effect = evaluate_automation_effectiveness(
            self.data, days=30, now=NOW)
        self.assertEqual(effect["rules"]["failed"], 5000)

    # ---------------------------------------------------------- M4
    def test_m4_corrupt_rows_do_not_crash(self):
        deep = "[" * 3000 + "]" * 3000
        self._rule(rule_id="deep", name="深嵌套",
                   condition='{"daily_at": ' + deep + "}")
        self._job(job_id="huge-interval", name="极端间隔",
                  schedule_type="interval", interval=10 ** 18,
                  daily=None)
        self._job(job_id="blob-name", name=sqlite3.Binary(b"\xff\xfe"))
        calendar = build_schedule_calendar(self.data, days=2, now=NOW)
        self.assertEqual(calendar["invalid_count"], 3)
        self.assertEqual(calendar["total_entries"], 0)
        # BLOB 规则名：chains 收集与分析不崩溃
        self._rule(rule_id="blob-rule",
                   name=sqlite3.Binary(b"\xff\xfe\x00name"),
                   event="rule_executed",
                   condition='{"source_rule": "备份"}')
        chains = collect_rule_chains(self.data)
        self.assertTrue(chains["available"])
        json.dumps(chains, ensure_ascii=False)
        # per_rule BLOB 名称排序不 TypeError
        self._execution("e-blob", "executed", rule_id="blob-rule")
        effect = evaluate_automation_effectiveness(
            self.data, days=30, now=NOW)
        self.assertEqual(effect["rules"]["executed"], 1)
        json.dumps(effect, ensure_ascii=False)

    def test_m4_chain_analysis_iterative_and_capped(self):
        rules = [{"rule_id": "r0", "name": "根",
                  "event_type": "queue_idle", "condition": {}}]
        for i in range(1, 3000):
            rules.append({
                "rule_id": f"r{i}", "name": f"链{i}",
                "event_type": "rule_executed",
                "condition": {"source_rule": f"r{i - 1}"}})
        data = analyze_rule_chains(rules)  # 不 RecursionError
        self.assertTrue(data["truncated"])
        self.assertEqual(data["analyzed_rules"], 500)
        self.assertEqual(data["longest_chain_nodes"], 500)
        # BLOB 字段直接分析
        blob = analyze_rule_chains([
            {"rule_id": b"r1", "name": b"\xffname",
             "event_type": "queue_idle", "condition": {}},
            {"rule_id": "r2", "name": "下游",
             "event_type": "rule_executed",
             "condition": {"source_rule": b"r1"}}])
        json.dumps(blob, ensure_ascii=False)
        self.assertIn("下游", format_rule_chains(blob))

    def test_m4_cli_deep_json_exit_2(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "rules.py"),
             "--root", str(self.root), "--data-dir", str(self.data),
             "add", "--name", "深嵌套", "--event", "schedule",
             "--action", "notify_alert", "--message", "x",
             "--condition", "[" * 5000 + "]" * 5000],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    # ---------------------------------------------------------- M5
    def test_m5_invalid_definitions_marked_not_projected(self):
        self._job(job_id="okx-job", name="越权任务",
                  tool="okx.trade_place")
        self._job(job_id="shell-job", name="命令任务",
                  tool="shell.exec")
        self._job(job_id="enabled-2", name="启用二", enabled=2)
        self._job(job_id="enabled-text", name="启用文本",
                  enabled="false")
        self._job(job_id="daily-24", name="二十四点", daily="24:00")
        self._job(job_id="neg-interval", name="负间隔",
                  schedule_type="interval", interval=-5, daily=None)
        self._job(job_id="small-interval", name="过小间隔",
                  schedule_type="interval", interval=30, daily=None)
        self._rule(rule_id="shell-rule", name="越权规则",
                   action="shell.exec")
        self._rule(rule_id="rule-enabled-2", name="规则启用二",
                   enabled=2)
        self._rule(rule_id="rule-daily-24", name="规则二十四点",
                   condition='{"daily_at": "24:00"}')
        self._rule(rule_id="rule-neg", name="规则负间隔",
                   condition='{"interval_seconds": -5}')
        self._rule(rule_id="rule-small", name="规则过小间隔",
                   condition='{"interval_seconds": 100}')
        self._rule(rule_id="rule-cooldown", name="规则冷却坏",
                   cooldown=10)
        self._rule(rule_id="rule-limit", name="规则上限坏",
                   daily_limit=0)
        calendar = build_schedule_calendar(self.data, days=3, now=NOW)
        self.assertEqual(calendar["invalid_count"], 14)
        self.assertEqual(calendar["total_entries"], 0)
        self.assertEqual(calendar["enabled_entries"], 0)
        self.assertEqual(len(calendar["invalid_sources"]), 14)
        self.assertTrue(all(s["invalid"]
                            for s in calendar["invalid_sources"]))
        text = format_schedule_calendar(calendar)
        self.assertIn("无效定义", text)

    def test_m5_cooldown_daily_limit_cap(self):
        # interval 300s 名义 288 次/天；冷却 3600 + 每日上限 10
        # 封顶后每天至多 10 次、间距至少 3600 秒。
        created = (NOW - timedelta(days=1)).isoformat()
        self._rule(condition='{"interval_seconds": 300}',
                   cooldown=3600, daily_limit=10, created=created)
        calendar = build_schedule_calendar(self.data, days=2, now=NOW)
        entries = [e for v in calendar["day_views"]
                   for e in v["entries"]]
        self.assertLessEqual(len(entries), 20)
        for view in calendar["day_views"]:
            self.assertLessEqual(view["count"], 10)
        times = [datetime.fromisoformat(e["at"]) for e in entries]
        for prev, cur in zip(times, times[1:]):
            self.assertGreaterEqual(
                (cur - prev).total_seconds(), 3600)
        self.assertIn("每日上限 10 封顶", entries[0]["detail"])

    def test_m5_expired_anchor_single_catchup(self):
        expired = (NOW - timedelta(days=3)).isoformat()
        self._job(schedule_type="interval", interval=3600,
                  daily=None, next_run=expired)
        calendar = build_schedule_calendar(self.data, days=2, now=NOW)
        entries = [e for v in calendar["day_views"]
                   for e in v["entries"]]
        # 今天只补跑一次（12:00 占位）+ 后续每小时；不虚构
        # 今天 00:00-11:00 的错过周期。
        today = [e for e in entries if e["date"] == "2026-12-26"]
        self.assertEqual(len(today), 12)
        self.assertEqual(today[0]["time"], "12:00")
        self.assertEqual(len(entries), 36)
        # 过期定时规则同理
        self._exec("DELETE FROM scheduled_jobs")
        created = (NOW - timedelta(days=3)).isoformat()
        self._rule(condition='{"interval_seconds": 3600}',
                   cooldown=60, daily_limit=100, created=created)
        calendar = build_schedule_calendar(self.data, days=2, now=NOW)
        entries = [e for v in calendar["day_views"]
                   for e in v["entries"]]
        today = [e for e in entries if e["date"] == "2026-12-26"]
        self.assertEqual(len(today), 12)
        self.assertEqual(today[0]["time"], "12:00")

    # ---------------------------------------------------------- L1-L5
    def test_l1_format_strips_control_chars(self):
        self._job(name="巡检\x1b[31m\n伪造行")
        calendar = build_schedule_calendar(self.data, days=1, now=NOW)
        entry = calendar["day_views"][0]["entries"][0]
        self.assertNotIn("\x1b", entry["name"])
        self.assertNotIn("\n", entry["name"])
        text = format_schedule_calendar(calendar)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\n伪造行", text)

    def test_l2_naive_timestamp_utc_and_daily_tz_label(self):
        self._job(schedule_type="interval", interval=3600,
                  daily=None, next_run="2026-12-26T13:00:00")
        calendar = build_schedule_calendar(self.data, days=1, now=NOW)
        entry = calendar["day_views"][0]["entries"][0]
        self.assertEqual(entry["time"], "13:00")
        self.assertEqual(calendar["timezone"], "UTC+00:00")
        self._exec("DELETE FROM scheduled_jobs")
        self._job(daily="09:00")
        calendar = build_schedule_calendar(self.data, days=1, now=NOW)
        entry = calendar["day_views"][0]["entries"][0]
        self.assertIn("窗口时区 UTC+00:00", entry["schedule"])

    def test_l3_chain_depth_and_event_key_dedup(self):
        self._execution("e1", "executed", event_key="dup",
                        chain_id="c1", depth=2)
        self._execution("e2", "executed", event_key="dup",
                        chain_id="c1", depth=2)
        self._execution("e3", "executed", event_key="k3",
                        chain_id="c1", depth=999)
        self._execution("e4", "failed", event_key="k4", depth=-1)
        self._execution("e5", "failed", event_key="k5",
                        depth="deep")
        data = evaluate_automation_effectiveness(
            self.data, days=30, now=NOW)
        self.assertEqual(data["rules"]["executed"], 2)  # 去重后
        self.assertEqual(data["rules"]["duplicate_executions"], 1)
        self.assertEqual(data["chains"]["max_depth"], 2)
        self.assertEqual(data["chains"]["invalid_chain_depth"], 3)
        self.assertEqual(data["chains"]["chains"], 1)

    def test_l4_join_failure_fallback_and_partial_available(self):
        # automation_rules 表结构损坏：JOIN 失败降级无名称，
        # 执行统计不丢弃。
        self._exec("DROP TABLE automation_rules")
        self._exec("CREATE TABLE automation_rules (x INTEGER)")
        self._execution("e1", "executed")
        data = evaluate_automation_effectiveness(
            self.data, days=30, now=NOW)
        self.assertTrue(data["available"])
        self.assertEqual(data["rules"]["executed"], 1)
        self.assertEqual(data["rules"]["per_rule"][0]["name"],
                         "rule-1")
        self.assertTrue(any("JOIN" in w for w in data["warnings"]))
        # 日历仅一类表存在：available 以成功读表为准
        partial = self.root / "partial"
        partial.mkdir()
        with closing(sqlite3.connect(
                partial / "agent_state.sqlite3")) as db:
            db.execute(
                "CREATE TABLE scheduled_jobs ("
                "job_id TEXT, name TEXT, schedule_type TEXT,"
                " interval_seconds INTEGER, daily_time TEXT,"
                " tool_id TEXT, enabled INTEGER, next_run_at TEXT)")
            db.execute(
                "INSERT INTO scheduled_jobs VALUES "
                "('job-1','巡检','daily',NULL,'09:00',"
                "'project.system_info',1,?)", (STAMP,))
            db.commit()
        calendar = build_schedule_calendar(partial, days=1, now=NOW)
        self.assertTrue(calendar["available"])
        self.assertEqual(calendar["total_entries"], 1)
        self.assertTrue(any("automation_rules 表缺失" in w
                            for w in calendar["warnings"]))

    def test_l5_doctor_and_r5_structured(self):
        self._job(tool="okx.trade_place")
        self._execution("e1", "rejected_invalid")
        report = collect_doctor(self.root, self.data)
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertIn("自动化日历与效果", by_name)
        self.assertEqual(by_name["自动化日历与效果"]["status"],
                         "warn")
        self.assertTrue(by_name["自动化日历与效果"]["fix"])
        real = (ROOT / "docs" / "SECURITY_AUDIT_R5.md").read_text(
            encoding="utf-8")
        self.assertTrue(_r5_report_structured(real))
        scattered = "高危 3 中危 8 中危 7 中危 6 残余 86 非恒定时间"
        self.assertFalse(_r5_report_structured(scattered))

    def test_cli_calendar_effectiveness_chains_json(self):
        self._job()
        self._rule()
        self._execution("e1", "rejected_invalid")
        for command in ("calendar", "effectiveness", "chains"):
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "rules.py"),
                 "--root", str(self.root),
                 "--data-dir", str(self.data), command, "--json"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            json.loads(proc.stdout)


if __name__ == "__main__":
    unittest.main()
