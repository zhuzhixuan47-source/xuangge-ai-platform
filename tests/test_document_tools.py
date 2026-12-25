"""Document parse / data analysis / report generation tests (offline)."""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import AgentChatService, route_task  # noqa: E402
from xg_platform.agent_runtime import AgentRuntime  # noqa: E402
from xg_platform.document_tools import (  # noqa: E402
    analyze_csv_text, build_platform_report, data_analyze, doc_parse,
    parse_document_text, submit_report,
)
from xg_platform.project_readonly_handlers import (  # noqa: E402
    ReadOnlyHandlerError, _open_binary_with_retry,
)
from xg_platform.readonly_agent_loop import (  # noqa: E402
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)
from xg_platform.registry import load_registry  # noqa: E402
from dataclasses import replace  # noqa: E402


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ParseTests(unittest.TestCase):
    def test_markdown_outline_tables_code(self):
        result = parse_document_text(
            "doc.md",
            "# 标题\n\n引言段落。\n\n## 第一节\n\n```py\nx=1\n```\n\n"
            "| a | b |\n|---|---|\n| 1 | 2 |\n\n[链接](https://x.y)\n")
        self.assertEqual(result["format"], "markdown")
        self.assertEqual([h["title"] for h in result["outline"]],
                         ["标题", "第一节"])
        self.assertEqual(result["tables"], 1)
        self.assertEqual(result["code_blocks"], 1)
        self.assertEqual(result["links"], 1)
        self.assertEqual(result["first_paragraph"], "引言段落。")

    def test_csv_table_stats(self):
        result = parse_document_text(
            "data.csv", "name,price\nbtc,100\neth,200\nbtc,\n")
        self.assertEqual(result["format"], "csv")
        self.assertEqual(result["rows"], 3)
        price = result["columns"][1]
        self.assertEqual(price["type"], "numeric")
        self.assertEqual(price["numeric"]["mean"], 150.0)
        self.assertEqual(price["empty"], 1)
        self.assertEqual(result["columns"][0]["unique"], 2)

    def test_json_structure_summary(self):
        result = parse_document_text(
            "cfg.json", json.dumps({"a": [1, 2, {"b": "x"}], "c": True}))
        self.assertEqual(result["format"], "json")
        self.assertEqual(result["root_type"], "dict")
        self.assertEqual(result["top_keys"], ["a", "c"])
        self.assertGreaterEqual(result["max_depth"], 3)
        self.assertEqual(result["type_counts"]["number"], 2)
        with self.assertRaises(ReadOnlyHandlerError):
            parse_document_text("bad.json", "{not json")

    def test_log_error_aggregation(self):
        text = (
            "2026-12-25T20:00:00 INFO start\n"
            "2026-12-25T20:01:00 ERROR timeout 123\n"
            "2026-12-25T20:02:00 ERROR timeout 456\n"
            "2026-12-25T20:03:00 WARN slow\n")
        result = parse_document_text("app.log", text)
        self.assertEqual(result["format"], "log")
        self.assertEqual(result["level_counts"]["ERROR"], 2)
        self.assertEqual(result["error_lines"], 2)
        self.assertEqual(result["top_errors"][0]["count"], 2)
        self.assertEqual(result["first_timestamp"],
                         "2026-12-25T20:00:00")

    def test_doc_parse_handler_project_confined(self):
        result = json.loads(doc_parse({"path": "docs/PLATFORM_FIXTURE.md"}))
        self.assertEqual(result["format"], "markdown")
        self.assertTrue(result["outline"])
        for bad in ("../secret.md", "/etc/passwd", ".env",
                    "src/xg_platform/document_tools.py"):
            with self.assertRaises(ReadOnlyHandlerError):
                doc_parse({"path": bad})


class OpenRetryTests(unittest.TestCase):
    def test_transient_permission_error_retried(self):
        # Windows: antivirus/transfer briefly holds a freshly
        # synced file exclusively; open must retry, not fail.
        import io
        calls = {"n": 0}

        def flaky(_path):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError("sharing violation")
            return io.BytesIO(b"ok")

        stream = _open_binary_with_retry(
            Path("x.md"), opener=flaky, attempts=5, delay=0)
        self.assertEqual(stream.read(), b"ok")
        self.assertEqual(calls["n"], 3)

    def test_persistent_permission_error_raises(self):
        def locked(_path):
            raise PermissionError("sharing violation")

        with self.assertRaises(PermissionError):
            _open_binary_with_retry(
                Path("x.md"), opener=locked, attempts=3, delay=0)


class AnalyzeTests(unittest.TestCase):
    def test_stats_trend_anomalies(self):
        rows = "\n".join(f"{i},{10 + i}" for i in range(20))
        result = analyze_csv_text(f"idx,price\n{rows}\n20,500\n")
        price = result["columns"][1]
        self.assertEqual(price["stats"]["count"], 21)
        self.assertEqual(price["trend"]["direction"], "up")
        self.assertTrue(price["anomalies"])
        self.assertEqual(price["anomalies"][0]["value"], 500.0)
        self.assertEqual(price["anomalies"][0]["row"], 20)

    def test_column_selection_and_errors(self):
        result = analyze_csv_text("a,b\n1,x\n2,y\n", "a")
        self.assertEqual([c["name"] for c in result["columns"]], ["a"])
        with self.assertRaises(ReadOnlyHandlerError):
            analyze_csv_text("a,b\n1,x\n", "missing")
        with self.assertRaises(ReadOnlyHandlerError):
            analyze_csv_text("a,b\n1,x\n", "b")

    def test_data_analyze_handler_csv_only(self):
        with self.assertRaises(ReadOnlyHandlerError):
            data_analyze({"path": "docs/PLATFORM_FIXTURE.md", "column": ""})
        with self.assertRaises(ReadOnlyHandlerError):
            data_analyze({"path": "../x.csv", "column": ""})


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "config").mkdir()
        (self.root / "data").mkdir()
        (self.root / "config" / "write_policy.json").write_text(
            json.dumps({"auto_approve": {
                "enabled": True, "max_bytes": 65536,
                "rate_limit": 20, "rate_window_seconds": 3600,
                "denied_prefixes": ["config/"]}}), encoding="utf-8")

    def test_build_report_degrades_without_data(self):
        report = build_platform_report(
            data_dir=self.root / "data",
            generated_at="2026-12-25 21:00:00 CST")
        for marker in ("运行报告", "能力评估", "最近任务", "自主目标",
                       "策略回测汇总", "非实盘"):
            self.assertIn(marker, report)

    def test_submit_report_auto_approved_and_executed(self):
        result = submit_report(root=self.root,
                               data_dir=self.root / "data")
        self.assertTrue(result["executed"])
        self.assertEqual(result["status"], "executed")
        written = (self.root / "data" / "reports"
                   / "platform_report.md").read_text(encoding="utf-8")
        self.assertIn("能力评估", written)

    def test_submit_report_pending_when_policy_off(self):
        (self.root / "config" / "write_policy.json").write_text(
            json.dumps({"auto_approve": {"enabled": False}}),
            encoding="utf-8")
        result = submit_report(root=self.root,
                               data_dir=self.root / "data")
        self.assertFalse(result["executed"])
        self.assertEqual(result["status"], "pending")
        self.assertFalse((self.root / "data" / "reports"
                          / "platform_report.md").exists())


class LoopChatCliTests(unittest.TestCase):
    def test_loop_doc_parse_ticket_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = AgentRuntime(ROOT / "config" / "agents.json")
            engineering = runtime.agents["engineering"]
            runtime.agents["engineering"] = replace(
                engineering, enabled=True,
                permissions=("project.read",))
            from xg_platform.agent_runtime import SafePlanningAgent
            runtime.handlers["engineering"] = SafePlanningAgent()
            gateway = create_offline_readonly_tool_gateway(
                audit_database=Path(temp) / "audit.sqlite3",
                agents=runtime.agents)
            loop = ReadOnlyAgentLoop(
                agent_runtime=runtime, tool_gateway=gateway)
            result = loop.run(
                agent_id="engineering", task_id="t1",
                goal="解析文档", tool_id="doc.parse",
                arguments={"path": "docs/PLATFORM_FIXTURE.md"})
            self.assertEqual(result.status, "completed")
            self.assertTrue(result.audit_id)
            self.assertEqual(json.loads(result.output)["format"],
                             "markdown")

    def test_chat_routing(self):
        self.assertEqual(
            route_task("解析 docs/PLATFORM_FIXTURE.md").tool_id, "doc.parse")
        routed = route_task("分析 data/x.csv 的 price 列")
        self.assertEqual(routed.tool_id, "data.analyze")
        self.assertEqual(routed.arguments["column"], "price")
        self.assertEqual(route_task("生成报告").action, "report")

    def test_chat_report_end_to_end(self):
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp) / "data"
            service = AgentChatService(
                root=ROOT, data_dir=data_dir,
                registry_path=ROOT / "config" / "agents.json")
            reply = service.handle_text("生成报告")
            # 仓库 write_policy 已开启始终允许 → 自动执行落盘
            self.assertEqual(reply.status, "completed")
            self.assertTrue(
                (ROOT / "data" / "reports"
                 / "platform_report.md").is_file())

    def test_cli_parse_and_dashboard_section(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "documents.py"),
             "parse", "docs/PLATFORM_FIXTURE.md"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["format"], "markdown")
        dashboard = _load_dashboard()
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            (data_dir / "reports").mkdir()
            (data_dir / "reports" / "platform_report.md").write_text(
                "# 报告\n", encoding="utf-8")
            page = dashboard.render_html(
                dashboard.collect_dashboard(data_dir))
            self.assertIn("DOCUMENTS", page)
            self.assertIn("platform_report.md", page)


if __name__ == "__main__":
    unittest.main()
