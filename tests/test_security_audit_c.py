"""Security audit group C regressions: dashboard/documents/provider/
intake/memory/console/backup hardening. Offline; subprocess (none
needed here) would use encoding=utf-8 per platform convention."""
import hashlib
import http.client
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard_c", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard = _load_dashboard()
EVIL = "<script>alert('xss-c')</script>"


class DashboardTests(unittest.TestCase):
    def test_pct_points_vs_fraction_and_string_safe(self):
        self.assertIn("+12.30%", dashboard._pct_points(12.3))
        self.assertIn("-3.00%", dashboard._pct_points(-3))
        self.assertEqual(dashboard._pct_frac(0.5), "50.0%")
        self.assertEqual(dashboard._pct(0.5), "50.0%")
        for bad in (EVIL, None, float("inf"), True, object()):
            self.assertEqual(dashboard._pct_points(bad), "-")
            self.assertEqual(dashboard._pct_frac(bad), "—")
            self.assertEqual(dashboard._count(bad), "-")
            self.assertEqual(dashboard._num(bad), "-")

    def test_stored_xss_numeric_fields_and_csp(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / "data"
            data.mkdir()
            page_data = dashboard.collect_dashboard(data)
        page_data["benchmark"] = {
            "available": True, "generated_at": "now",
            "results": [{"label": "m", "iterations": EVIL,
                         "p50_ms": EVIL, "p95_ms": 1, "max_ms": 2,
                         "ops_per_sec": EVIL, "errors": EVIL}]}
        page_data["goals"] = {"goals": [{
            "title": "g", "goal_id": "1", "status": "running",
            "steps_used": EVIL, "max_steps": EVIL,
            "cost_used_usd": EVIL, "max_cost_usd": 1,
            "verdict": None, "updated_at": "2026-01-01"}],
            "available": True, "counts": {"completed": EVIL}}
        page_data["evaluation"] = {
            "available": True,
            "tasks": {"total": EVIL, "completed": EVIL,
                      "success_rate": 0.5},
            "audit": {"verdicts": EVIL, "pass": 1, "pass_rate": EVIL},
            "avg_steps": EVIL,
            "memory": {"total": EVIL, "accessed": 1, "recalls": EVIL,
                       "utilization_rate": 0.25},
            "reviews": {"total": EVIL, "recent": []},
            "skills": [{"skill": "s", "successes": EVIL,
                        "runs": EVIL, "success_rate": EVIL,
                        "needs_optimization": False}]}
        page_data["queue"]["counts"] = {
            "queued": EVIL, "running": 0, "done": EVIL,
            "failed": 0, "cancelled": 0}
        page_data["agents"]["memory_count"] = EVIL
        page_data["agents"]["pending_approvals"] = EVIL
        page_data["knowledge"] = {"available": True, "count": EVIL,
                                  "recent": [], "fts_available": True}
        page = dashboard.render_html(page_data)
        self.assertNotIn(EVIL, page)
        self.assertNotIn("alert('xss-c')", page)
        self.assertIn('http-equiv="Content-Security-Policy"', page)
        self.assertIn("default-src 'none'", page)
        self.assertIn("50.0%", page)   # fraction form
        self.assertIn("25.0%", page)


class DocumentToolsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "proj"
        (self.root / "config").mkdir(parents=True)
        (self.root / "data").mkdir()

    def test_submit_report_escape_creates_no_directory(self):
        from xg_platform.document_tools import submit_report
        from xg_platform.project_readonly_handlers import (
            ReadOnlyHandlerError)
        outside = Path(self._tmp.name) / "evil"
        for bad in ("../evil/x.md", "data/../../evil/x.md",
                    "/abs/x.md", "C:\\evil\\x.md",
                    "data/reports/../../evil/x.md",
                    ".hidden/x.md", "data/reports/x.exe", "", None):
            with self.assertRaises(ReadOnlyHandlerError, msg=repr(bad)):
                submit_report(root=self.root,
                              data_dir=self.root / "data",
                              output_path=bad)
        self.assertFalse(outside.exists())
        self.assertFalse((self.root / "data" / "reports").exists())

    def test_submit_report_symlink_parent_refused(self):
        from xg_platform.document_tools import submit_report
        from xg_platform.project_readonly_handlers import (
            ReadOnlyHandlerError)
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        try:
            (self.root / "data" / "link").symlink_to(
                outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlink not permitted")
        with self.assertRaises(ReadOnlyHandlerError):
            submit_report(root=self.root, data_dir=self.root / "data",
                          output_path="data/link/sub/x.md")
        self.assertFalse((outside / "sub").exists())

    def test_json_shape_depth_and_deep_nesting(self):
        from xg_platform.document_tools import parse_document_text
        from xg_platform.project_readonly_handlers import (
            ReadOnlyHandlerError)
        nested = "[" * 50 + "]" * 50
        result = parse_document_text("x.json", nested)
        self.assertEqual(result["max_depth"], 50)
        json.dumps(result)  # shape itself stays shallow/serializable
        with self.assertRaises(ReadOnlyHandlerError):
            parse_document_text("x.json", "[" * 20000 + "]" * 20000)

    def test_csv_overflow_degrades(self):
        from xg_platform.document_tools import (
            analyze_csv_text, parse_document_text)
        result = analyze_csv_text("v\n1e308\n1e308\n")
        stats = result["columns"][0]["stats"]
        self.assertEqual(stats["mean"], 1e308)
        self.assertEqual(stats["median"], 1e308)
        self.assertIsNone(stats["sum"])
        summary = parse_document_text("x.csv", "v\n1e308\n-1e308\n")
        numeric = summary["columns"][0]["numeric"]
        self.assertEqual(numeric["mean"], 0.0)
        json.dumps(result)
        json.dumps(summary)


class ProviderTests(unittest.TestCase):
    def _provider(self, transport=None, environ=None):
        from xg_platform.openai_compatible_provider import (
            OpenAICompatibleConfig, OpenAICompatibleProvider)
        return OpenAICompatibleProvider(
            config=OpenAICompatibleConfig(transport_enabled=True),
            transport=transport,
            environ=environ if environ is not None
            else {"MODEL_API_KEY": "test-key-123"})

    def test_config_type_validation(self):
        from xg_platform.openai_compatible_provider import (
            OpenAICompatibleConfig)
        from xg_platform.model_provider import ProviderConfig
        for kwargs in ({"timeout_seconds": "20"},
                       {"timeout_seconds": True},
                       {"timeout_seconds": float("nan")},
                       {"max_input_chars": "100"},
                       {"max_output_tokens": True}):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                OpenAICompatibleConfig(**kwargs)
            with self.assertRaises(ValueError, msg=str(kwargs)):
                ProviderConfig(**{
                    k: v for k, v in kwargs.items()
                    if k == "timeout_seconds"} or
                    {"max_requests": "3"})

    def test_repr_hides_environ_and_crlf_key_rejected(self):
        from xg_platform.openai_compatible_provider import (
            ProviderNotEnabledError)
        secret = "super-secret-value-xyz"
        provider = self._provider(environ={"MODEL_API_KEY": secret})
        self.assertNotIn(secret, repr(provider))
        self.assertNotIn("environ", repr(provider))
        called = []
        bad = self._provider(
            transport=lambda *a: called.append(a) or (200, "{}"),
            environ={"MODEL_API_KEY": "abc\r\nX-Injected: 1"})
        with self.assertRaises(ProviderNotEnabledError):
            bad.generate("hi")
        self.assertEqual(called, [])

    def test_parse_type_validation_and_limits(self):
        from xg_platform.openai_compatible_provider import (
            MAX_OUTPUT_CHARS, ProviderCallError)
        provider = self._provider()
        bad_payloads = [
            {"output_text": {"x": 1}},
            {"output": "nope"},
            {"output": [{"content": "nope"}]},
            {"output": [{"content": [{"text": 3}]}]},
            {"output": [42]},
            {"output_text": "ok", "usage": "nope"},
            {"output_text": "ok", "usage": {"input_tokens": "3"}},
            {"output_text": "ok", "usage": {"input_tokens": True}},
            {"output_text": "ok", "usage": {"input_tokens": -1}},
            {"output_text": "ok", "model": {"x": 1}},
            ["not", "dict"],
        ]
        for payload in bad_payloads:
            with self.assertRaises(ProviderCallError, msg=str(payload)):
                provider._parse(json.dumps(payload))
        with self.assertRaises(ProviderCallError):
            provider._parse("[" * 20000 + "]" * 20000)
        with self.assertRaises(ProviderCallError):
            provider._parse(b"bytes-not-str")
        ok = provider._parse(json.dumps({
            "output_text": "x" * (MAX_OUTPUT_CHARS + 10),
            "usage": None, "model": None}))
        self.assertEqual(len(ok.text), MAX_OUTPUT_CHARS)
        self.assertEqual(ok.usage,
                         {"input_tokens": 0, "output_tokens": 0})

    def test_generate_bounds_and_transport_shape(self):
        from xg_platform.openai_compatible_provider import (
            MAX_RESPONSE_BYTES, ProviderCallError)
        huge = self._provider(
            transport=lambda *a: (200, "x" * (MAX_RESPONSE_BYTES + 1)))
        with self.assertRaises(ProviderCallError):
            huge.generate("hi")
        weird = self._provider(transport=lambda *a: ("200", "{}"))
        with self.assertRaises(ProviderCallError):
            weird.generate("hi")

    def test_urllib_transport_bounded_read(self):
        import urllib.request
        from xg_platform.openai_compatible_provider import (
            MAX_RESPONSE_BYTES, ProviderCallError, _urllib_transport)

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, size=-1):
                assert size == MAX_RESPONSE_BYTES + 1, size
                return b"x" * size

        with mock.patch.object(urllib.request, "urlopen",
                               return_value=FakeResponse()):
            with self.assertRaises(ProviderCallError):
                _urllib_transport("POST", "https://example.invalid",
                                  {}, "{}", 1)

    def test_model_manager_usage_none(self):
        from xg_platform.model_provider import (
            ModelResponse, ProviderConfig, ProviderManager)

        class Stub:
            def __init__(self, text):
                self.text = text

            def generate(self, prompt, *, system_prompt=""):
                return ModelResponse(text=self.text, provider="stub",
                                     model="m", usage=None)

        manager = ProviderManager(
            ProviderConfig(max_output_chars=5), Stub("123456789"))
        result = manager.generate("hi")
        self.assertEqual(result.text, "12345")
        self.assertEqual(result.usage["output_chars"], 5)
        manager2 = ProviderManager(ProviderConfig(), Stub("ok"))
        self.assertEqual(manager2.generate("hi").usage, {})


class TaskIntakeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        from xg_platform.task_intake import TaskIntakeService
        self.service = TaskIntakeService(
            Path(self._tmp.name) / "intake.sqlite3",
            keyring={"k1": "s" * 40})

    def test_headers_none_and_non_ascii_signature_401(self):
        self.assertEqual(
            self.service.submit(b"{}", None)["http_status"], 401)
        self.assertEqual(
            self.service.submit(b"{}", "nope")["http_status"], 401)
        now = 1_800_000_000
        headers = {"X-XG-Key-Id": "k1",
                   "X-XG-Timestamp": str(now),
                   "X-XG-Nonce": "nonce_0123456789abcd",
                   "X-XG-Signature": "sha256=" + "é" * 64}
        result = self.service.submit(b"{}", headers, now=now)
        self.assertEqual(result["http_status"], 401)

    def test_secret_strict_types(self):
        from xg_platform.task_intake import TaskIntakeService
        db = Path(self._tmp.name) / "x.sqlite3"
        for secret in (32, 40.0, ["s" * 40], bytearray(b"s" * 40),
                       None, True):
            with self.assertRaises(ValueError, msg=repr(secret)):
                TaskIntakeService(db, keyring={"k": secret})
        with self.assertRaises(ValueError):
            TaskIntakeService.signature(32, "1", "n", b"{}")
        ok = TaskIntakeService(db, keyring={"k": b"s" * 40})
        self.assertIsNotNone(ok)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_agent_memory_tags_type_and_bad_rows(self):
        from xg_platform.agent_core import AgentMemoryStore
        store = AgentMemoryStore(self.dir / "mem.sqlite3")
        with self.assertRaises(ValueError):
            store.remember("hello world", tags="abc")
        with self.assertRaises(ValueError):
            store.remember("hello world", tags=[1])
        store.remember("alpha beta gamma", tags=["x"])
        with closing(sqlite3.connect(store.path)) as db:
            for i, bad in enumerate(("not-json", '"str"', "[1,2]",
                                     '{"a":1}')):
                db.execute(
                    "INSERT INTO agent_memories(id,content,tags_json,"
                    "importance,source,created_at,expires_at,"
                    "access_count,last_accessed_at,namespace) VALUES "
                    "(?,?,?,?,?,?,?,0,NULL,'shared')",
                    (f"bad{i}", "alpha beta", bad, 0.5, "t",
                     "2026-01-01", None))
            db.commit()
        recalled = store.recall("alpha beta")
        self.assertEqual(len(recalled), 1)
        self.assertEqual(recalled[0].tags, ("x",))
        self.assertEqual(len(store.recent(limit=10)), 1)

    def test_memory_store_like_escape_and_bad_rows(self):
        from xg_platform.memory_store import ProjectMemory
        store = ProjectMemory(self.dir / "pm.sqlite3")
        store.add("cat", "progress 100%_done", source="t")
        store.add("cat", "progress 1000Xdone", source="t")
        hits = store.search("100%_")
        self.assertEqual([h["content"] for h in hits],
                         ["progress 100%_done"])
        with closing(sqlite3.connect(store.path)) as db:
            db.execute(
                "INSERT INTO memories VALUES (?,?,?,?,?,?,?)",
                ("bad", "cat", "progress 100%_bad", "t", "oops",
                 "2026-01-02", "2026-01-02"))
            db.commit()
        self.assertEqual(len(store.search("100%_")), 1)
        self.assertEqual(len(store.list_recent(limit=10)), 2)
        with self.assertRaises(ValueError):
            store.add("cat", "x", source="t", tags="abc")

    def test_knowledge_type_validation_and_like_cap(self):
        from xg_platform import knowledge_base as kb_module
        from xg_platform.knowledge_base import KnowledgeBase
        kb = KnowledgeBase(self.dir / "kb.sqlite3")
        for kwargs in ({"title": 3, "source": "s", "content": "c"},
                       {"title": "t", "source": "s", "content": "c",
                        "source_type": ["web"]},
                       {"title": "t", "source": "s", "content": "c",
                        "summary": 3},
                       {"title": "t", "source": "s", "content": "c",
                        "fetched_at": 3}):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                kb.add(**kwargs)
        with self.assertRaises(ValueError):
            kb.search(123)
        with self.assertRaises(ValueError):
            kb.search("x", limit="5")
        kb.add(title="old", source="old", content="zebraunique old",
               fetched_at="2026-01-01T00:00:00+00:00")
        kb.add(title="new1", source="new1", content="plain one",
               fetched_at="2026-01-02T00:00:00+00:00")
        kb.add(title="new2", source="new2", content="plain two",
               fetched_at="2026-01-03T00:00:00+00:00")
        kb.fts_available = False
        with mock.patch.object(kb_module, "MAX_LIKE_SCAN_ROWS", 2):
            self.assertEqual(kb.search("zebraunique"), [])
            self.assertEqual(len(kb.search("plain")), 2)


class ConsoleTests(unittest.TestCase):
    def test_non_ascii_token_401_audit_truncation_timeout(self):
        from xg_platform.local_console import (
            MAX_AUDIT_ENDPOINT_CHARS, SOCKET_TIMEOUT_SECONDS,
            LocalConsoleServer)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data").mkdir()
            server = LocalConsoleServer(
                root=root, data_dir=root / "data", port=0,
                token="console-test-token-0123456789")
            server.start()
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", server.port, timeout=10)
                conn.request("GET", "/api/overview", headers={
                    "X-XG-Token": "tökén-nön-ascii-0123456789"})
                response = conn.getresponse()
                response.read()
                conn.close()
                self.assertEqual(response.status, 401)
                server.audit.record(kind="read",
                                    endpoint="/" + "a" * 500,
                                    status=200)
                recent = server.audit.recent(limit=5)
                self.assertTrue(all(
                    len(row["endpoint"]) <= MAX_AUDIT_ENDPOINT_CHARS
                    for row in recent))
                self.assertEqual(
                    server._httpd.RequestHandlerClass.timeout,
                    SOCKET_TIMEOUT_SECONDS)
            finally:
                server.shutdown()


def _craft_zip(path: Path, entries: list[tuple[str, bytes]]):
    manifest = {
        "backup_version": 1, "secrets_included": False,
        "files": [{
            "arcname": name, "kind": "json",
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest()}
            for name, raw in entries]}
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for name, raw in entries:
            archive.writestr(name, raw)
    return path


class BackupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_arcname_colon_trailing_and_case_collision(self):
        from xg_platform.data_backup import verify_backup
        for name in ("config/a:b.json", "config/a.json ",
                     "config/a.json.", "config/dir /a.json",
                     "config//a.json"):
            zip_path = _craft_zip(self.dir / "b.zip",
                                  [(name, b"{}")])
            self.assertFalse(verify_backup(zip_path)["ok"], name)
        zip_path = _craft_zip(self.dir / "b.zip", [
            ("config/A.json", b"{}"), ("config/a.json", b"{}")])
        self.assertFalse(verify_backup(zip_path)["ok"])

    def test_entry_and_total_byte_caps(self):
        from xg_platform import data_backup
        from xg_platform.data_backup import restore_drill, verify_backup
        entries = [(f"config/f{i}.json", b"{}") for i in range(3)]
        zip_path = _craft_zip(self.dir / "b.zip", entries)
        self.assertTrue(verify_backup(zip_path)["ok"])
        with mock.patch.object(data_backup, "MAX_BACKUP_ENTRIES", 2):
            self.assertFalse(verify_backup(zip_path)["ok"])
            with self.assertRaises(data_backup.BackupError):
                restore_drill(zip_path, self.dir / "drill")
        big = _craft_zip(self.dir / "big.zip",
                         [("config/big.json", b"x" * 5000)])
        with mock.patch.object(data_backup,
                               "MAX_BACKUP_TOTAL_BYTES", 1000):
            self.assertFalse(verify_backup(big)["ok"])

    def test_restore_parent_symlink_refused(self):
        from xg_platform.data_backup import BackupError, restore_backup
        root = self.dir / "proj"
        (root / "config").mkdir(parents=True)
        outside = self.dir / "outside"
        outside.mkdir()
        try:
            (root / "data").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlink not permitted")
        zip_path = _craft_zip(self.dir / "b.zip", [
            ("data/paper_trading/a.json", b"{}")])
        with self.assertRaises(BackupError):
            restore_backup(zip_path, root, force=True,
                           backup_dir=self.dir / "backups")
        self.assertFalse((outside / "paper_trading").exists())

    def test_cleanup_negative_retention_rejected(self):
        from xg_platform.data_backup import (
            BackupError, apply_cleanup, plan_cleanup)
        for kwargs in ({"audit_retention_days": -1},
                       {"alert_retention_days": -5},
                       {"temp_retention_days": "7"}):
            with self.assertRaises(BackupError, msg=str(kwargs)):
                plan_cleanup(self.dir, **kwargs)
            with self.assertRaises(BackupError, msg=str(kwargs)):
                apply_cleanup(self.dir, dry_run=False, **kwargs)


if __name__ == "__main__":
    unittest.main()
