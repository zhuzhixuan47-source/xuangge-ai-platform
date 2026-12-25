import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from xg_platform.agent_runtime import AgentRuntime
from xg_platform.okx_readonly import (
    DENIED_PATH_FRAGMENTS, READONLY_ENDPOINTS, OkxCallError,
    OkxEndpointDeniedError, OkxNotEnabledError, OkxReadOnlyClient,
    OkxReadOnlyConfig, okx_readonly_query, okx_sign, okx_timestamp,
)
from xg_platform.readonly_agent_loop import (
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)

ROOT = Path(__file__).resolve().parents[1]
ENV = {"OKX_API_KEY": "test-key", "OKX_API_SECRET": "test-secret",
       "OKX_PASSPHRASE": "test-pass"}
NOW = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)


class OkxSigningTests(unittest.TestCase):
    def test_signature_vector_matches_official_scheme(self):
        # base64(HMAC-SHA256("test-secret",
        #   "2026-12-25T12:00:00.000ZGET/api/v5/account/balance?ccy=USDT"))
        self.assertEqual(
            okx_sign("test-secret", "2026-12-25T12:00:00.000Z", "GET",
                     "/api/v5/account/balance?ccy=USDT"),
            "kS6k6qhxzk0KVBApcH4pk6khYb624xDa9Zaz7xOa1Aw=")

    def test_timestamp_format_iso8601_utc_millis(self):
        self.assertEqual(okx_timestamp(NOW), "2026-12-25T12:00:00.000Z")
        with self.assertRaises(ValueError):
            okx_timestamp(datetime(2026, 12, 25))

    def test_signing_non_get_refused(self):
        with self.assertRaises(OkxEndpointDeniedError):
            okx_sign("s", okx_timestamp(NOW), "POST",
                     "/api/v5/trade/order", "{}")


class OkxAllowlistTests(unittest.TestCase):
    def setUp(self):
        self.client = OkxReadOnlyClient(environ=dict(ENV))

    def test_prepare_allowlisted_endpoints(self):
        plan = self.client.prepare("account_balance", {"ccy": "USDT"})
        self.assertEqual(plan.method, "GET")
        self.assertEqual(plan.request_path,
                         "/api/v5/account/balance?ccy=USDT")
        self.assertTrue(plan.auth_required)
        ticker = self.client.prepare("market_ticker",
                                     {"instId": "BTC-USDT-SWAP"})
        self.assertFalse(ticker.auth_required)

    def test_write_endpoints_hard_denied(self):
        for method, path in [
                ("POST", "/api/v5/trade/order"),
                ("POST", "/api/v5/trade/cancel-order"),
                ("POST", "/api/v5/trade/amend-order"),
                ("POST", "/api/v5/asset/withdrawal"),
                ("POST", "/api/v5/asset/transfer"),
                ("GET", "/api/v5/asset/withdrawal-history"),
                ("GET", "/api/v5/account/set-leverage"),
                ("DELETE", "/api/v5/trade/order")]:
            with self.assertRaises(OkxEndpointDeniedError, msg=path):
                self.client.prepare_raw(method, path)
        with self.assertRaises(OkxEndpointDeniedError):
            self.client.prepare("place_order")
        with self.assertRaises(OkxEndpointDeniedError):
            self.client.call("withdraw")
        for fragment in DENIED_PATH_FRAGMENTS:
            self.assertNotIn(
                fragment,
                [ep.path for ep in READONLY_ENDPOINTS.values()])

    def test_param_validation(self):
        with self.assertRaises(OkxEndpointDeniedError):
            self.client.prepare("account_balance", {"evil": "x"})
        with self.assertRaises(ValueError):
            self.client.prepare("market_ticker")  # instId required
        with self.assertRaises(ValueError):
            self.client.prepare("market_ticker",
                                {"instId": "BTC&admin=1"})

    def test_config_rejects_non_allowlisted_origin(self):
        with self.assertRaises(ValueError):
            OkxReadOnlyConfig(base_url="https://evil.example.com")


class OkxTransportTests(unittest.TestCase):
    def test_transport_disabled_by_default_sends_nothing(self):
        calls = []
        client = OkxReadOnlyClient(
            transport=lambda *a: calls.append(a) or (200, "{}"),
            environ=dict(ENV))
        with self.assertRaises(OkxNotEnabledError):
            client.call("account_balance")
        self.assertEqual(calls, [])

    def test_missing_credentials_fail_closed(self):
        calls = []
        client = OkxReadOnlyClient(
            config=OkxReadOnlyConfig(transport_enabled=True),
            transport=lambda *a: calls.append(a) or (200, "{}"),
            environ={})
        with self.assertRaises(OkxNotEnabledError):
            client.call("account_balance")
        self.assertEqual(calls, [])

    def test_mock_http_signed_roundtrip_no_secret_leak(self):
        seen = {}

        def transport(method, url, headers, body, timeout):
            seen.update(method=method, url=url, headers=dict(headers),
                        body=body)
            return 200, json.dumps({"code": "0", "msg": "", "data": [
                {"totalEq": "100", "details": []}]})

        client = OkxReadOnlyClient(
            config=OkxReadOnlyConfig(transport_enabled=True),
            transport=transport, environ=dict(ENV))
        data = client.call("account_balance", {"ccy": "USDT"}, now=NOW)
        self.assertEqual(data[0]["totalEq"], "100")
        self.assertEqual(seen["method"], "GET")
        self.assertEqual(seen["body"], "")
        headers = seen["headers"]
        self.assertEqual(headers["OK-ACCESS-KEY"], "test-key")
        self.assertEqual(headers["OK-ACCESS-TIMESTAMP"],
                         "2026-12-25T12:00:00.000Z")
        self.assertEqual(headers["OK-ACCESS-SIGN"],
                         "kS6k6qhxzk0KVBApcH4pk6khYb624xDa9Zaz7xOa1Aw=")
        self.assertNotIn("test-secret", json.dumps(seen))
        self.assertNotIn("test-secret", repr(client.config))

    def test_public_endpoint_needs_no_credentials(self):
        def transport(method, url, headers, body, timeout):
            self.assertNotIn("OK-ACCESS-KEY", headers)
            return 200, json.dumps({"code": "0", "data": [{"last": "1"}]})

        client = OkxReadOnlyClient(
            config=OkxReadOnlyConfig(transport_enabled=True),
            transport=transport, environ={})
        self.assertEqual(client.call(
            "market_ticker", {"instId": "BTC-USDT"})[0]["last"], "1")

    def test_error_sanitized_code_only(self):
        client = OkxReadOnlyClient(
            config=OkxReadOnlyConfig(transport_enabled=True),
            transport=lambda *a: (200, json.dumps(
                {"code": "50113", "msg": "secret detail test-secret",
                 "data": []})),
            environ=dict(ENV))
        with self.assertRaises(OkxCallError) as ctx:
            client.call("account_balance")
        self.assertIn("50113", str(ctx.exception))
        self.assertNotIn("test-secret", str(ctx.exception))

    def test_handler_fail_closed_not_enabled(self):
        output = json.loads(okx_readonly_query(
            {"endpoint": "account_balance", "ccy": "USDT",
             "instId": "", "instType": ""}))
        self.assertEqual(output["status"], "not_enabled")
        with self.assertRaises(OkxEndpointDeniedError):
            okx_readonly_query({"endpoint": "place_order"})


class OkxLoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        td = Path(self.temp.name)
        registry = td / "agents.json"
        registry.write_text(json.dumps({"schema_version": 1, "agents": [
            {"id": "commander", "name": "总指挥", "enabled": True,
             "mode": "orchestrator", "permissions": ["task.route"]},
            {"id": "safety_supervisor", "name": "安全监督", "enabled": True,
             "mode": "policy", "permissions": ["task.review"]},
            {"id": "quant_research", "name": "量化研究", "enabled": True,
             "mode": "specialist",
             "permissions": ["research.quant", "okx.readonly"]},
            {"id": "engineering", "name": "研发工程", "enabled": True,
             "mode": "specialist", "permissions": ["project.read"]},
        ]}), encoding="utf-8")
        self.runtime = AgentRuntime(registry)
        self.audit = td / "audit.sqlite3"
        self.args = {"endpoint": "account_balance", "ccy": "USDT",
                     "instId": "", "instType": ""}

    def test_okx_disabled_by_default_in_loop(self):
        loop = ReadOnlyAgentLoop(
            agent_runtime=self.runtime,
            tool_gateway=create_offline_readonly_tool_gateway(
                audit_database=self.audit, agents=self.runtime.agents))
        result = loop.run(agent_id="quant_research", task_id="t",
                          goal="查余额", tool_id="okx.query",
                          arguments=self.args)
        self.assertEqual(result.status, "blocked_okx_not_enabled")
        self.assertFalse(result.execution_started)

    def test_okx_enabled_loop_completes_fail_closed_with_audit(self):
        loop = ReadOnlyAgentLoop(
            agent_runtime=self.runtime,
            tool_gateway=create_offline_readonly_tool_gateway(
                audit_database=self.audit, agents=self.runtime.agents,
                enable_okx_readonly=True),
            enable_okx_readonly=True)
        result = loop.run(agent_id="quant_research", task_id="t",
                          goal="查余额", tool_id="okx.query",
                          arguments=self.args)
        self.assertEqual(result.status, "completed")
        self.assertEqual(json.loads(result.output)["status"], "not_enabled")
        with closing(sqlite3.connect(self.audit)) as db:
            rows = db.execute(
                "SELECT tool_id, capability, status FROM tool_audit"
            ).fetchall()
        self.assertEqual(rows, [("okx.query", "okx.readonly", "success")])

    def test_agent_without_okx_capability_blocked(self):
        loop = ReadOnlyAgentLoop(
            agent_runtime=self.runtime,
            tool_gateway=create_offline_readonly_tool_gateway(
                audit_database=self.audit, agents=self.runtime.agents,
                enable_okx_readonly=True),
            enable_okx_readonly=True)
        result = loop.run(agent_id="engineering", task_id="t",
                          goal="查余额", tool_id="okx.query",
                          arguments=self.args)
        self.assertEqual(result.status, "blocked_capability")


class PlatformStatusTests(unittest.TestCase):
    def _load_status_module(self):
        spec = importlib.util.spec_from_file_location(
            "platform_status", ROOT / "tools" / "platform_status.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_collect_status_shape_and_defaults(self):
        status = self._load_status_module().collect_status()
        self.assertGreater(status["tests"]["static_test_count"], 1000)
        comp = status["components"]
        self.assertTrue(comp["guardian"]["modules_present"])
        self.assertFalse(comp["model_provider"]["transport_enabled"])
        self.assertFalse(comp["okx_readonly"]["transport_enabled"])
        self.assertIn("account_balance",
                      comp["okx_readonly"]["allowlisted_get_endpoints"])
        self.assertFalse(comp["readonly_loop"]["okx_enabled_by_default"])
        # No credential values anywhere in the report.
        self.assertNotIn("test-secret", json.dumps(status))

    def test_status_cli_json_and_audit_summary(self):
        with tempfile.TemporaryDirectory() as td:
            audit = Path(td) / "audit.sqlite3"
            with closing(sqlite3.connect(audit)) as db:
                db.execute(
                    "CREATE TABLE tool_audit (audit_id TEXT, at TEXT, "
                    "finished_at TEXT, agent_id TEXT, tool_id TEXT, "
                    "capability TEXT, arguments_digest TEXT, status TEXT, "
                    "output_chars INTEGER)")
                db.execute(
                    "INSERT INTO tool_audit VALUES ('a1', "
                    "'2026-12-25T12:00:00+00:00', NULL, 'engineering', "
                    "'project.read_text', 'project.read', 'd', 'success', 3)")
                db.commit()
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "platform_status.py"),
                 "--json", "--audit-db", str(audit)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            status = json.loads(proc.stdout)
            self.assertEqual(status["audit"]["total_rows"], 1)
            self.assertEqual(status["audit"]["recent"][0]["tool_id"],
                             "project.read_text")


if __name__ == "__main__":
    unittest.main()
