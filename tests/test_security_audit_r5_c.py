"""安全审计 R5 C 路回归：可视化/报告导出/控制台钳制。

覆盖：预算执法口径（units/Decimal 成本/cap=0/用量失败降级）、
source_health 降级标注与回退口径、超时/query_only、截断真实
总量、导出路径 symlink 拒绝与碰撞重试、数值钳制、标签脱敏、
渲染直调有界、控制台利用率钳制。
"""
import importlib.util
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform import visualization as viz_mod  # noqa: E402
from xg_platform.local_console import _PAGE  # noqa: E402
from xg_platform.report_export import (  # noqa: E402
    _bar_rows, export_dashboard_report, render_report_html,
    render_report_pdf)
from xg_platform.visualization import (  # noqa: E402
    collect_visualization, detect_trend_anomalies)


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard_r5c", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard = _load_dashboard()
NOW = datetime.now().astimezone().replace(
    hour=15, minute=0, second=0, microsecond=0)
STAMP = NOW.isoformat()


class R5CTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "data"
        self.data.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _state_db(self, data=None):
        data = data or self.data
        db = sqlite3.connect(data / "agent_state.sqlite3")
        db.execute(
            "CREATE TABLE agent_tasks (task_id TEXT, "
            "routed_agent TEXT, executor_agent TEXT, tool_id TEXT, "
            "status TEXT, verdict TEXT, created_at TEXT)")
        db.execute(
            "CREATE TABLE agent_goals (goal_id TEXT PRIMARY KEY, "
            "title TEXT, max_steps INTEGER, max_cost_usd TEXT, "
            "lifetime_max_steps INTEGER, "
            "lifetime_max_cost_usd TEXT, status TEXT, "
            "updated_at TEXT)")
        db.execute(
            "CREATE TABLE goal_steps (goal_id TEXT, cost_usd TEXT, "
            "units)")
        return db

    # -- M1 预算口径 -------------------------------------------------
    def test_budget_enforcement_caliber(self):
        with closing(self._state_db()) as db:
            db.executemany(
                "INSERT INTO agent_goals VALUES (?,?,?,?,?,?,?,?)",
                [("g1", "目标 sk-abcdefgh1234\u202e\nx", 5, "1.0",
                  10, "2.0", "running", STAMP),
                 ("g2", "零上限", 5, "1.0", 0, "0", "running", STAMP),
                 ("g3", "零上限无用量", 5, "1.0", 0, "0",
                  "running", STAMP)])
            rows = [
                ("g1", "0.5", 3), ("g1", "bad", "x"),
                ("g1", "-1", -1), ("g1", "Infinity", 0),
                ("g1", "NaN", 101), ("g1", "100", 2.0),
                ("g2", "0.1", 1),
            ]
            db.executemany("INSERT INTO goal_steps VALUES (?,?,?)",
                           rows)
            db.commit()
        viz = collect_visualization(self.data, now=NOW)
        budget = viz["budget"]
        self.assertIsNotNone(budget)
        goals = {g["goal_id"]: g for g in budget["goals"]}
        # units: 3 + 5 行非法 * 100 = 503（执法口径）
        self.assertEqual(goals["g1"]["steps_used"], 503)
        # 成本: 0.5 + 4 行非法*上限2 + min(100,2) = 10.5
        self.assertAlmostEqual(goals["g1"]["cost_used_usd"], 10.5)
        self.assertGreaterEqual(goals["g1"]["utilization"], 50.3)
        # cap=0 且有用量 -> 利用率 >=1，不显示为无上限
        self.assertGreaterEqual(goals["g2"]["utilization"], 1.0)
        self.assertEqual(goals["g2"]["steps_cap"], 0)
        self.assertAlmostEqual(goals["g2"]["cost_used_usd"], 0.1)
        self.assertIsNone(goals["g3"]["utilization"])
        self.assertGreaterEqual(budget["exhausted"], 2)
        # 标题密钥脱敏 + 双向控制符/换行剥离
        self.assertNotIn("sk-", goals["g1"]["title"])
        self.assertNotIn("\u202e", goals["g1"]["title"])
        self.assertNotIn("\n", goals["g1"]["title"])
        self.assertEqual(
            viz["source_health"]["budget"]["status"], "ok")

    def test_budget_usage_failure_degrades_not_zero(self):
        with closing(sqlite3.connect(
                self.data / "agent_state.sqlite3")) as db:
            db.execute(
                "CREATE TABLE agent_tasks (task_id TEXT, "
                "routed_agent TEXT, executor_agent TEXT, "
                "tool_id TEXT, status TEXT, verdict TEXT, "
                "created_at TEXT)")
            db.execute(
                "CREATE TABLE agent_goals (goal_id TEXT, title TEXT, "
                "max_steps INTEGER, max_cost_usd TEXT, "
                "lifetime_max_steps INTEGER, "
                "lifetime_max_cost_usd TEXT, status TEXT, "
                "updated_at TEXT)")
            db.execute(
                "INSERT INTO agent_goals VALUES "
                "('g1','t',5,'1',10,'2','running',?)", (STAMP,))
            db.commit()
        viz = collect_visualization(self.data, now=NOW)
        # goal_steps 缺失：整段 None + partial 标注，绝不填 0
        self.assertIsNone(viz["budget"])
        health = viz["source_health"]["budget"]
        self.assertEqual(health["status"], "partial")
        self.assertTrue(health["error"])

    # -- M2 降级标注 -------------------------------------------------
    def test_source_health_missing_corrupt_fallback(self):
        viz = collect_visualization(self.data, now=NOW)
        health = viz["source_health"]
        self.assertEqual(health["daily_tasks"]["status"], "missing")
        self.assertEqual(health["budget"]["status"], "missing")
        self.assertTrue(viz["degraded"])
        # 审计库缺失 -> 回退任务记录 + partial 标注
        with closing(self._state_db()) as db:
            db.execute(
                "INSERT INTO agent_tasks VALUES "
                "('t1','commander','engineering','tool.a',"
                "'completed','PASS',?)", (STAMP,))
            db.commit()
        viz = collect_visualization(self.data, now=NOW)
        tools = viz["tool_distribution"]
        self.assertEqual(tools["source"], "agent_tasks")
        self.assertTrue(tools["fallback"])
        self.assertIn("审计库不可用", tools["note"])
        self.assertEqual(
            viz["source_health"]["tool_distribution"]["status"],
            "partial")
        self.assertEqual(
            viz["source_health"]["activity"]["status"], "partial")
        self.assertTrue(viz["activity"]["partial"])
        self.assertIn("tool_audit",
                      viz["activity"]["missing_parts"])
        page = render_report_html(
            {"generated_at": STAMP, "visualization": viz,
             "anomalies": []})
        self.assertIn("数据源健康", page)
        self.assertIn("部分降级", page)
        self.assertIn("审计库不可用", page)
        # 损坏库 -> corrupt + 错误类型
        (self.data / "agent_state.sqlite3").write_bytes(b"junk")
        viz = collect_visualization(self.data, now=NOW)
        self.assertEqual(
            viz["source_health"]["daily_tasks"]["status"], "corrupt")
        self.assertTrue(
            viz["source_health"]["daily_tasks"]["error"])

    # -- M3 超时 / query_only ----------------------------------------
    def test_pool_query_only_and_deadline(self):
        with closing(self._state_db()) as db:
            db.commit()
        pool = viz_mod._DbPool()
        with pool:
            with self.assertRaises(viz_mod._SourceError):
                pool.query(
                    self.data / "agent_state.sqlite3",
                    "INSERT INTO agent_tasks VALUES "
                    "('x','a','b','c','completed','PASS',?)",
                    (STAMP,))
            started = time.monotonic()
            with self.assertRaises(viz_mod._SourceError) as ctx:
                pool.query(
                    self.data / "agent_state.sqlite3",
                    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL "
                    "SELECT x + 1 FROM c) "
                    "SELECT COUNT(*) AS n FROM c")
            self.assertEqual(ctx.exception.error, "QueryTimeout")
            self.assertLess(time.monotonic() - started, 6)

    # -- M4 截断口径 -------------------------------------------------
    def test_truncation_true_totals(self):
        with closing(self._state_db()) as db:
            for i in range(20):
                db.execute(
                    "INSERT INTO agent_tasks VALUES (?,?,?,?,?,?,?)",
                    (f"t{i}", "commander", f"agent-{i:02d}",
                     "tool.a", f"weird-{i}", "PASS", STAMP))
            for i in range(15):
                db.execute(
                    "INSERT INTO agent_goals VALUES "
                    "(?,?,?,?,?,?,?,?)",
                    (f"g{i}", f"目标{i}", 5, "1", 10, "2",
                     "running", STAMP))
            db.commit()
        with closing(sqlite3.connect(
                self.data / "tool_audit.sqlite3")) as db:
            db.execute(
                "CREATE TABLE tool_audit (tool_id TEXT, at TEXT)")
            db.executemany(
                "INSERT INTO tool_audit VALUES (?,?)",
                [("tool.top", STAMP)] * 50
                + [(f"tool.{i}", STAMP) for i in range(100)])
            db.commit()
        viz = collect_visualization(self.data, now=NOW)
        tools = viz["tool_distribution"]
        self.assertEqual(tools["total"], 150)  # 真实总量
        self.assertTrue(tools["groups_truncated"])
        self.assertEqual(
            sum(t["count"] for t in tools["tools"]), 150)
        collab = viz["collaboration"]
        self.assertEqual(collab["total"], 20)
        self.assertEqual(collab["agent_count"], 20)
        self.assertEqual(len(collab["agents"]), 12)
        self.assertTrue(collab["agents_truncated"])
        budget = viz["budget"]
        self.assertEqual(budget["goal_count"], 15)
        self.assertEqual(budget["shown_count"], 10)
        self.assertFalse(budget["truncated"])
        # 三桶收敛：20 种怪状态全计 other，总量真实
        self.assertEqual(viz["success"]["total"], 20)
        self.assertEqual(viz["success"]["other"], 20)
        self.assertEqual(viz["daily_tasks"][-1]["total"], 20)

    # -- M5 路径 -----------------------------------------------------
    def test_db_uri_special_chars_and_symlink_note(self):
        # ? 不能作 Windows 文件名；空格/#/% 同为 URI 特殊字符
        weird = Path(self._tmp.name) / "da ta#%x"
        weird.mkdir()
        with closing(self._state_db(weird)) as db:
            db.execute(
                "INSERT INTO agent_tasks VALUES "
                "('t1','c','e','tool.a','completed','PASS',?)",
                (STAMP,))
            db.commit()
        viz = collect_visualization(weird, now=NOW)
        self.assertEqual(viz["success"]["total"], 1)
        # DB symlink 显式标注来源
        link_dir = Path(self._tmp.name) / "linkdata"
        link_dir.mkdir()
        try:
            os.symlink(weird / "agent_state.sqlite3",
                       link_dir / "agent_state.sqlite3")
        except (OSError, NotImplementedError):
            self.skipTest("symlink unsupported")
        viz = collect_visualization(link_dir, now=NOW)
        self.assertEqual(viz["success"]["total"], 1)
        self.assertTrue(
            viz["source_health"]["daily_tasks"]["symlink"])

    def test_export_symlink_dir_rejected_and_no_overwrite(self):
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        try:
            os.symlink(outside, self.data / "reports",
                       target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unsupported")
        with self.assertRaises(ValueError):
            export_dashboard_report(self.data, fmt="both", now=NOW)
        self.assertEqual(list(outside.iterdir()), [])
        (self.data / "reports").unlink()
        first = export_dashboard_report(self.data, fmt="both",
                                        now=NOW)
        second = export_dashboard_report(self.data, fmt="both",
                                         now=NOW)
        self.assertEqual(len(first["files"]), 2)
        self.assertTrue(set(first["files"]).isdisjoint(
            second["files"]))  # 随机后缀防覆盖
        for path in first["files"] + second["files"]:
            self.assertTrue(Path(path).is_file())
        # 成对文件同后缀基名
        stems = {Path(p).stem for p in first["files"]}
        self.assertEqual(len(stems), 1)
        self.assertIn("source_health", first)

    def test_cli_symlink_reject_clean(self):
        outside = Path(self._tmp.name) / "outside2"
        outside.mkdir()
        try:
            os.symlink(outside, self.data / "reports",
                       target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unsupported")
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "report_export.py"),
             "both", "--data-dir", str(self.data), "--json"],
            capture_output=True, text=True, encoding="utf-8",
            timeout=60)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("拒绝", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    # -- M6 数值钳制 / 渲染有界 --------------------------------------
    def test_count_clamp_and_bar_rows_escape(self):
        self.assertEqual(viz_mod._count(float("inf")), 10 ** 9)
        self.assertEqual(viz_mod._count(float("nan")), 0)
        self.assertEqual(viz_mod._count(10 ** 30), 10 ** 9)
        self.assertEqual(viz_mod._count("9" * 5000), 0)
        html_out = _bar_rows(
            [("标签 sk-abcdefgh\u202e\n", float("inf"), "n")] * 10000,
            'red" onload="alert(1)')
        self.assertNotIn("onload", html_out)
        self.assertNotIn("sk-", html_out)
        self.assertNotIn("\u202e", html_out)
        self.assertLessEqual(html_out.count("bar-row"), 100)
        self.assertIn("#00b7ff", html_out)  # 非法颜色回退白名单

    def test_render_direct_bounded_and_csp(self):
        report = {
            "generated_at": "2026 sk-abcdefgh1234\n" + "x" * 500,
            "visualization": {
                "days": 99999,
                "success": {"total": float("inf"), "rate": 5},
                "daily_tasks": [{"date": "2026-01-01",
                                 "total": 1, "completed": 1},
                                "junk", None] * 5000,
                "collaboration": {
                    "agents": [{"agent": "a", "total": 1}] * 5000,
                    "flows": [{"from": "x", "to": "y",
                               "count": 1}] * 5000},
                "budget": {"goal_count": 3, "goals": [
                    {"title": "t api_key=supersecretvalue",
                     "status": "running", "steps_used": 1,
                     "steps_cap": 2, "cost_used_usd": "bad",
                     "cost_cap_usd": float("inf"),
                     "utilization": 7}] * 5000},
                "source_health": {"budget": {
                    "status": "partial", "error": "OperationalError",
                    "note": "budget_usage_unavailable",
                    "symlink": True}},
            },
            "anomalies": [{"note": "n"}] * 5000,
        }
        page = render_report_html(report)
        self.assertIn("base-uri 'none'", page)
        self.assertIn("form-action 'none'", page)
        self.assertNotIn("supersecretvalue", page)
        self.assertNotIn("sk-", page)
        self.assertLess(len(page), 300000)
        pdf = render_report_pdf(report)
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertNotIn(b"sk-", pdf)
        self.assertNotIn(b"supersecret", pdf)
        # 非 dict 直调不崩
        self.assertIn("仪表盘报告", render_report_html(None))
        self.assertTrue(render_report_pdf("junk").startswith(b"%PDF"))

    def test_anomaly_input_bounded_non_dict(self):
        series = [None, "junk", 42] + [
            {"date": f"2026-12-{d:02d}", "value": v}
            for d, v in enumerate(
                [10, 11, 9, 10, 11, 10, 9, 10, 100], start=1)]
        found = detect_trend_anomalies(series, "量 sk-abcdefgh")
        self.assertEqual(len(found), 1)
        self.assertNotIn("sk-", found[0]["metric"])
        huge = [{"date": "2026-01-01", "value": 5}] * 100000
        self.assertEqual(detect_trend_anomalies(huge, "量"), [])
        self.assertEqual(detect_trend_anomalies("junk", "量"), [])
        self.assertEqual(
            detect_trend_anomalies(series, "量",
                                   z_threshold=float("inf")),
            detect_trend_anomalies(series, "量"))

    def test_dashboard_render_bounded(self):
        tools = {"tools": [{"tool_id": "t" * 500,
                            "count": float("inf"),
                            "share": 999}] * 10000}
        out = dashboard.tool_bars_svg(tools)
        self.assertLessEqual(out.count("<rect"), 16)
        self.assertLess(len(out), 20000)
        collab = {"agents": [{"agent": "a", "total": 1,
                              "completed": 999}] * 10000}
        out = dashboard.collab_bars_svg(collab)
        self.assertLessEqual(out.count("<rect"), 48)
        budget = {"goals": [{"title": "g", "utilization": 9,
                             "steps_used": 1,
                             "steps_cap": 1}] * 10000}
        out = dashboard.budget_bars_svg(budget)
        self.assertLessEqual(out.count("<rect"), 48)
        self.assertIn("100%", out)
        daily = [{"date": "2026-01-01", "total": 1,
                  "completed": 5}] * 10000
        out = dashboard.daily_bar_svg(daily)
        self.assertLess(len(out), 60000)
        self.assertEqual(dashboard._viz_count(float("inf")), 0)
        self.assertEqual(dashboard._viz_count(1e30), 10 ** 9)

    def test_console_utilization_clamp_and_label_strip(self):
        self.assertIn("Math.min(100,Math.max(0,Math.round(u*100)))",
                      _PAGE)
        self.assertNotIn("Math.round(u*100)+'%')", _PAGE)
        # esc 剥离双向控制符/换行/NUL
        self.assertIn("\\u202a-\\u202e", _PAGE)
        self.assertIn("\\u0000-\\u001f", _PAGE)


if __name__ == "__main__":
    unittest.main()
