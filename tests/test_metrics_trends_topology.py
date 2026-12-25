"""指标快照/趋势/拓扑 + 仪表盘与控制台新区块测试（零成本离线）。"""
from __future__ import annotations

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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.local_console import collect_overview  # noqa: E402
from xg_platform.metrics_history import (  # noqa: E402
    collect_topology, collect_trends, record_metric_snapshot,
    safe_record_metric_snapshot)


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "xg_dashboard_trends", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard = _load_dashboard()
NOW = datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc)


def _health(score=95):
    return {"score": score, "status": "healthy",
            "alerts": {"unacknowledged": 1}}


def _evaluation(rate=0.8):
    return {"tasks": {"total": 10, "completed": 8,
                      "success_rate": rate},
            "audit": {"pass_rate": 0.9},
            "goals": {"completed": 2},
            "memory": {"total": 5}}


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_and_trends_roundtrip(self):
        result = record_metric_snapshot(
            self.data, source="health", health=_health(),
            evaluation=_evaluation(), now=NOW)
        self.assertTrue(result["recorded"])
        self.assertEqual(result["snapshot"]["health_score"], 95)
        trends = collect_trends(self.data)
        self.assertTrue(trends["available"])
        self.assertEqual(trends["count"], 1)
        point = trends["latest"]
        self.assertEqual(point["task_success_rate"], 0.8)
        self.assertEqual(point["audit_pass_rate"], 0.9)
        self.assertEqual(point["alerts_unacknowledged"], 1)

    def test_throttle_and_order(self):
        record_metric_snapshot(
            self.data, source="health", health=_health(90),
            evaluation=_evaluation(0.5), now=NOW)
        skipped = record_metric_snapshot(
            self.data, source="evaluate", health=_health(91),
            evaluation=_evaluation(0.6),
            now=NOW + timedelta(seconds=30))
        self.assertFalse(skipped["recorded"])
        self.assertEqual(skipped["reason"], "throttled")
        record_metric_snapshot(
            self.data, source="evaluate", health=_health(99),
            evaluation=_evaluation(1.0),
            now=NOW + timedelta(seconds=61))
        points = collect_trends(self.data)["points"]
        self.assertEqual([p["health_score"] for p in points],
                         [90, 99])  # 时间升序

    def test_values_clamped_and_bad_source_rejected(self):
        result = record_metric_snapshot(
            self.data, source="manual",
            health={"score": 9999, "status": "bogus",
                    "alerts": {"unacknowledged": -3}},
            evaluation={"tasks": {"total": "x", "completed": 1,
                                  "success_rate": 7},
                        "audit": {"pass_rate": float("nan")},
                        "goals": {}, "memory": {}},
            now=NOW, min_interval_seconds=0)
        snap = result["snapshot"]
        self.assertEqual(snap["health_score"], 100)
        self.assertIsNone(snap["health_status"])
        self.assertEqual(snap["task_success_rate"], 1)
        self.assertIsNone(snap["audit_pass_rate"])
        with self.assertRaises(ValueError):
            record_metric_snapshot(self.data, source="evil",
                                   health={}, evaluation={})

    def test_safe_record_swallows_errors(self):
        bad = Path(self.tmp.name) / "file-not-dir"
        bad.write_text("x", encoding="utf-8")
        result = safe_record_metric_snapshot(
            bad / "data", source="health", health=_health(),
            evaluation=_evaluation())
        self.assertFalse(result["recorded"])

    def test_trends_degrade_missing_and_corrupt(self):
        self.assertFalse(collect_trends(self.data)["available"])
        (self.data / "agent_state.sqlite3").write_bytes(b"not sqlite")
        trends = collect_trends(self.data)
        self.assertFalse(trends["available"])
        self.assertEqual(trends["points"], [])


class TopologyTests(unittest.TestCase):
    def test_topology_from_registry(self):
        topology = collect_topology(ROOT)
        self.assertTrue(topology["available"])
        kinds = {n["id"]: n["kind"] for n in topology["nodes"]}
        self.assertEqual(kinds["commander"], "commander")
        self.assertEqual(kinds["safety_supervisor"], "auditor")
        labels = {e["label"] for e in topology["edges"]}
        self.assertTrue({"派单", "复核", "送审", "裁决"} <= labels)
        for edge in topology["edges"]:
            self.assertIn(edge["from"], kinds)
            self.assertIn(edge["to"], kinds)

    def test_topology_corrupt_registry_degrades(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "agents.json"
            bad.write_text("{bad json", encoding="utf-8")
            topology = collect_topology(ROOT, bad)
            self.assertFalse(topology["available"])
            self.assertEqual(topology["nodes"], [])


class DashboardConsoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()
        for i, score in enumerate((80, 90, 100)):
            record_metric_snapshot(
                self.data, source="health", health=_health(score),
                evaluation=_evaluation(0.5 + i * 0.25),
                now=NOW + timedelta(seconds=61 * i))

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard_trends_topology_and_countup(self):
        page = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        self.assertIn("指标趋势 TRENDS", page)
        self.assertIn("智能体拓扑 TOPOLOGY", page)
        self.assertIn("trend-line", page)
        self.assertIn("topo-edge", page)
        self.assertIn("总经理", page)
        self.assertIn("审计员", page)
        self.assertIn("data-count=", page)  # KPI 数字滚动锚点
        self.assertIn("prefers-reduced-motion", page)
        self.assertNotIn("<link", page)
        self.assertNotIn("src=", page)
        self.assertNotIn("href=", page)

    def test_dashboard_empty_trends_degrade(self):
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        section = dashboard._trends_section(
            dashboard.collect_trends_section(empty))
        self.assertIn("暂无历史指标快照", section)
        topo = dashboard._topology_section(
            {"available": False, "nodes": [], "edges": [],
             "error": "ValueError"})
        self.assertIn("暂不可用", topo)

    def test_console_overview_trends_topology(self):
        overview = collect_overview(ROOT, self.data)
        self.assertTrue(overview["trends"]["available"])
        self.assertEqual(overview["trends"]["count"], 3)
        self.assertTrue(overview["topology"]["available"])
        self.assertTrue(any(
            n["kind"] == "commander"
            for n in overview["topology"]["nodes"]))
        # JSON 可序列化（接口返回口径）
        json.dumps(overview, ensure_ascii=False, default=str)

    def test_health_cli_records_snapshot(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "health.py"),
             "--data-dir", str(self.data), "--json"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        with closing(sqlite3.connect(
                self.data / "agent_state.sqlite3")) as db:
            sources = [r[0] for r in db.execute(
                "SELECT source FROM metric_snapshots ORDER BY id")]
        self.assertIn("health", sources)


if __name__ == "__main__":
    unittest.main()
