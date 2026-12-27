"""v1.1 日常实用化测试：快捷模板库/晨间简报/首页数据真实化。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.daily_utility import (  # noqa: E402
    DailyUtilityError, TaskTemplate, TemplateParam,
    add_custom_template, build_morning_briefing,
    daily_utility_status, list_templates,
    remove_custom_template, render_briefing_markdown,
    render_template)
from xg_platform.local_console import collect_overview  # noqa: E402
from xg_platform.observability import AlertStore  # noqa: E402


def _seed_state(data: Path, *, now: datetime) -> None:
    data.mkdir(parents=True, exist_ok=True)
    today = now.date().isoformat()
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    with closing(sqlite3.connect(
            data / "agent_state.sqlite3")) as db:
        db.executescript("""
            CREATE TABLE agent_tasks (
                task_id TEXT PRIMARY KEY, source TEXT, goal TEXT,
                routed_agent TEXT, executor_agent TEXT,
                tool_id TEXT, status TEXT, verdict TEXT,
                summary TEXT, output_preview TEXT,
                audit_id TEXT, created_at TEXT);
            CREATE TABLE agent_goals (
                goal_id TEXT PRIMARY KEY, title TEXT,
                description TEXT, acceptance_json TEXT,
                max_steps INTEGER, max_cost_usd TEXT,
                lifetime_max_steps INTEGER,
                lifetime_max_cost_usd TEXT, status TEXT,
                steps_used INTEGER, cost_used_usd TEXT,
                verdict TEXT, summary TEXT, created_at TEXT,
                updated_at TEXT);
            CREATE TABLE task_queue (
                queue_id TEXT PRIMARY KEY, seq INTEGER,
                title TEXT, payload TEXT, priority INTEGER,
                status TEXT, source TEXT, created_at TEXT,
                updated_at TEXT, claimed_at TEXT,
                claimed_by TEXT, finished_at TEXT,
                attempts INTEGER, result_status TEXT,
                summary TEXT, output TEXT, audit_id TEXT,
                verdict TEXT, available_at TEXT);
        """)
        db.executemany(
            "INSERT INTO agent_tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [("t1", "chat", "今日巡检|注入<script>", "commander",
              "engineering", "project.list_directory", "completed",
              "PASS", "", "", "a1", f"{today}T08:00:00+08:00"),
             ("t2", "chat", "昨日失败任务", "commander",
              "engineering", None, "failed", "FAIL", "", "",
              "a2", f"{yesterday}T09:00:00+08:00"),
             ("t3", "chat", "昨日完成", "commander", "engineering",
              None, "completed", "PASS", "", "", "a3",
              f"{yesterday}T10:00:00+08:00")])
        db.execute(
            "INSERT INTO agent_goals VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("g1", "推进平台", "", "[]", 10, "1.0", 100, "10.0",
             "running", 3, "0.1", None, "",
             f"{yesterday}T08:00:00+08:00",
             f"{today}T08:30:00+08:00"))
        db.execute(
            "INSERT INTO task_queue VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("q1", 1, "排队任务", "{}", 5, "queued", "manual",
             f"{today}T08:00:00+08:00",
             f"{today}T08:00:00+08:00", None, None, None, 0,
             None, "", "", None, None, None))
        db.commit()


class TemplateLibraryTests(unittest.TestCase):
    def test_builtin_catalog_and_render_readonly(self):
        listing = list_templates()
        self.assertGreaterEqual(listing["builtin_count"], 12)
        self.assertEqual(listing["custom_count"], 0)
        rendered = render_template(
            "code_search", {"keyword": "route_task"})
        self.assertEqual(rendered["prompt"],
                         "grep 关键词「route_task」在 src")
        self.assertEqual(rendered["route_preview"]["tool_id"],
                         "project.grep_files")
        self.assertFalse(rendered["requires_approval"])
        self.assertFalse(rendered["dispatch_ready"])

    def test_render_defaults_choices_and_int_range(self):
        rendered = render_template("weekly_report",
                                   {"days": "14"})
        self.assertEqual(rendered["prompt"], "生成最近14天周报")
        self.assertEqual(rendered["params"]["days"], 14)
        rendered = render_template("project_inspection")
        self.assertIn("全部", rendered["prompt"])
        with self.assertRaises(DailyUtilityError):
            render_template("weekly_report", {"days": 0})
        with self.assertRaises(DailyUtilityError):
            render_template("weekly_report", {"days": True})
        with self.assertRaises(DailyUtilityError):
            render_template("project_inspection",
                            {"scope": "随便"})

    def test_render_rejects_unknown_missing_and_unsafe(self):
        with self.assertRaises(DailyUtilityError):
            render_template("不存在")
        with self.assertRaises(DailyUtilityError):
            render_template("code_search")  # 缺必填 keyword
        with self.assertRaises(DailyUtilityError):
            render_template("health_check", {"x": "1"})
        with self.assertRaises(DailyUtilityError):
            render_template("structure_overview",
                            {"path": "../etc"})
        with self.assertRaises(DailyUtilityError):
            render_template("structure_overview",
                            {"path": "C:/Windows"})
        with self.assertRaises(DailyUtilityError):
            render_template("document_summary",
                            {"path": "config/.env"})
        with self.assertRaises(DailyUtilityError):
            render_template("code_search",
                            {"keyword": "a「b"})
        with self.assertRaises(DailyUtilityError):
            render_template("code_search",
                            {"keyword": "a\x1b[31mb"})

    def test_report_template_requires_approval_never_dispatch(self):
        rendered = render_template("report_generate")
        self.assertTrue(rendered["requires_approval"])
        self.assertEqual(rendered["route_preview"]["action"],
                         "report")
        self.assertFalse(rendered["dispatch_ready"])

    def test_custom_template_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            template = TaskTemplate(
                "my_check", "我的巡检", "自定义", "说明",
                "巡检 {scope} 并汇报",
                (TemplateParam("scope", "范围",
                               default="全部"),),
                builtin=False)
            add_custom_template(data, template)
            listing = list_templates(data)
            self.assertEqual(listing["custom_count"], 1)
            rendered = render_template("my_check",
                                       {"scope": "健康"},
                                       data_dir=data)
            self.assertEqual(rendered["prompt"],
                             "巡检 健康 并汇报")
            self.assertFalse(rendered["builtin"])
            with self.assertRaises(DailyUtilityError):
                add_custom_template(data, template)  # 重复
            with self.assertRaises(DailyUtilityError):
                remove_custom_template(data, "health_check")
            self.assertTrue(remove_custom_template(data, "my_check"))
            self.assertFalse(remove_custom_template(data, "my_check"))

    def test_custom_template_corrupt_and_conflict_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir(parents=True)
            (data / "task_templates.json").write_text(
                "{坏了", encoding="utf-8")
            listing = list_templates(data)
            self.assertIsNotNone(listing["custom_error"])
            self.assertGreater(listing["builtin_count"], 0)
            with self.assertRaises(DailyUtilityError):
                render_template("my_check", data_dir=data)
            (data / "task_templates.json").write_text(
                json.dumps({"version": 1, "templates": [{
                    "template_id": "health_check", "title": "冒充",
                    "category": "自定义", "description": "",
                    "prompt_template": "巡检", "params": [],
                    "risk": "readonly"}]}), encoding="utf-8")
            self.assertIsNotNone(
                list_templates(data)["custom_error"])


class MorningBriefingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.now = datetime.now().astimezone().replace(
            hour=8, minute=0, second=0, microsecond=0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_briefing_aggregates_real_data(self):
        _seed_state(self.data, now=self.now)
        AlertStore(self.data / "agent_state.sqlite3").raise_alert(
            source="test", severity="critical", category="demo",
            message="磁盘|告警<script>")
        briefing = build_morning_briefing(
            ROOT, self.data, now=self.now)
        self.assertEqual(briefing["tasks"]["today"]["completed"], 1)
        self.assertEqual(
            briefing["tasks"]["yesterday"]["failed"], 1)
        self.assertEqual(briefing["goals"]["running"], 1)
        self.assertEqual(briefing["queue"]["counts"]["queued"], 1)
        self.assertEqual(
            briefing["alerts"]["critical_unacknowledged"], 1)
        self.assertEqual(briefing["data_sources"]["tasks"], "ok")
        self.assertTrue(any("critical" in s
                            for s in briefing["suggestions"]))
        markdown = render_briefing_markdown(briefing)
        self.assertIn("# 晨间简报", markdown)
        self.assertIn("磁盘\\|告警&lt;script&gt;", markdown)
        self.assertNotIn("<script>", markdown)

    def test_briefing_empty_state_honest(self):
        self.data.mkdir(parents=True)
        briefing = build_morning_briefing(
            ROOT, self.data, now=self.now)
        self.assertEqual(briefing["data_sources"]["tasks"],
                         "uninitialized")
        self.assertEqual(briefing["tasks"]["today"]["total"], 0)
        markdown = render_briefing_markdown(briefing)
        self.assertIn("暂无任务记录", markdown)
        self.assertIn("暂无自主目标", markdown)
        self.assertIn("uninitialized=尚无记录", markdown)

    def test_briefing_corrupt_db_unavailable_not_zero(self):
        self.data.mkdir(parents=True)
        (self.data / "agent_state.sqlite3").write_bytes(
            b"not a database at all" * 16)
        briefing = build_morning_briefing(
            ROOT, self.data, now=self.now)
        self.assertEqual(briefing["data_sources"]["tasks"],
                         "unavailable")
        self.assertIsNone(briefing["tasks"]["today"])
        self.assertIsNone(briefing["goals"]["counts"])
        markdown = render_briefing_markdown(briefing)
        self.assertIn("不编造数字", markdown)


class ConsoleHomeHonestyTests(unittest.TestCase):
    def test_overview_briefing_templates_and_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            overview = collect_overview(root, data)
            self.assertEqual(overview["tasks_state"],
                             "uninitialized")
            self.assertEqual(overview["home"]["today_completed"], 0)
            self.assertEqual(
                overview["home"]["data_sources"]["tasks"],
                "uninitialized")
            self.assertIn("suggestions", overview["briefing"])
            self.assertGreaterEqual(
                overview["templates"]["builtin_count"], 12)
            self.assertIsNone(
                overview["home"]["success_rate"])

    def test_overview_corrupt_db_home_none_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / "agent_state.sqlite3").write_bytes(
                b"garbage" * 64)
            (data / "agent_memory.sqlite3").write_bytes(
                b"garbage" * 64)
            overview = collect_overview(root, data)
            self.assertEqual(overview["tasks_state"],
                             "unavailable")
            self.assertIsNone(overview["home"]["today_completed"])
            self.assertIsNone(overview["home"]["in_progress"])
            self.assertIsNone(overview["memory"]["count"])
            self.assertEqual(overview["memory"]["state"],
                             "unavailable")


class DailyCliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "daily.py"),
             *args], cwd=ROOT, capture_output=True,
            encoding="utf-8", timeout=120)

    def test_cli_templates_template_briefing(self):
        result = self._run("templates")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("快捷任务模板", result.stdout)
        result = self._run("template", "weekly_report",
                           "--param", "days=14", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["prompt"], "生成最近14天周报")
        self.assertFalse(payload["dispatch_ready"])
        result = self._run("briefing", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIn("data_sources", payload)
        self.assertIn("# 晨间简报", payload["markdown"])

    def test_cli_illegal_param_exit_2(self):
        result = self._run("template", "weekly_report",
                           "--param", "days=99")
        self.assertEqual(result.returncode, 2)
        result = self._run("template", "code_search")
        self.assertEqual(result.returncode, 2)

    def test_status_contract(self):
        status = daily_utility_status()
        self.assertFalse(status["dispatch_ready"])
        self.assertTrue(status["briefing_readonly"])
        self.assertFalse(status["network"])


if __name__ == "__main__":
    unittest.main()
