"""Security audit group A regression tests (tools/approval, offline).

Each class pins one audit fix: auto-approve scope floor, handler
binding, canonical approval DB + content hash, paper reduce_only,
strict bools, secret-like filenames + walk links, web/OKX transport
hardening, and sandbox indirect-access/audit-hook blocks. No real
network, no Listener/SCM, no real credentials.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform import extended_readonly_handlers as extended  # noqa: E402
from xg_platform import project_readonly_handlers as handlers  # noqa: E402
from xg_platform import web_fetch as web_fetch_module  # noqa: E402
from xg_platform import write_approval  # noqa: E402
from xg_platform.agent_runtime import AgentRuntime, SafePlanningAgent  # noqa: E402
from xg_platform.code_sandbox import (  # noqa: E402
    _BOOTSTRAP, CodeSandboxConfig, SandboxRejectedError,
    run_code_sandbox, validate_code,
)
from xg_platform.isolated_worker import HandlerRef  # noqa: E402
from xg_platform.okx_readonly import (  # noqa: E402
    MAX_RESPONSE_BYTES, OkxCallError, OkxReadOnlyClient,
    OkxReadOnlyConfig, _urllib_transport as okx_transport,
)
from xg_platform.paper_trading import (  # noqa: E402
    PaperAccount, PendingOrder, RiskRejectedError,
)
from xg_platform.policy import evaluate_action  # noqa: E402
from xg_platform.readonly_agent_loop import (  # noqa: E402
    ReadOnlyAgentLoop, SubprocessReadOnlyExecutor,
    create_offline_readonly_tool_gateway,
)
from xg_platform.registry import Agent, load_registry  # noqa: E402
from xg_platform.tool_gateway import ToolGateway, ToolSpec  # noqa: E402
from xg_platform.web_fetch import (  # noqa: E402
    WebFetchConfig, WebFetchDeniedError, WebFetcher,
)
from xg_platform.write_approval import (  # noqa: E402
    AutoApprovePolicy, WriteApprovalError, WriteApprovalGate,
    execute_approved_write,
)

SYMBOL = "BTC-USDT-SWAP"


def make_runtime():
    runtime = AgentRuntime(ROOT / "config" / "agents.json")
    engineering = runtime.agents["engineering"]
    runtime.agents["engineering"] = replace(
        engineering, enabled=True,
        permissions=("project.read", "text.process"))
    runtime.handlers["engineering"] = SafePlanningAgent()
    return runtime


class AutoApproveScopeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for name in ("docs", "config", "Config", "src", "SRC", "tools",
                     "tests", "skills", "plugins", "data/reports/sub"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.gate = WriteApprovalGate(
            root=self.root, db_path=self.root / "approvals.sqlite3",
            enabled=True, auto_approve=AutoApprovePolicy(enabled=True))

    def submit(self, path):
        return self.gate.submit(agent_id="engineering", path=path,
                                content="x\n", summary="t")

    def test_code_and_state_paths_go_to_human(self):
        for path in ("config/agents.json", "Config/agents.json",
                     "CONFIG/agents.json", "src/module.md", "SRC/x.md",
                     "tools/x.md", "tests/x.md", "skills/x.md",
                     "plugins/x.md", "docs/script.py", "script.py",
                     "data/state.json", "data/note.md",
                     "data/reports/sub/r.md", "data/reports/r.txt",
                     "token.txt", "docs/credentials.json"):
            with self.subTest(path=path):
                # Parent of CONFIG/ may not exist on case-sensitive FS.
                (self.root / Path(path).parent).mkdir(
                    parents=True, exist_ok=True)
                self.assertEqual(self.submit(path)["status"], "pending")

    def test_ordinary_text_still_auto_approved(self):
        for path in ("docs/note.md", "note.txt", "data/reports/r.md",
                     "data/reports/Report.MD"):
            with self.subTest(path=path):
                self.assertEqual(self.submit(path)["status"], "approved")

    def test_configured_prefixes_cannot_shrink_floor(self):
        policy = AutoApprovePolicy(enabled=True,
                                   denied_prefixes=("config/",))
        for path in ("src/x.md", "tests/x.py", "data/state.json",
                     "Config/x.json"):
            self.assertIsNotNone(policy.scope_reason(path, 1), path)
        self.assertIsNone(policy.scope_reason("docs/note.md", 1))

    def test_human_can_still_approve_out_of_scope(self):
        req = self.submit("src/module.md")
        self.gate.decide(req["request_id"], approve=True,
                         decided_by="Cameron")
        self.gate.execute(req["request_id"])
        self.assertEqual(
            (self.root / "src" / "module.md").read_text(encoding="utf-8"),
            "x\n")


class HandlerBindingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.audit = Path(self._tmp.name) / "audit.sqlite3"
        self.runtime = make_runtime()

    def gateway(self, plugin_tools):
        return create_offline_readonly_tool_gateway(
            audit_database=self.audit, agents=self.runtime.agents,
            plugin_tools=plugin_tools)

    def test_dangerous_handlers_refused_as_plugin_tools(self):
        dangerous = (
            HandlerRef("xg_platform.write_approval",
                       "execute_approved_write"),
            HandlerRef("xg_platform.code_sandbox", "code_run"),
            HandlerRef("xg_platform.code_sandbox", "test_run"),
            HandlerRef("xg_platform.paper_trading", "paper_trade"),
            HandlerRef("xg_platform.web_fetch", "web_fetch"),
            HandlerRef("xg_platform.okx_readonly", "okx_readonly_query"),
            # Built-in read handlers may not be re-registered either.
            HandlerRef("xg_platform.project_readonly_handlers",
                       "read_text"),
        )
        for ref in dangerous:
            spec = ToolSpec("text.evil", "disguised", "text.process",
                            "read_only", {"text": "string"})
            with self.subTest(handler=f"{ref.module}:{ref.function}"):
                with self.assertRaises(ValueError):
                    self.gateway(((spec, ref),))

    def test_plugin_binding_capability_and_schema_exact(self):
        ref = HandlerRef("xg_platform.plugin_text_tools", "word_count")
        wrong_cap = ToolSpec("text.wc", "d", "memory.read", "read_only",
                             {"text": "string"})
        with self.assertRaises(ValueError):
            self.gateway(((wrong_cap, ref),))
        wrong_schema = ToolSpec(
            "text.wc", "d", "text.process", "read_only",
            {"text": "string", "limit": "integer"})
        with self.assertRaises(ValueError):
            self.gateway(((wrong_schema, ref),))
        good = ToolSpec("text.wc", "d", "text.process", "read_only",
                        {"text": "string"})
        self.gateway(((good, ref),))  # legit registration still works

    def test_loop_blocks_gateway_with_swapped_handler(self):
        # Gateway assembled bypassing the factory: benign read spec
        # pointing at the write handler must be blocked in the loop.
        spec = ToolSpec("project.read_text", "d", "project.read",
                        "read_only", {"path": "string"})
        gateway = ToolGateway(
            (spec,),
            {"project.read_text": HandlerRef(
                "xg_platform.write_approval", "execute_approved_write")},
            self.audit, agents=self.runtime.agents,
            worker_executor=SubprocessReadOnlyExecutor())
        loop = ReadOnlyAgentLoop(agent_runtime=self.runtime,
                                 tool_gateway=gateway)
        result = loop.run(agent_id="engineering", task_id="t",
                          goal="read", tool_id="project.read_text",
                          arguments={"path": "docs/note.md"})
        self.assertEqual(result.status, "blocked_tool_not_readonly")
        self.assertFalse(result.execution_started)

    def test_loop_blocks_plugin_gateway_with_swapped_handler(self):
        spec = ToolSpec("text.wc", "d", "text.process", "read_only",
                        {"text": "string"})
        legit_ref = HandlerRef("xg_platform.plugin_text_tools",
                               "word_count")
        gateway = ToolGateway(
            (spec,),
            {"text.wc": HandlerRef("xg_platform.code_sandbox",
                                   "code_run")},
            self.audit, agents=self.runtime.agents,
            worker_executor=SubprocessReadOnlyExecutor())
        loop = ReadOnlyAgentLoop(
            agent_runtime=self.runtime, tool_gateway=gateway,
            plugin_tools=((spec, legit_ref),))
        result = loop.run(agent_id="engineering", task_id="t",
                          goal="count", tool_id="text.wc",
                          arguments={"text": "hello"})
        self.assertEqual(result.status, "blocked_tool_not_readonly")
        self.assertFalse(result.execution_started)


class ApprovalDbAndHashTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "data").mkdir()
        (self.root / "docs").mkdir()
        self.db = self.root / "data" / "approvals.sqlite3"
        self.gate = WriteApprovalGate(root=self.root, db_path=self.db,
                                      enabled=True)

    def approved(self, content="approved\n"):
        req = self.gate.submit(agent_id="engineering",
                               path="docs/note.md", content=content)
        self.gate.decide(req["request_id"], approve=True,
                         decided_by="Cameron")
        return req

    def test_handler_only_opens_canonical_queue(self):
        req = self.approved()
        with mock.patch.object(write_approval, "PROJECT_ROOT",
                               self.root):
            for bad in ("data/other.sqlite3",
                        "data/approvals_test_abc.sqlite3",
                        "approvals.sqlite3",
                        "../data/approvals.sqlite3",
                        "data/../data/approvals.sqlite3",
                        "data/sub/approvals.sqlite3"):
                with self.subTest(approval_db=bad):
                    with self.assertRaises(
                            handlers.ReadOnlyHandlerError):
                        execute_approved_write(
                            {"request_id": req["request_id"],
                             "approval_db": bad})
            result = json.loads(execute_approved_write(
                {"request_id": req["request_id"],
                 "approval_db": "data/approvals.sqlite3"}))
        self.assertEqual(result["status"], "executed")
        self.assertEqual(
            (self.root / "docs" / "note.md").read_text(encoding="utf-8"),
            "approved\n")

    def test_handler_refuses_symlinked_queue(self):
        req = self.approved()
        outside = self.root / "outside.sqlite3"
        outside.write_bytes(self.db.read_bytes())
        self.db.unlink()
        try:
            self.db.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation unavailable")
        with mock.patch.object(write_approval, "PROJECT_ROOT",
                               self.root):
            with self.assertRaises(handlers.ReadOnlyHandlerError):
                execute_approved_write(
                    {"request_id": req["request_id"],
                     "approval_db": "data/approvals.sqlite3"})

    def test_execute_refuses_tampered_content_or_hash(self):
        for column, value in (("content", "evil\n"),
                              ("content_sha256", "0" * 64)):
            with self.subTest(column=column):
                req = self.approved()
                with closing(sqlite3.connect(self.db)) as db:
                    db.execute(
                        f"UPDATE write_requests SET {column}=? "
                        "WHERE request_id=?",
                        (value, req["request_id"]))
                    db.commit()
                with self.assertRaises(WriteApprovalError):
                    self.gate.execute(req["request_id"])
                self.assertFalse((self.root / "docs" / "note.md").exists())
                self.assertEqual(
                    self.gate.get(req["request_id"])["status"], "approved")
                events = [e["event"] for e in
                          self.gate.audit_trail(req["request_id"])]
                self.assertIn("execute_refused", events)
                # Restore a consistent row for the next subtest.
                with closing(sqlite3.connect(self.db)) as db:
                    db.execute(
                        "UPDATE write_requests SET content=?, "
                        "content_sha256=? WHERE request_id=?",
                        ("approved\n",
                         hashlib.sha256(b"approved\n").hexdigest(),
                         req["request_id"]))
                    db.commit()


class PaperReduceOnlyTests(unittest.TestCase):
    def account(self, qty=0.1):
        acc = PaperAccount(initial_cash=10_000.0)
        acc.on_price(SYMBOL, 50_000.0)
        if qty:
            acc.place_order(symbol=SYMBOL, side="buy", qty=qty)
        return acc

    def test_reduce_only_cannot_open_flip_or_overclose(self):
        acc = self.account(qty=0)
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="sell", qty=0.1,
                            reduce_only=True)
        self.assertNotIn(SYMBOL, acc.positions)

        acc = self.account()
        with self.assertRaises(RiskRejectedError):  # same side = adding
            acc.place_order(symbol=SYMBOL, side="buy", qty=0.05,
                            reduce_only=True)
        with self.assertRaises(RiskRejectedError):  # flip remainder
            acc.place_order(symbol=SYMBOL, side="sell", qty=0.2,
                            reduce_only=True)
        self.assertAlmostEqual(acc.positions[SYMBOL].qty, 0.1)
        # A genuine reduction still works.
        acc.place_order(symbol=SYMBOL, side="sell", qty=0.04,
                        reduce_only=True)
        self.assertAlmostEqual(acc.positions[SYMBOL].qty, 0.06)

    def test_reduce_only_does_not_bypass_kill_switch(self):
        acc = self.account()
        acc.engage_kill_switch()
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="buy", qty=0.05,
                            reduce_only=True)
        # Genuine reduction under kill stays allowed.
        acc.place_order(symbol=SYMBOL, side="sell", qty=0.1,
                        reduce_only=True)
        self.assertNotIn(SYMBOL, acc.positions)

    def test_pending_reduce_only_rechecked_at_trigger(self):
        acc = self.account()
        acc.place_order(symbol=SYMBOL, side="sell", qty=0.1,
                        order_type="stop_loss", price=49_000.0,
                        reduce_only=True)
        acc.close_position(SYMBOL)
        fills = acc.on_price(SYMBOL, 48_950.0)
        self.assertEqual(fills, [])
        self.assertNotIn(SYMBOL, acc.positions)
        self.assertTrue(any(e["event"] == "risk_rejected"
                            for e in acc.audit))

    def test_two_pending_reduce_only_cannot_flip(self):
        acc = self.account()
        for _ in range(2):
            acc.place_order(symbol=SYMBOL, side="sell", qty=0.1,
                            order_type="stop_loss", price=49_000.0,
                            reduce_only=True)
        fills = acc.on_price(SYMBOL, 48_950.0)
        self.assertEqual(len(fills), 1)
        self.assertNotIn(SYMBOL, acc.positions)

    def test_pending_opening_blocked_by_kill_at_trigger(self):
        acc = self.account(qty=0)
        acc.place_order(symbol=SYMBOL, side="buy", qty=0.1,
                        order_type="limit", price=49_000.0)
        acc.engage_kill_switch()
        self.assertEqual(acc.on_price(SYMBOL, 48_900.0), [])
        self.assertNotIn(SYMBOL, acc.positions)

    def test_reduce_only_must_be_bool(self):
        acc = self.account()
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="sell", qty=0.1,
                            reduce_only="false")
        with self.assertRaises(ValueError):
            PendingOrder("x", SYMBOL, "sell", "limit", 0.1, 1.0, 1.0,
                         reduce_only="false")


class StrictBoolTests(unittest.TestCase):
    def registry_file(self, enabled_marker):
        agents = []
        for agent_id, mode in (("commander", "orchestrator"),
                               ("safety_supervisor", "policy")):
            item = {"id": agent_id, "mode": mode, "permissions": []}
            if enabled_marker is not ...:
                item["enabled"] = enabled_marker
            agents.append(item)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "agents.json"
        path.write_text(json.dumps(
            {"schema_version": 1, "agents": agents}), encoding="utf-8")
        return path

    def test_registry_enabled_strict_bool(self):
        for bad in ("false", "true", 1, 0):
            with self.subTest(enabled=bad):
                with self.assertRaises(ValueError):
                    load_registry(self.registry_file(bad))
        self.assertFalse(
            load_registry(self.registry_file(...))["commander"].enabled)
        self.assertTrue(
            load_registry(self.registry_file(True))["commander"].enabled)
        with self.assertRaises(ValueError):
            Agent(id="a", name="a", enabled="false", mode="specialist",
                  permissions=())

    def test_policy_explicit_approval_strict_bool(self):
        for bad in ("false", "true", 1, None):
            with self.subTest(explicit_approval=bad):
                self.assertFalse(evaluate_action(
                    "real_trade", explicit_approval=bad)["allowed"])
        self.assertTrue(evaluate_action(
            "real_trade", explicit_approval=True)["allowed"])


class SecretFilenameAndWalkTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        docs = self.root / "docs"
        docs.mkdir()
        (docs / "note.md").write_text("needle public\n", encoding="utf-8")
        (docs / "credential_store.py").write_text(
            "needle source\n", encoding="utf-8")
        for name in ("credentials.json", "token.txt", "secrets.txt",
                     "prod.env.txt", "access_token.txt",
                     "password.json", "api_key.txt"):
            (docs / name).write_text("needle secret\n", encoding="utf-8")
        (self.root / "token_store").mkdir()
        (self.root / "token_store" / "x.md").write_text(
            "needle secret\n", encoding="utf-8")

    def patched(self):
        return mock.patch.multiple(
            handlers, PROJECT_ROOT=self.root), mock.patch.multiple(
            extended, PROJECT_ROOT=self.root)

    def test_secret_like_files_refused_read_and_listing(self):
        patch_a, patch_b = self.patched()
        with patch_a, patch_b:
            for name in ("credentials.json", "token.txt", "secrets.txt",
                         "prod.env.txt", "access_token.txt",
                         "password.json", "api_key.txt"):
                with self.subTest(name=name):
                    with self.assertRaises(
                            handlers.ReadOnlyHandlerError):
                        handlers.read_text({"path": f"docs/{name}"})
            with self.assertRaises(handlers.ReadOnlyHandlerError):
                handlers.read_text({"path": "token_store/x.md"})
            listing = json.loads(handlers.list_directory(
                {"path": "docs"}))
            names = {entry["name"] for entry in listing["entries"]}
            self.assertIn("note.md", names)
            self.assertNotIn("credentials.json", names)
            self.assertNotIn("token.txt", names)
            # Mid-name mentions stay readable (no over-blocking).
            result = json.loads(handlers.read_text(
                {"path": "docs/credential_store.py"}))
            self.assertIn("needle source", result["content"])

    def test_grep_and_search_skip_secret_like_and_links(self):
        outside = self.root.parent / (self.root.name + "_outside")
        outside.mkdir(exist_ok=True)
        self.addCleanup(lambda: __import__("shutil").rmtree(
            outside, ignore_errors=True))
        (outside / "leak.md").write_text("needle outside\n",
                                         encoding="utf-8")
        try:
            (self.root / "docs" / "linked").symlink_to(
                outside, target_is_directory=True)
            (self.root / "docs" / "linked_file.md").symlink_to(
                outside / "leak.md")
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation unavailable")
        patch_a, patch_b = self.patched()
        with patch_a, patch_b:
            hits = json.loads(extended.grep_files(
                {"query": "needle", "path": "docs"}))["matches"]
            paths = {hit["path"] for hit in hits}
            self.assertEqual(
                paths, {"docs/note.md", "docs/credential_store.py"})
            found = json.loads(extended.search_files(
                {"pattern": "*.json", "path": "docs"}))["matches"]
            self.assertEqual(found, [])
            with self.assertRaises(handlers.ReadOnlyHandlerError):
                extended.grep_files(
                    {"query": "needle", "path": "token_store"})


class _FakeResponse:
    def __init__(self, body=b"ok", status=200, headers=None):
        self._body = body
        self.status = status
        self.headers = headers or {"content-type": "text/plain"}
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        self.read_sizes.append(size)
        return self._body[:size] if size >= 0 else self._body


class _FakeOpener:
    def __init__(self, response):
        self.response = response

    def open(self, request, timeout=None):
        return self.response


class WebFetchHardeningTests(unittest.TestCase):
    def test_empty_allowlist_never_falls_back_to_defaults(self):
        config = WebFetchConfig(allowed_domains=frozenset(),
                                transport_enabled=True)
        fetcher = WebFetcher(config, resolver=lambda host: ["93.184.0.1"])
        with self.assertRaises(WebFetchDeniedError):
            fetcher.validate_url("https://docs.python.org/3/")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "web_fetch.json"
            path.write_text(json.dumps(
                {"enabled": True, "allowed_domains": []}),
                encoding="utf-8")
            loaded = WebFetchConfig.from_file(path)
            self.assertEqual(loaded.allowed_domains, frozenset())
            self.assertTrue(loaded.transport_enabled)
            path.write_text(json.dumps(
                {"enabled": True, "allowed_domains": "docs.python.org"}),
                encoding="utf-8")
            loaded = WebFetchConfig.from_file(path)
            self.assertEqual(loaded.allowed_domains, frozenset())
            self.assertFalse(loaded.transport_enabled)

    def test_transport_disables_environment_proxy(self):
        captured = {}

        def fake_build_opener(*handler_objs):
            captured["handlers"] = handler_objs
            return _FakeOpener(_FakeResponse())

        with mock.patch.dict(os.environ,
                             {"HTTPS_PROXY": "http://127.0.0.1:9"}), \
                mock.patch.object(web_fetch_module, "build_opener",
                                  fake_build_opener):
            response = web_fetch_module._urllib_transport(
                "https://docs.python.org/3/", 5.0, 1024)
        self.assertEqual(response.status, 200)
        proxies = [h for h in captured["handlers"]
                   if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0].proxies, {})


class OkxHardeningTests(unittest.TestCase):
    ENV = {"OKX_API_KEY": "fake-key", "OKX_API_SECRET": "fake-secret",
           "OKX_PASSPHRASE": "fake-pass"}

    def client(self, transport):
        return OkxReadOnlyClient(
            config=OkxReadOnlyConfig(transport_enabled=True),
            transport=transport, environ=dict(self.ENV))

    def test_redirect_status_not_followed(self):
        seen = {}

        def transport(method, url, headers, body, timeout):
            seen.update(headers)
            return 302, ""

        with self.assertRaises(OkxCallError):
            self.client(transport).call("account_balance")
        self.assertIn("OK-ACCESS-KEY", seen)  # sent once, not re-sent

    def test_oversized_injected_response_refused(self):
        transport = lambda *a: (200, "x" * (MAX_RESPONSE_BYTES + 1))  # noqa: E731
        with self.assertRaises(OkxCallError):
            self.client(transport).call("market_ticker",
                                        {"instId": "BTC-USDT"})

    def test_urllib_transport_no_redirect_no_proxy_bounded(self):
        captured = {}
        response = _FakeResponse(body=b"x" * (MAX_RESPONSE_BYTES + 1))

        def fake_build_opener(*handler_objs):
            captured["handlers"] = handler_objs
            return _FakeOpener(response)

        with mock.patch.dict(os.environ,
                             {"HTTPS_PROXY": "http://127.0.0.1:9"}), \
                mock.patch.object(urllib.request, "build_opener",
                                  fake_build_opener):
            with self.assertRaises(OkxCallError):
                okx_transport("GET",
                              "https://www.okx.com/api/v5/market/ticker",
                              {"OK-ACCESS-KEY": "fake"}, "", 5.0)
        self.assertEqual(response.read_sizes, [MAX_RESPONSE_BYTES + 1])
        proxies = [h for h in captured["handlers"]
                   if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0].proxies, {})
        redirectors = [h for h in captured["handlers"]
                       if isinstance(
                           h, urllib.request.HTTPRedirectHandler)]
        self.assertEqual(len(redirectors), 1)
        self.assertIsNone(redirectors[0].redirect_request(
            None, None, 302, "Found", {},
            "https://evil.example/steal"))


class CodeSandboxHardeningTests(unittest.TestCase):
    def test_indirect_attribute_access_rejected(self):
        for code in (
                "import operator\nprint(operator.attrgetter('x'))",
                "from operator import attrgetter\nprint(attrgetter)",
                "from operator import itemgetter",
                "from operator import methodcaller",
                "import string\nprint(string.Formatter)",
                "from string import Formatter",
                "x = Formatter()\nprint(x.get_field('0', (), {}))",
                "print(x.attrgetter('__class__'))",
                "print(get_field)",
                "import json.tool",
        ):
            with self.subTest(code=code):
                with self.assertRaises(SandboxRejectedError):
                    validate_code(code)
        validate_code("import math, json\nprint(math.sqrt(4))")

    def test_normal_execution_still_works(self):
        # R8 M4: 默认禁用，显式开启才执行。
        result = run_code_sandbox(
            "import math, json, collections\n"
            "print(math.sqrt(16), json.dumps({'a': 1}))",
            config=CodeSandboxConfig(enabled=True))
        self.assertEqual(result["status"], "ok", result)
        self.assertIn("4.0", result["stdout"])

    def test_audit_hook_blocks_delete_and_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "victim.txt"
            other = Path(tmp) / "other.txt"
            subdir = Path(tmp) / "subdir"
            snippets = (
                f"import os\nos.remove({str(target)!r})",
                f"import os\nos.unlink({str(target)!r})",
                f"import os\nos.rename({str(target)!r}, {str(other)!r})",
                f"import os\nos.replace({str(target)!r}, {str(other)!r})",
                f"import os\nos.rmdir({str(subdir)!r})",
            )
            for code in snippets:
                target.write_text("keep\n", encoding="utf-8")
                subdir.mkdir(exist_ok=True)
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", _BOOTSTRAP,
                     "8000", "5"],
                    input=code, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=30)
                with self.subTest(code=code.splitlines()[-1]):
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("blocked in sandbox", proc.stderr)
                    self.assertTrue(target.exists())
                    self.assertTrue(subdir.exists())
                    self.assertFalse(other.exists())


if __name__ == "__main__":
    unittest.main()
