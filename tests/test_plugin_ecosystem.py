"""插件生态深化测试（新插件/目录评分/依赖校验/沙箱配额/越权拒绝）。"""
import copy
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
from xg_platform.plugin_format_tools import convert_format  # noqa: E402
from xg_platform.plugin_math_tools import evaluate, statistics_tool  # noqa: E402
from xg_platform.plugin_text_analysis import sentiment, summarize  # noqa: E402
from xg_platform.plugins import (  # noqa: E402
    PluginError, PluginQuota, PluginUsageStore, collect_plugins,
    enabled_plugins, load_catalog, load_plugins, parse_plugin,
    plugin_tool_owners, plugin_tool_registrations, search_catalog,
    set_plugin_enabled)
from xg_platform.readonly_agent_loop import (  # noqa: E402
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway)


def _manifest(name):
    return json.loads(
        (ROOT / "plugins" / f"{name}.json").read_text(encoding="utf-8"))


class FormatToolTests(unittest.TestCase):
    def convert(self, text, source, target):
        return json.loads(convert_format(
            {"text": text, "from_format": source, "to_format": target}))

    def test_json_yaml_csv_roundtrip(self):
        payload = self.convert(
            '{"name": "轩哥", "age": 30, "tags": ["ai", "量化"],'
            ' "nested": {"ok": true, "score": 1.5}}', "json", "yaml")
        self.assertIn("name: 轩哥", payload["result"])
        back = self.convert(payload["result"], "yaml", "json")
        self.assertEqual(json.loads(back["result"])["nested"]["score"], 1.5)
        csv_payload = self.convert(
            '[{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]', "json", "csv")
        self.assertEqual(csv_payload["result"], "a,b\n1,x\n2,y")
        records = self.convert("a,b\n1,x\n2,", "csv", "json")
        self.assertEqual(json.loads(records["result"]),
                         [{"a": "1", "b": "x"}, {"a": "2", "b": None}])
        yaml_list = self.convert(
            "items:\n  - name: 甲\n    qty: 2\n  - name: 乙\n    qty: 3",
            "yaml", "json")
        self.assertEqual(
            json.loads(yaml_list["result"])["items"][1]["qty"], 3)

    def test_format_rejections(self):
        for args in (
                {"text": "{bad", "from_format": "json",
                 "to_format": "yaml"},
                {"text": "a: &anchor 1", "from_format": "yaml",
                 "to_format": "json"},
                {"text": "a: 1\na: 2", "from_format": "yaml",
                 "to_format": "json"},
                {"text": "1", "from_format": "xml", "to_format": "json"},
                {"text": '"scalar"', "from_format": "json",
                 "to_format": "csv"},
                {"text": "a,b\n1", "from_format": "csv",
                 "to_format": "json"}):
            with self.assertRaises(ValueError, msg=str(args)):
                convert_format(args)


class TextAnalysisTests(unittest.TestCase):
    def test_sentiment_positive_negative_negation(self):
        good = json.loads(sentiment(
            {"text": "这个平台非常好，稳定可靠，我很满意"}))
        self.assertEqual(good["label"], "positive")
        self.assertGreater(good["score"], 0.15)
        bad = json.loads(sentiment(
            {"text": "系统故障卡顿，体验糟糕，让人失望"}))
        self.assertEqual(bad["label"], "negative")
        negated = json.loads(sentiment({"text": "这个结果不好"}))
        self.assertEqual(negated["label"], "negative")
        neutral = json.loads(sentiment({"text": "今天是星期六"}))
        self.assertEqual(neutral["label"], "neutral")

    def test_summarize_extractive(self):
        text = ("智能体平台需要安全门。安全门保护平台不被越权调用。"
                "今天天气晴朗适合散步。审计员复核安全门与平台状态。")
        payload = json.loads(summarize(
            {"text": text, "max_sentences": 2}))
        self.assertEqual(payload["sentences_total"], 4)
        self.assertEqual(payload["sentences_kept"], 2)
        self.assertIn("安全", payload["summary"])
        with self.assertRaises(ValueError):
            summarize({"text": text, "max_sentences": 0})


class MathToolTests(unittest.TestCase):
    def test_evaluate_safe(self):
        self.assertEqual(json.loads(evaluate(
            {"expression": "1+2*3"}))["result"], 7)
        self.assertEqual(json.loads(evaluate(
            {"expression": "sqrt(16)+2**3"}))["result"], 12)
        self.assertAlmostEqual(json.loads(evaluate(
            {"expression": "pi*2"}))["result"], 6.2831853072, places=9)

    def test_evaluate_rejections(self):
        for expr in ("__import__('os')", "os.system('x')", "[1,2][0]",
                     "x+1", "2**999", "1/0", "open('f')",
                     "(1).__class__", "lambda: 1"):
            with self.assertRaises(ValueError, msg=expr):
                evaluate({"expression": expr})

    def test_statistics(self):
        payload = json.loads(statistics_tool({"text": "1,2,3,4"}))
        self.assertEqual(payload["count"], 4)
        self.assertEqual(payload["mean"], 2.5)
        self.assertEqual(payload["median"], 2.5)
        with self.assertRaises(ValueError):
            statistics_tool({"text": "1,abc"})


class CatalogDependencyTests(unittest.TestCase):
    def test_builtin_catalog_and_search(self):
        plugins = load_plugins(ROOT / "plugins")
        self.assertEqual(sorted(plugins), [
            "format_tools", "math_tools", "text_analysis", "text_tools"])
        entries = load_catalog(ROOT / "plugins")
        self.assertEqual(len(entries), 4)
        self.assertTrue(all(0 < e["rating"] <= 5 for e in entries))
        self.assertEqual(
            [r["name"] for r in search_catalog("数学", ROOT / "plugins")],
            ["math_tools"])
        self.assertEqual(
            [r["name"] for r in search_catalog(
                "format.convert", ROOT / "plugins")], ["format_tools"])

    def test_catalog_drift_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for path in (ROOT / "plugins").glob("*.json"):
                (directory / path.name).write_text(
                    path.read_text(encoding="utf-8"), encoding="utf-8")
            catalog = json.loads(
                (directory / "catalog.json").read_text(encoding="utf-8"))
            catalog["plugins"][0]["rating"] = 1.0
            (directory / "catalog.json").write_text(
                json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(PluginError):
                load_catalog(directory)

    def test_dependency_validation(self):
        base = _manifest("text_analysis")
        for deps in ([{"name": "nope"}],
                     [{"name": "text_tools", "min_version": "9.0.0"}],
                     [{"name": "text_analysis"}],
                     [{"name": "text_tools"}, {"name": "text_tools"}],
                     [{"name": "text_tools", "evil": 1}]):
            data = copy.deepcopy(base)
            data["dependencies"] = deps
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                (directory / "text_tools.json").write_text(json.dumps(
                    _manifest("text_tools"), ensure_ascii=False),
                    encoding="utf-8")
                (directory / "text_analysis.json").write_text(
                    json.dumps(data, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(PluginError, msg=str(deps)):
                    load_plugins(directory)
        bad_rating = _manifest("math_tools")
        bad_rating["rating"] = 9
        with self.assertRaises(PluginError):
            parse_plugin(bad_rating)

    def test_enable_dependency_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with self.assertRaises(PluginError):
                set_plugin_enabled("text_analysis", True,
                                   plugins_dir=ROOT / "plugins",
                                   data_dir=data_dir)
            set_plugin_enabled("text_tools", True,
                               plugins_dir=ROOT / "plugins",
                               data_dir=data_dir)
            set_plugin_enabled("text_analysis", True,
                               plugins_dir=ROOT / "plugins",
                               data_dir=data_dir)
            with self.assertRaises(PluginError):
                set_plugin_enabled("text_tools", False,
                                   plugins_dir=ROOT / "plugins",
                                   data_dir=data_dir)
            names = [p.name for p in enabled_plugins(
                ROOT / "plugins", data_dir=data_dir)]
            self.assertEqual(names, ["text_analysis", "text_tools"])


class QuotaTests(unittest.TestCase):
    def test_usage_store_quota_and_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PluginUsageStore(
                Path(tmp), PluginQuota(max_calls_per_day=2,
                                       max_output_chars_per_day=100))
            self.assertEqual(store.check("math_tools"), (True, ""))
            store.record("math_tools", "math.evaluate",
                         output_chars=40, success=True)
            store.record("math_tools", "math.evaluate",
                         output_chars=40, success=False)
            allowed, reason = store.check("math_tools")
            self.assertFalse(allowed)
            self.assertIn("配额", reason)
            usage = store.today_usage()["math_tools"]
            self.assertEqual(usage["calls"], 2)
            self.assertEqual(usage["failures"], 1)
            (Path(tmp) / "plugin_usage.json").write_text(
                "{broken", encoding="utf-8")
            with self.assertRaises(PluginError):
                store.check("math_tools")

    def _loop(self, tmp, quota):
        plugins = load_plugins(ROOT / "plugins")
        enabled = (plugins["math_tools"],)
        registrations = plugin_tool_registrations(enabled)
        runtime = AgentRuntime(ROOT / "config" / "agents.json")
        from dataclasses import replace
        engineering = runtime.agents["engineering"]
        runtime.agents["engineering"] = replace(
            engineering, enabled=True,
            permissions=("project.read", "text.process"))
        gateway = create_offline_readonly_tool_gateway(
            audit_database=Path(tmp) / "audit.sqlite3",
            agents=runtime.agents, plugin_tools=registrations)
        store = PluginUsageStore(Path(tmp), quota)
        loop = ReadOnlyAgentLoop(
            agent_runtime=runtime, tool_gateway=gateway,
            plugin_tools=registrations, plugin_usage_store=store,
            plugin_tool_owners=plugin_tool_owners(enabled))
        return loop, store

    def test_loop_quota_blocks_before_ticket(self):
        with tempfile.TemporaryDirectory() as tmp:
            loop, store = self._loop(
                tmp, PluginQuota(max_calls_per_day=1))
            first = loop.run(agent_id="engineering", task_id="q1",
                             goal="计算", tool_id="math.evaluate",
                             arguments={"expression": "1+1"})
            self.assertEqual(first.status, "completed", first.summary)
            self.assertIn('"result": 2', first.output)
            second = loop.run(agent_id="engineering", task_id="q2",
                              goal="计算", tool_id="math.evaluate",
                              arguments={"expression": "2+2"})
            self.assertEqual(second.status, "blocked_plugin_quota")
            self.assertFalse(second.execution_started)
            self.assertIsNone(second.audit_id)
            self.assertEqual(
                store.today_usage()["math_tools"]["calls"], 1)

    def test_collect_plugins_usage_and_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = collect_plugins(ROOT / "plugins", data_dir=Path(tmp))
            self.assertIsNone(data["error"])
            self.assertEqual(data["catalog"]["entries"], 4)
            self.assertEqual(data["quota"]["max_calls_per_day"], 200)
            row = next(r for r in data["plugins"]
                       if r["name"] == "text_analysis")
            self.assertEqual(row["category"], "文本分析")
            self.assertEqual(row["dependencies"][0]["name"], "text_tools")
            self.assertEqual(row["usage_today"]["calls"], 0)


class RoutingAndCliTests(unittest.TestCase):
    def test_route_new_plugin_tools(self):
        cases = {
            "情感分析：今天很开心": "text.sentiment",
            "文本摘要：第一句。第二句。": "text.summarize",
            "数值统计：1,2,3": "math.statistics",
            "计算：1+2*3": "math.evaluate",
            '格式转换 json转yaml：{"a": 1}': "format.convert",
        }
        for goal, tool_id in cases.items():
            self.assertEqual(route_task(goal).tool_id, tool_id, goal)

    def test_chat_end_to_end_with_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "plugins").mkdir()
            for path in (ROOT / "plugins").glob("*.json"):
                (root / "plugins" / path.name).write_text(
                    path.read_text(encoding="utf-8"), encoding="utf-8")
            (root / "config").mkdir()
            (root / "config" / "agents.json").write_text(
                (ROOT / "config" / "agents.json").read_text(
                    encoding="utf-8"), encoding="utf-8")
            data_dir = root / "data"
            blocked = AgentChatService(
                root=root, data_dir=data_dir,
                registry_path=root / "config" / "agents.json")
            reply = blocked.handle_text("计算：6*7")
            self.assertNotEqual(reply.status, "completed")
            set_plugin_enabled("text_tools", True,
                               plugins_dir=root / "plugins",
                               data_dir=data_dir)
            set_plugin_enabled("text_analysis", True,
                               plugins_dir=root / "plugins",
                               data_dir=data_dir)
            set_plugin_enabled("math_tools", True,
                               plugins_dir=root / "plugins",
                               data_dir=data_dir)
            service = AgentChatService(
                root=root, data_dir=data_dir,
                registry_path=root / "config" / "agents.json")
            reply = service.handle_text("计算：6*7")
            self.assertEqual(reply.status, "completed", reply.output)
            self.assertIn("42", reply.output)
            reply = service.handle_text("情感分析：平台稳定可靠，非常满意")
            self.assertEqual(reply.status, "completed", reply.output)
            usage = PluginUsageStore(data_dir).today_usage()
            self.assertEqual(usage["math_tools"]["calls"], 1)
            self.assertEqual(usage["text_analysis"]["calls"], 1)
            self.assertIn("评分", service.handle_command("/plugins"))

    def test_cli_catalog_search_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            for argv, needle in (
                    (["catalog"], "插件目录 4 个"),
                    (["search", "格式"], "format_tools"),
                    (["usage"], "配额"),
                    (["list"], "依赖：text_tools")):
                proc = subprocess.run(
                    [sys.executable, str(ROOT / "tools" / "plugins.py"),
                     "--data-dir", tmp, *argv],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertIn(needle, proc.stdout)


if __name__ == "__main__":
    unittest.main()
