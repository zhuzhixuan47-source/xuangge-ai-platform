"""v0.7 数据可视化深化测试：协作/绩效/预算图表数据、报告导出、异常标注。"""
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

from xg_platform.local_console import _PAGE  # noqa: E402
from xg_platform.report_export import (  # noqa: E402
    build_dashboard_report, export_dashboard_report,
    render_report_html, render_report_pdf)
from xg_platform.visualization import (  # noqa: E402
    collect_visualization, detect_trend_anomalies)

XSS = "<script>alert(1)</script>"


class VisualizationDeepeningTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "data"
        self.data.mkdir(parents=True)
        self.now = datetime.now().astimezone().replace(
            hour=15, minute=0, second=0, microsecond=0)

    def tearDown(self):
        self._tmp.cleanup()

    def _stamp(self, days_ago):
        return (self.now - timedelta(days=days_ago)).isoformat()

    def _seed(self):
        with closing(sqlite3.connect(
                self.data / "agent_state.sqlite3")) as db:
            db.execute(
                "CREATE TABLE agent_tasks (task_id TEXT PRIMARY KEY, "
                "source TEXT, goal TEXT, routed_agent TEXT, "
                "executor_agent TEXT, tool_id TEXT, status TEXT, "
                "verdict TEXT, summary TEXT, output_preview TEXT, "
                "audit_id TEXT, created_at TEXT)")
            rows = []
            # 13 天平稳每天 2 完成 1 失败，今天尖峰 30 完成
            for day in range(13, 0, -1):
                for i, status in enumerate(
                        ("completed", "completed", "failed")):
                    rows.append((
                        f"t-{day}-{i}", "chat", "g", "commander",
                        "engineering", "project.list", status,
                        "PASS" if status == "completed" else "FAIL",
                        "s", "", "a", self._stamp(day)))
            for i in range(30):
                rows.append((
                    f"t-0-{i}", "chat", "g", "commander",
                    "engineering" if i < 20 else XSS,
                    "project.list", "completed", "PASS",
                    "s", "", "a", self._stamp(0)))
            db.executemany(
                "INSERT INTO agent_tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                rows)
            db.execute(
                "CREATE TABLE agent_goals (goal_id TEXT PRIMARY KEY, "
                "title TEXT, description TEXT, acceptance_json TEXT, "
                "max_steps INTEGER, max_cost_usd TEXT, "
                "lifetime_max_steps INTEGER, lifetime_max_cost_usd TEXT, "
                "status TEXT, steps_used INTEGER, cost_used_usd TEXT, "
                "verdict TEXT, summary TEXT, created_at TEXT, "
                "updated_at TEXT)")
            db.execute(
                "CREATE TABLE goal_steps (id INTEGER PRIMARY KEY, "
                "goal_id TEXT, step_index INTEGER, attempt INTEGER, "
                "task TEXT, status TEXT, decision TEXT, summary TEXT, "
                "output_preview TEXT, audit_id TEXT, cost_usd TEXT, "
                "created_at TEXT)")
            db.execute(
                "INSERT INTO agent_goals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("g1", f"目标{XSS}", "d", "[]", 5, "1.0", 10, "2.0",
                 "running", 0, "0", None, "", self._stamp(1),
                 self._stamp(0)))
            for i in range(9):
                db.execute(
                    "INSERT INTO goal_steps VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (i + 1, "g1", i, 1, "t", "completed", "d", "s", "",
                     "a", "0.1", self._stamp(0)))
            db.commit()

    def test_collaboration_performance_budget(self):
        self._seed()
        viz = collect_visualization(self.data, days=14, now=self.now)
        collab = viz["collaboration"]
        self.assertEqual(collab["total"], 69)
        eng = next(a for a in collab["agents"]
                   if a["agent"] == "engineering")
        self.assertEqual(eng["total"], 59)
        self.assertEqual(eng["completed"], 46)
        self.assertEqual(eng["audit_pass"], 46)
        self.assertAlmostEqual(eng["success_rate"], 46 / 59)
        self.assertTrue(any(f["from"] == "commander"
                            and f["to"] == "engineering"
                            for f in collab["flows"]))
        perf = viz["performance"]
        self.assertEqual(len(perf["daily"]), 14)
        self.assertEqual(perf["daily"][-1]["success_rate"], 1.0)
        self.assertIsNotNone(perf["avg_daily_rate"])
        budget = viz["budget"]
        self.assertEqual(budget["goal_count"], 1)
        goal = budget["goals"][0]
        self.assertEqual(goal["steps_used"], 9)
        self.assertEqual(goal["steps_cap"], 10)
        self.assertAlmostEqual(goal["utilization"], 0.9)
        self.assertEqual(budget["near_limit"], 1)
        self.assertEqual(budget["exhausted"], 0)

    def test_anomaly_spike_annotated(self):
        self._seed()
        viz = collect_visualization(self.data, days=14, now=self.now)
        spikes = [a for a in viz["anomalies"] if a["kind"] == "spike"]
        self.assertTrue(spikes)
        self.assertTrue(any(a["metric"] == "每日任务量"
                            and a["value"] == 30 for a in spikes))
        self.assertTrue(all("异常尖峰" in a["note"] for a in spikes))

    def test_anomaly_pure_function_edges(self):
        flat = [{"date": f"2026-12-{d:02d}", "value": 5}
                for d in range(1, 11)]
        self.assertEqual(detect_trend_anomalies(flat, "量"), [])
        self.assertEqual(detect_trend_anomalies(flat[:3], "量"), [])
        drop = [{"date": f"2026-12-{d:02d}", "value": v}
                for d, v in enumerate(
                    [10, 11, 9, 10, 11, 10, 9, 10, 0], start=1)]
        found = detect_trend_anomalies(drop, "量")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["kind"], "drop")

    def test_missing_sources_degrade(self):
        viz = collect_visualization(self.data, days=14, now=self.now)
        self.assertFalse(viz["available"])
        self.assertIsNone(viz["collaboration"])
        self.assertIsNone(viz["budget"])
        self.assertEqual(viz["anomalies"], [])

    def test_report_html_escapes_and_offline(self):
        self._seed()
        report = build_dashboard_report(self.data, days=14, now=self.now)
        page = render_report_html(report)
        self.assertIn("协作", page)
        self.assertIn("预算", page)
        self.assertIn("趋势异常标注", page)
        self.assertNotIn(XSS, page)
        self.assertIn("&lt;script&gt;", page)
        for marker in ("<link", "src=", "href=", "http://", "https://"):
            self.assertNotIn(marker, page)

    def test_report_pdf_skeleton_valid(self):
        self._seed()
        report = build_dashboard_report(self.data, days=14, now=self.now)
        pdf = render_report_pdf(report)
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertIn(b"%%EOF", pdf)
        self.assertIn(b"Success rate:", pdf)
        self.assertIn(b"xref", pdf)

    def test_export_writes_reports_dir(self):
        self._seed()
        result = export_dashboard_report(
            self.data, fmt="both", days=14, now=self.now)
        self.assertEqual(len(result["files"]), 2)
        for path in result["files"]:
            self.assertTrue(Path(path).is_file())
            self.assertEqual(Path(path).parent.name, "reports")
        self.assertGreaterEqual(result["anomalies"], 1)
        with self.assertRaises(ValueError):
            export_dashboard_report(self.data, fmt="docx", now=self.now)

    def test_console_page_has_new_charts(self):
        for marker in ("collabBarsSvg", "perfLineSvg", "budgetBarsSvg",
                       "anomalyListHtml", "协作：智能体任务量",
                       "预算：目标终身预算利用率", "趋势异常标注"):
            self.assertIn(marker, _PAGE)

    def test_cli_export_json_and_reject(self):
        self._seed()
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "report_export.py"),
             "both", "--data-dir", str(self.data), "--json"],
            capture_output=True, text=True, encoding="utf-8",
            timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(len(payload["files"]), 2)
        bad = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "report_export.py"),
             "html", "--days", "999"],
            capture_output=True, text=True, encoding="utf-8",
            timeout=60)
        self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
