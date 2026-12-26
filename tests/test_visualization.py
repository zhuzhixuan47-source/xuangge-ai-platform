"""数据可视化聚合与图表渲染测试（只读、离线、零外部资源）。"""
import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.local_console import _PAGE, collect_overview  # noqa: E402
from xg_platform.visualization import collect_visualization  # noqa: E402


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard = _load_dashboard()
EXTERNAL_MARKERS = ("<link", "src=", "href=", "url(", "http://",
                    "https://cdn", "fonts.")


class VisualizationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "data"
        self.data.mkdir(parents=True)
        self.now = datetime.now().astimezone().replace(
            hour=15, minute=0, second=0, microsecond=0)

    def tearDown(self):
        self._tmp.cleanup()

    def _stamp(self, days_ago: int, hour: int = 10) -> str:
        moment = (self.now - timedelta(days=days_ago)).replace(hour=hour)
        return moment.isoformat()

    def _seed(self):
        with closing(sqlite3.connect(
                self.data / "agent_state.sqlite3")) as db:
            db.execute(
                "CREATE TABLE agent_tasks (task_id TEXT PRIMARY KEY,"
                " source TEXT, goal TEXT, routed_agent TEXT,"
                " tool_id TEXT, status TEXT, verdict TEXT,"
                " created_at TEXT)")
            rows = [
                ("t1", "chat", "a", "engineering",
                 "project.read_text", "completed", "PASS",
                 self._stamp(0, 9)),
                ("t2", "chat", "b", "engineering",
                 "project.read_text", "completed", "PASS",
                 self._stamp(0, 10)),
                ("t3", "chat", "c", "engineering",
                 "doc.parse", "failed", "FAIL", self._stamp(1, 9)),
                ("t4", "chat", "d", "engineering",
                 "doc.parse", "completed", "PASS",
                 self._stamp(3, 22)),
                ("t5", "chat", "e", "engineering",
                 None, "planned", None, self._stamp(20, 9)),
            ]
            db.executemany("INSERT INTO agent_tasks VALUES (?,?,?,?,?,?,?,?)",
                           rows)
            db.commit()
        with closing(sqlite3.connect(
                self.data / "tool_audit.sqlite3")) as db:
            db.execute(
                "CREATE TABLE tool_audit (audit_id TEXT PRIMARY KEY,"
                " at TEXT, agent_id TEXT, tool_id TEXT,"
                " capability TEXT, arguments_digest TEXT,"
                " status TEXT, output_chars INTEGER)")
            evil = "<script>alert(1)</script>"
            rows = [
                ("a1", self._stamp(0, 9), "engineering",
                 "project.read_text", "project.read", "x", "ok", 1),
                ("a2", self._stamp(0, 9), "engineering",
                 "project.read_text", "project.read", "x", "ok", 1),
                ("a3", self._stamp(1, 23), "engineering",
                 evil, "project.read", "x", "ok", 1),
            ]
            db.executemany(
                "INSERT INTO tool_audit VALUES (?,?,?,?,?,?,?,?)", rows)
            db.commit()
        with closing(sqlite3.connect(
                self.data / "agent_memory.sqlite3")) as db:
            db.execute(
                "CREATE TABLE agent_memories (id TEXT PRIMARY KEY,"
                " content TEXT, tags_json TEXT, importance REAL,"
                " source TEXT, created_at TEXT, expires_at TEXT,"
                " access_count INTEGER, last_accessed_at TEXT,"
                " namespace TEXT)")
            rows = [
                ("m0", "old", "[]", 0.5, "chat",
                 self._stamp(30), None, 0, None, "shared"),
                ("m1", "new1", "[]", 0.5, "chat",
                 self._stamp(2), None, 0, None, "shared"),
                ("m2", "new2", "[]", 0.5, "chat",
                 self._stamp(0), None, 0, None, "shared"),
            ]
            db.executemany(
                "INSERT INTO agent_memories VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows)
            db.commit()

    def test_collect_aggregates_real_data(self):
        self._seed()
        viz = collect_visualization(self.data, days=14, now=self.now)
        self.assertTrue(viz["available"])
        self.assertEqual(viz["days"], 14)
        daily = viz["daily_tasks"]
        self.assertEqual(len(daily), 14)
        self.assertEqual(daily[-1]["completed"], 2)
        self.assertEqual(daily[-1]["total"], 2)
        self.assertEqual(daily[-2]["failed"], 1)
        self.assertEqual(viz["home_sparkline"]["daily_completed"][-1], 2)
        self.assertEqual(len(viz["home_sparkline"]["dates"]), 14)
        success = viz["success"]
        self.assertEqual(success["total"], 5)
        self.assertEqual(success["completed"], 3)
        self.assertEqual(success["failed"], 1)
        self.assertAlmostEqual(success["rate"], 0.6)
        tools = viz["tool_distribution"]
        self.assertEqual(tools["source"], "tool_audit")
        self.assertEqual(tools["total"], 3)
        self.assertEqual(tools["tools"][0]["tool_id"],
                         "project.read_text")
        self.assertEqual(tools["tools"][0]["count"], 2)
        activity = viz["activity"]
        self.assertEqual(len(activity["dates"]), 7)
        self.assertEqual(len(activity["grid"]), 7)
        self.assertTrue(all(len(row) == 24
                            for row in activity["grid"]))
        # 今日 9 时：1 任务 + 2 工具调用 = 3
        self.assertEqual(activity["grid"][-1][9], 3)
        self.assertEqual(activity["hourly"][9]["count"], 4)
        memory = viz["memory_growth"]
        self.assertEqual(memory["baseline"], 1)
        self.assertEqual(memory["total"], 3)
        self.assertEqual(memory["points"][-1]["cumulative"], 3)
        self.assertEqual(memory["points"][-1]["added"], 1)

    def test_missing_and_corrupt_degrade(self):
        viz = collect_visualization(self.data, now=self.now)
        self.assertFalse(viz["available"])
        self.assertEqual(viz["daily_tasks"], [])
        self.assertIsNone(viz["success"])
        (self.data / "agent_state.sqlite3").write_bytes(b"not a db")
        (self.data / "agent_memory.sqlite3").write_bytes(b"junk")
        viz = collect_visualization(self.data, now=self.now)
        self.assertFalse(viz["available"])
        # days 钳制
        self.assertEqual(
            collect_visualization(self.data, days=9999)["days"], 90)
        self.assertEqual(
            collect_visualization(self.data, days="bad")["days"], 14)

    def test_dashboard_charts_rendered_and_escaped(self):
        self._seed()
        page = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        for marker in ("数据图表 CHARTS", "按日完成量", "任务成功率",
                       "成功率", "工具调用分布", "智能体活动热力",
                       "记忆增长曲线", "按日完成量柱状图",
                       "成功率环形图", "智能体活动热力图",
                       "60%", "project.read_text"):
            self.assertIn(marker, page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)
        for marker in EXTERNAL_MARKERS:
            self.assertNotIn(marker, page)

    def test_dashboard_empty_charts_degrade(self):
        page = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        self.assertIn("数据图表 CHARTS", page)
        self.assertIn("暂无工具调用记录", page)
        self.assertIn("暂无长期记忆数据", page)

    def test_console_overview_and_page_charts(self):
        self._seed()
        overview = collect_overview(ROOT, self.data)
        viz = overview["visualization"]
        self.assertTrue(viz["available"])
        self.assertEqual(viz["success"]["completed"], 3)
        self.assertEqual(
            viz["home_sparkline"]["daily_completed"][-1], 2)
        self.assertEqual(len(viz["activity"]["grid"]), 7)
        for marker in ("home-sparkline", "home-spark-label",
                       "sec-charts", "数据图表 CHARTS",
                       "renderCharts", "sparkSvg", "dailyBarSvg",
                       "successDonutSvg", "toolBarsSvg",
                       "heatmapSvg", "memoryGrowthSvg",
                       "近 14 天每日完成"):
            self.assertIn(marker, _PAGE)
        # 控制台既有 SVG 渐变用页内 url(#id) 引用，非外部资源。
        for marker in ("<link", "src=", "href=", "http://",
                       "https://cdn", "fonts."):
            self.assertNotIn(marker, _PAGE)


if __name__ == "__main__":
    unittest.main()
