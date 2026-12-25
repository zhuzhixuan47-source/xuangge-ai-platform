"""web.fetch 只读工具 + 知识库测试（全离线 Mock，默认禁用）。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import build_chat_service, route_task  # noqa: E402
from xg_platform.knowledge_base import KnowledgeBase, knowledge_stats  # noqa: E402
from xg_platform.readonly_agent_loop import (  # noqa: E402
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)
from xg_platform.agent_runtime import AgentRuntime  # noqa: E402
from xg_platform.web_fetch import (  # noqa: E402
    WebFetchConfig, WebFetchDeniedError, WebFetchError,
    WebFetchNotEnabledError, WebFetcher, WebResponse, html_to_text,
    web_fetch,
)

PUBLIC_IP = ["93.184.216.34"]
HTML = (
    "<html><head><title>Python 文档</title>"
    "<style>body{color:red}</style>"
    "<script>alert('x')</script></head>"
    "<body><h1>asyncio 指南</h1>"
    "<p>asyncio 是编写并发代码的库，使用 async/await 语法。</p>"
    "<p>事件循环负责调度协程。</p></body></html>")


def make_fetcher(*, enabled=True, transport=None, resolver=None,
                 **config_kwargs):
    calls = []

    def default_transport(url, timeout, max_bytes):
        calls.append(url)
        return WebResponse(200, {"content-type": "text/html; charset=utf-8"},
                           HTML.encode("utf-8"))

    fetcher = WebFetcher(
        WebFetchConfig(transport_enabled=enabled, **config_kwargs),
        transport=transport or default_transport,
        resolver=resolver or (lambda host: list(PUBLIC_IP)))
    return fetcher, calls


class WebFetchValidationTests(unittest.TestCase):
    def test_allowlist_outside_domain_refused(self):
        fetcher, calls = make_fetcher()
        with self.assertRaises(WebFetchDeniedError):
            fetcher.fetch("https://example.com/page")
        self.assertEqual(calls, [])

    def test_ssrf_private_and_local_refused(self):
        for url, resolver in (
            ("https://docs.python.org/3/",
             lambda host: ["127.0.0.1"]),
            ("https://docs.python.org/3/",
             lambda host: ["10.0.0.5"]),
            ("https://docs.python.org/3/",
             lambda host: ["169.254.169.254"]),
            ("https://docs.python.org/3/",
             lambda host: ["::1"]),
            ("https://docs.python.org/3/",
             lambda host: ["93.184.216.34", "192.168.1.1"]),
        ):
            fetcher, calls = make_fetcher(resolver=resolver)
            with self.assertRaises(WebFetchDeniedError, msg=url):
                fetcher.fetch(url)
            self.assertEqual(calls, [])

    def test_ip_literal_localhost_http_userinfo_port_refused(self):
        fetcher, calls = make_fetcher()
        for url in (
            "https://127.0.0.1/admin",
            "https://[::1]/",
            "https://localhost/",
            "https://docs.python.org.local/",
            "http://docs.python.org/3/",
            "file:///etc/passwd",
            "https://user:pass@docs.python.org/3/",
            "https://docs.python.org:8443/3/",
            "https://docs.python.org.evil.com/3/",
        ):
            with self.assertRaises(WebFetchDeniedError, msg=url):
                fetcher.validate_url(url)
        self.assertEqual(calls, [])

    def test_default_disabled_no_request(self):
        fetcher, calls = make_fetcher(enabled=False)
        with self.assertRaises(WebFetchNotEnabledError):
            fetcher.fetch("https://docs.python.org/3/")
        self.assertEqual(calls, [])
        # handler 默认禁用：校验通过后 not_enabled，不发请求
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XG_ENABLE_WEB_FETCH", None)
            payload = json.loads(web_fetch(
                {"url": "https://docs.python.org/3/"}))
        self.assertEqual(payload["status"], "not_enabled")
        with self.assertRaises(WebFetchDeniedError):
            web_fetch({"url": "https://example.com/"})

    def test_config_file_default_disabled(self):
        config = WebFetchConfig.from_file(ROOT / "config" / "web_fetch.json")
        self.assertFalse(config.transport_enabled)
        self.assertIn("docs.python.org", config.allowed_domains)
        missing = WebFetchConfig.from_file(ROOT / "config" / "nope.json")
        self.assertFalse(missing.transport_enabled)


class WebFetchMockTests(unittest.TestCase):
    def test_mock_fetch_parses_html_summary(self):
        fetcher, calls = make_fetcher()
        result = fetcher.fetch("https://docs.python.org/3/library/asyncio.html")
        self.assertEqual(calls,
                         ["https://docs.python.org/3/library/asyncio.html"])
        self.assertEqual(result.title, "Python 文档")
        self.assertIn("asyncio 是编写并发代码的库", result.text)
        self.assertNotIn("alert", result.text)
        self.assertNotIn("color:red", result.text)
        self.assertIn("asyncio", result.summary)
        self.assertEqual(result.status, 200)

    def test_redirect_revalidated_against_allowlist(self):
        def transport(url, timeout, max_bytes):
            if "start" in url:
                return WebResponse(
                    302, {"location": "https://example.com/evil"}, b"")
            return WebResponse(200, {"content-type": "text/plain"},
                               b"ok")

        fetcher, _ = make_fetcher(transport=transport)
        with self.assertRaises(WebFetchDeniedError):
            fetcher.fetch("https://docs.python.org/start")

        def good_transport(url, timeout, max_bytes):
            if "start" in url:
                return WebResponse(
                    302, {"location": "/3/"}, b"")
            return WebResponse(200, {"content-type": "text/plain"},
                               "最终页面".encode("utf-8"))

        fetcher, _ = make_fetcher(transport=good_transport)
        result = fetcher.fetch("https://docs.python.org/start")
        self.assertEqual(result.final_url, "https://docs.python.org/3/")
        self.assertEqual(result.text, "最终页面")

    def test_size_cap_and_content_type_and_status(self):
        big = WebResponse(200, {"content-type": "text/plain"},
                          b"x" * 5000)
        fetcher, _ = make_fetcher(
            transport=lambda u, t, m: big, max_bytes=1024)
        result = fetcher.fetch("https://www.okx.com/markets")
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.text), 1024)

        binary = WebResponse(200, {"content-type": "application/pdf"},
                             b"%PDF")
        fetcher, _ = make_fetcher(transport=lambda u, t, m: binary)
        with self.assertRaises(WebFetchError):
            fetcher.fetch("https://www.okx.com/x.pdf")

        missing = WebResponse(404, {"content-type": "text/html"}, b"no")
        fetcher, _ = make_fetcher(transport=lambda u, t, m: missing)
        with self.assertRaises(WebFetchError):
            fetcher.fetch("https://www.okx.com/nope")

    def test_html_to_text(self):
        title, text = html_to_text(HTML)
        self.assertEqual(title, "Python 文档")
        self.assertIn("事件循环负责调度协程", text)


class KnowledgeBaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.kb = KnowledgeBase(
            Path(self.temp.name) / "knowledge.sqlite3")

    def test_add_search_with_citation_and_dedupe(self):
        fetcher, _ = make_fetcher()
        result = fetcher.fetch("https://docs.python.org/3/library/asyncio.html")
        doc_id = self.kb.add_fetch_result(result)
        again = self.kb.add_fetch_result(result)
        self.assertEqual(doc_id, again)
        self.assertEqual(self.kb.count(), 1)
        hits = self.kb.search("asyncio 并发")
        self.assertTrue(hits)
        self.assertEqual(hits[0].source_type, "web")
        self.assertIn("docs.python.org", hits[0].citation(1))
        self.assertIn("asyncio", hits[0].snippet)

    def test_document_ingest_and_chinese_search(self):
        self.kb.add_document(
            title="平台说明", source_label="docs/AGENT_RUNTIME.md",
            content="Guardian 授权与审计是平台安全地基，写操作需人工审批。")
        hits = self.kb.search("人工审批")
        self.assertTrue(hits)
        self.assertEqual(hits[0].source, "docs/AGENT_RUNTIME.md")
        self.assertEqual(self.kb.search("不存在的词组xyz"), [])

    def test_like_fallback_when_fts_unavailable(self):
        self.kb.add(title="t", source="manual:1",
                    content="kill switch 熔断保护", source_type="manual")
        self.kb.fts_available = False
        hits = self.kb.search("熔断")
        self.assertTrue(hits)

    def test_validation_and_stats_degrade(self):
        with self.assertRaises(ValueError):
            self.kb.add(title="t", source="", content="x")
        with self.assertRaises(ValueError):
            self.kb.add(title="t", source="s", content="  ")
        with self.assertRaises(ValueError):
            self.kb.add(title="t", source="s", content="x",
                        source_type="evil")
        stats = knowledge_stats(Path(self.temp.name) / "missing")
        self.assertFalse(stats["available"])
        self.assertEqual(stats["count"], 0)
        self.kb.add(title="t", source="manual:2", content="内容")
        stats = knowledge_stats(Path(self.temp.name))
        self.assertTrue(stats["available"])
        self.assertEqual(stats["count"], 1)


class LoopAndChatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.data.mkdir(parents=True)

    def test_loop_default_blocked_and_enabled_not_enabled_handler(self):
        runtime = AgentRuntime(ROOT / "config" / "agents.json")
        from dataclasses import replace
        engineering = runtime.agents["engineering"]
        runtime.agents["engineering"] = replace(
            engineering, enabled=True,
            permissions=("project.read", "web.read"))
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.data / "tool_audit.sqlite3",
            agents=runtime.agents)
        loop = ReadOnlyAgentLoop(agent_runtime=runtime,
                                 tool_gateway=gateway)
        blocked = loop.run(
            agent_id="engineering", task_id="t1", goal="抓取文档",
            tool_id="web.fetch",
            arguments={"url": "https://docs.python.org/3/"})
        self.assertEqual(blocked.status, "blocked_web_not_enabled")
        self.assertFalse(blocked.execution_started)

        gateway2 = create_offline_readonly_tool_gateway(
            audit_database=self.data / "tool_audit2.sqlite3",
            agents=runtime.agents, enable_web_fetch=True)
        loop2 = ReadOnlyAgentLoop(agent_runtime=runtime,
                                  tool_gateway=gateway2,
                                  enable_web_fetch=True)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XG_ENABLE_WEB_FETCH", None)
            result = loop2.run(
                agent_id="engineering", task_id="t2", goal="抓取文档",
                tool_id="web.fetch",
                arguments={"url": "https://docs.python.org/3/"})
        self.assertEqual(result.status, "completed")
        self.assertEqual(json.loads(result.output)["status"],
                         "not_enabled")
        self.assertTrue(result.audit_id)

    def test_route_fetch_and_knowledge_chat(self):
        routed = route_task(
            "抓取 https://docs.python.org/3/library/asyncio.html")
        self.assertEqual(routed.tool_id, "web.fetch")
        self.assertEqual(routed.action, "execute")

        service = build_chat_service(
            root=ROOT, data_dir=self.data,
            registry_path=ROOT / "config" / "agents.json")
        service.knowledge.add_document(
            title="审批说明", source_label="docs/AGENT_RUNTIME.md",
            content="写操作需人工审批，批准后一次性执行并留审计。")
        reply = service.handle_text("根据知识库，写操作怎么审批？")
        self.assertEqual(reply.action, "knowledge")
        self.assertIn("docs/AGENT_RUNTIME.md", reply.output)
        self.assertIn("[1]", reply.output)
        text = service.handle_command("/knowledge 人工审批")
        self.assertIn("命中", text)
        empty = service.handle_command("/knowledge 不存在的词组xyz")
        self.assertIn("无命中", empty)

    def test_knowledge_cli(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")

        def run(*args):
            return subprocess.run(
                [sys.executable, str(ROOT / "tools" / "knowledge.py"),
                 "--data-dir", str(self.data), *args],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=60, env=env)

        proc = run("add-file", "docs/PLATFORM_FIXTURE.md")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = run("search", "Guardian")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("命中", proc.stdout)
        proc = run("list")
        self.assertIn("知识库共 1 条", proc.stdout)
        # fetch 未 --enable 拒绝且不发请求
        proc = run("fetch", "https://docs.python.org/3/")
        self.assertEqual(proc.returncode, 2)
        # allowlist 外即使 --enable 也拒绝（校验先于 transport）
        proc = run("fetch", "https://example.com/", "--enable")
        self.assertEqual(proc.returncode, 2)
        # 仓库外文件拒绝
        proc = run("add-file", "../outside.md")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
