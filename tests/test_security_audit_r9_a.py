"""安全审计 R9 A 路回归：daily_utility 假零/脱敏/注入/劫持/路径。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import pending_approvals  # noqa: E402
from xg_platform.daily_utility import (  # noqa: E402
    DailyUtilityError, TaskTemplate, TemplateParam,
    add_custom_template, build_morning_briefing,
    load_custom_templates, render_briefing_markdown,
    render_template, ro_rows_state)
from xg_platform.observability import collect_alerts  # noqa: E402


def _seed_alerts(data: Path, count: int) -> None:
    data.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(
            data / "agent_state.sqlite3")) as db:
        db.execute(
            "CREATE TABLE platform_alerts (alert_id TEXT, "
            "last_at TEXT, source TEXT, severity TEXT, "
            "category TEXT, message TEXT, occurrences INTEGER, "
            "acknowledged INTEGER)")
        db.executemany(
            "INSERT INTO platform_alerts VALUES (?,?,?,?,?,?,?,0)",
            [(f"a{i}", f"2026-12-27T08:{i:02d}:00", "probe",
              "critical" if i == 0 else "warning", "demo",
              f"告警{i}", 1) for i in range(count)])
        db.commit()


def _seed_approvals(data: Path, count: int) -> None:
    data.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(
            data / "approvals.sqlite3")) as db:
        db.execute(
            "CREATE TABLE write_requests (request_id TEXT, "
            "agent_id TEXT, path TEXT, summary TEXT, status TEXT, "
            "expires_at TEXT, created_at TEXT)")
        db.executemany(
            "INSERT INTO write_requests VALUES (?,?,?,?,?,?,?)",
            [(f"r{i}", "engineering", f"docs/{i}.md", "摘要",
              "pending", "2026-12-27T23:00:00",
              f"2026-12-27T08:{i:02d}:00") for i in range(count)])
        db.commit()


class FakeZeroTests(unittest.TestCase):
    def test_alerts_count_beyond_limit_and_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            _seed_alerts(data, 30)
            result = collect_alerts(data, limit=20)
            self.assertEqual(result["unacknowledged"], 30)
            self.assertEqual(result["critical_unacknowledged"], 1)
            self.assertEqual(len(result["alerts"]), 20)
            self.assertTrue(result["truncated"])
            self.assertEqual(result["state"], "ok")

    def test_alerts_corrupt_none_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "agent_state.sqlite3").write_bytes(b"garbage" * 32)
            result = collect_alerts(data)
            self.assertIsNone(result["unacknowledged"])
            self.assertIsNone(result["critical_unacknowledged"])
            self.assertEqual(result["state"], "unavailable")

    def test_approvals_count_beyond_limit_and_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            _seed_approvals(data, 30)
            result = pending_approvals(data)
            self.assertEqual(result["pending"], 30)
            self.assertEqual(len(result["requests"]), 20)
            self.assertTrue(result["truncated"])

    def test_approvals_corrupt_none_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "approvals.sqlite3").write_bytes(b"garbage" * 32)
            result = pending_approvals(data)
            self.assertIsNone(result["pending"])
            self.assertIn("error", result)

    def test_briefing_unavailable_numbers_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / "agent_state.sqlite3").write_bytes(
                b"garbage" * 32)
            (data / "approvals.sqlite3").write_bytes(
                b"garbage" * 32)
            briefing = build_morning_briefing(root, data)
            self.assertIsNone(briefing["alerts"]["unacknowledged"])
            self.assertIsNone(briefing["approvals"]["pending"])
            self.assertEqual(
                briefing["data_sources"]["alerts"], "unavailable")
            self.assertEqual(
                briefing["data_sources"]["approvals"],
                "unavailable")
            self.assertEqual(
                briefing["data_sources"]["scheduler"],
                "unavailable")
            markdown = render_briefing_markdown(briefing)
            self.assertIn("未确认告警：数据不可读", markdown)
            self.assertIn("待审批写请求：数据不可读", markdown)


class BriefingRedactionInjectionTests(unittest.TestCase):
    def test_briefing_redacts_secrets_and_abs_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            _seed_alerts(data, 1)
            with closing(sqlite3.connect(
                    data / "agent_state.sqlite3")) as db:
                db.execute(
                    "UPDATE platform_alerts SET message=?",
                    ("password is hunter2secret "
                     "C:\\Users\\Administrator\\secret.txt",))
                db.commit()
            _seed_approvals(data, 1)
            with closing(sqlite3.connect(
                    data / "approvals.sqlite3")) as db:
                db.execute(
                    "UPDATE write_requests SET summary=?",
                    ("api_key=abcdef123456 /home/user/private.txt",))
                db.commit()
            briefing = build_morning_briefing(root, data)
            blob = json.dumps(briefing, ensure_ascii=False)
            markdown = render_briefing_markdown(briefing)
            for leaked in ("hunter2secret", "abcdef123456",
                           "C:\\Users", "/home/user"):
                self.assertNotIn(leaked, blob)
                self.assertNotIn(leaked, markdown)

    def test_markdown_escapes_status_ansi_script_link(self):
        briefing = {
            "date": "2026-12-27", "greeting": "早上好，兄弟！",
            "generated_at": "2026-12-27 08:00:00 CST",
            "health": {"score": 90, "status": "ok", "issues": []},
            "alerts": {"unacknowledged": 1,
                       "critical_unacknowledged": 0,
                       "recent": [{
                           "severity": "\x1b[31mcritical",
                           "source": "# 伪标题",
                           "message": "<script>alert(1)</script> "
                                      "![x](https://evil.example/a.png) "
                                      "[y](https://evil.example)",
                           "at": ""}]},
            "approvals": {"pending": 0, "recent": []},
            "queue": {"counts": {"queued": 1, "running": 0,
                                 "done": 0, "failed": 0},
                      "next": [{"title": "任务", "status":
                                "queued\n# 注入", "priority": 1}]},
            "goals": {"counts": {"running": 1}, "running": 1,
                      "recent": []},
            "tasks": {"today": {"completed": 0, "failed": 0,
                                "total": 0},
                      "yesterday": {"completed": 0, "failed": 0,
                                    "total": 0},
                      "recent": []},
            "scheduler": {"status": "never", "last_tick_at": None,
                          "stale": False},
            "suggestions": ["建议"],
            "data_sources": {"health": "ok", "scheduler": "ok"},
        }
        markdown = render_briefing_markdown(briefing)
        self.assertNotIn("\x1b", markdown)
        self.assertNotIn("<script>", markdown)
        self.assertNotIn("![x](", markdown)
        self.assertNotIn("[y](", markdown)
        self.assertNotIn("\n# 注入", markdown)
        self.assertIn("\\# 伪标题", markdown)


class TemplateHijackPathTests(unittest.TestCase):
    def test_param_braces_url_instruction_rejected(self):
        for params in ({"keyword": "{path}"},
                       {"keyword": "https://example.com"},
                       {"keyword": "抓取网页内容"},
                       {"keyword": "/health"}):
            with self.assertRaises(DailyUtilityError):
                render_template("code_search", params)

    def test_custom_text_instruction_and_second_expansion(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            add_custom_template(data, TaskTemplate(
                "my_text", "自定义", "自定义", "",
                "巡检 {scope} 与 {other}",
                (TemplateParam("scope", "范围", default="全部"),
                 TemplateParam("other", "其他", default="健康")),
                builtin=False))
            with self.assertRaises(DailyUtilityError):
                render_template(
                    "my_text", {"scope": "{other}"}, data_dir=data)
            rendered = render_template(
                "my_text", {"scope": "结构"}, data_dir=data)
            self.assertEqual(rendered["prompt"],
                             "巡检 结构 与 健康")

    def test_requires_approval_covers_code_and_web(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            add_custom_template(data, TaskTemplate(
                "my_code", "代码", "自定义", "",
                "运行代码：print(1)", (), builtin=False))
            add_custom_template(data, TaskTemplate(
                "my_web", "网页", "自定义", "",
                "抓取 https://example.com", (), builtin=False))
            code = render_template("my_code", data_dir=data)
            web = render_template("my_web", data_dir=data)
            self.assertEqual(code["route_preview"]["tool_id"],
                             "code.run")
            self.assertTrue(code["requires_approval"])
            self.assertEqual(web["route_preview"]["tool_id"],
                             "web.fetch")
            self.assertTrue(web["requires_approval"])

    def test_path_blacklist_components(self):
        bad_paths = (
            "data/.backup-signing-key.json", "config/auth.json",
            ".git/config", "wallet", "wallet.dat", ".npmrc",
            "certs/server.pfx", "file.txt:ads", "src/C:/Windows",
            "keys/signing-key.json", "config/credentials.json",
            ".hidden/file.txt", "CON", "src/token.txt",
        )
        for path in bad_paths:
            with self.assertRaises(DailyUtilityError, msg=path):
                render_template("structure_overview",
                                {"path": path})
        ok = render_template("structure_overview",
                             {"path": "src/xg_platform"})
        self.assertIn("src/xg_platform", ok["prompt"])


class TemplateFileTests(unittest.TestCase):
    def test_oversize_and_deep_nested_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "task_templates.json").write_bytes(
                b" " * (300 * 1024))
            with self.assertRaises(DailyUtilityError):
                load_custom_templates(data)
            deep = "[" * 5000 + "]" * 5000
            (data / "task_templates.json").write_text(
                '{"version":1,"templates":' + deep + "}",
                encoding="utf-8")
            with self.assertRaises(DailyUtilityError):
                load_custom_templates(data)

    def test_data_dir_symlink_and_unique_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            real.mkdir()
            link = root / "link"
            try:
                link.symlink_to(real, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlink unavailable")
            with self.assertRaises(DailyUtilityError):
                load_custom_templates(link)
            # 预置固定 tmp 名不阻断唯一 tmp 写入。
            (real / "task_templates.json.tmp").write_text(
                "stale", encoding="utf-8")
            add_custom_template(real, TaskTemplate(
                "my_check", "巡检", "自定义", "", "巡检", (),
                builtin=False))
            self.assertEqual(
                len(load_custom_templates(real)), 1)

    def test_description_control_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DailyUtilityError):
                add_custom_template(Path(tmp), TaskTemplate(
                    "my_desc", "标题", "自定义",
                    "坏\x1b[31m描述", "巡检", (), builtin=False))

    def test_ro_rows_symlink_db_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.sqlite3"
            with closing(sqlite3.connect(real)) as db:
                db.execute("CREATE TABLE t (x INTEGER)")
                db.commit()
            link = root / "link.sqlite3"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlink unavailable")
            rows, state = ro_rows_state(link, "SELECT * FROM t")
            self.assertIsNone(rows)
            self.assertEqual(state, "unavailable")

    def test_goal_status_merge_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            with closing(sqlite3.connect(
                    data / "agent_state.sqlite3")) as db:
                db.execute(
                    "CREATE TABLE agent_goals (goal_id TEXT, "
                    "title TEXT, status TEXT, steps_used INTEGER, "
                    "max_steps INTEGER, verdict TEXT, "
                    "updated_at TEXT)")
                db.executemany(
                    "INSERT INTO agent_goals VALUES "
                    "(?,?,?,?,?,?,?)",
                    [(f"g{i}", "目标", f"status-{i}-" + "x" * 100,
                      0, 1, None, "2026-12-27T08:00:00")
                     for i in range(30)])
                db.commit()
            briefing = build_morning_briefing(
                root, data,
                now=datetime.now().astimezone())
            counts = briefing["goals"]["counts"]
            self.assertLessEqual(len(counts), 20)
            self.assertEqual(sum(counts.values()), 30)
            self.assertTrue(all(len(k) <= 40 for k in counts))

    def test_cli_keyword_url_exit_2(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "daily.py"),
             "template", "code_search", "--param",
             "keyword=https://example.com"],
            cwd=ROOT, capture_output=True, encoding="utf-8",
            timeout=120)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
