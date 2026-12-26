"""协作网络联邦骨架测试：身份/广告/委托/信任/记忆共享（离线）。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.federation import (  # noqa: E402
    FederationError, MemorySharePolicy, TrustRegistry,
    build_acceptance_receipt, build_capability_advertisement,
    build_delegation_envelope, create_identity, evaluate_delegation,
    federation_status, load_identity, save_identity,
    verify_advertisement, verify_receipt)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _pair():
    local = create_identity("本机", secret=b"L" * 32, now=NOW)
    peer = create_identity("对端", secret=b"P" * 32, now=NOW)
    return local, peer


class IdentityAdvertisementTests(unittest.TestCase):
    def test_identity_save_load_roundtrip_and_tamper(self):
        local, _ = _pair()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "identity.json"
            save_identity(local, path)
            loaded = load_identity(path)
            self.assertEqual(loaded.instance_id, local.instance_id)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["instance_id"] = "xg-" + "0" * 16
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(FederationError):
                load_identity(path)

    def test_advertisement_verify_and_no_secret_leak(self):
        local, _ = _pair()
        manifest = build_capability_advertisement(local, now=NOW)
        self.assertNotIn("secret", json.dumps(manifest).lower()
                         .replace("secret_hex", ""))
        verdict = verify_advertisement(manifest, identity=local, now=NOW)
        self.assertTrue(verdict["signature_verified"])
        self.assertEqual(verdict["trust"], "untrusted")
        anon = verify_advertisement(manifest, now=NOW)
        self.assertFalse(anon["signature_verified"])

    def test_advertisement_tamper_expired_and_never_delegable(self):
        local, _ = _pair()
        manifest = build_capability_advertisement(local, now=NOW)
        forged = dict(manifest, capabilities=["project.write"])
        with self.assertRaises(FederationError):
            verify_advertisement(forged, now=NOW)
        tampered = dict(manifest, display_name="冒充")
        with self.assertRaises(FederationError):
            verify_advertisement(tampered, now=NOW)
        with self.assertRaises(FederationError):
            verify_advertisement(
                manifest, now=NOW + timedelta(days=2))
        with self.assertRaises(FederationError):
            build_capability_advertisement(
                local, ["paper.trade"], now=NOW)
        with self.assertRaises(FederationError):
            build_capability_advertisement(local, ["unknown.cap"], now=NOW)


class DelegationTrustTests(unittest.TestCase):
    def _envelope(self, peer, local, capability="project.read", **kw):
        return build_delegation_envelope(
            peer, to_instance=local.instance_id, task="巡检项目结构",
            acceptance_criteria=["含 src"], capability=capability,
            now=NOW, **kw)

    def test_untrusted_peer_rejected_by_default(self):
        local, peer = _pair()
        verdict = evaluate_delegation(
            self._envelope(peer, local),
            local_instance_id=local.instance_id,
            trust=TrustRegistry(), now=NOW)
        self.assertEqual(verdict["decision"], "rejected")
        self.assertIn("默认不信任", verdict["reason"])

    def test_known_needs_confirmation_and_capability_limit(self):
        local, peer = _pair()
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "known")
        ok = evaluate_delegation(
            self._envelope(peer, local, "task.summarize"),
            local_instance_id=local.instance_id, trust=trust, now=NOW)
        self.assertEqual(ok["decision"], "needs_confirmation")
        over = evaluate_delegation(
            self._envelope(peer, local, "project.read"),
            local_instance_id=local.instance_id, trust=trust, now=NOW)
        self.assertEqual(over["decision"], "rejected")

    def test_trusted_readonly_acceptable_but_never_write(self):
        local, peer = _pair()
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "trusted")
        verdict = evaluate_delegation(
            self._envelope(peer, local),
            local_instance_id=local.instance_id, trust=trust, now=NOW)
        self.assertEqual(verdict["decision"], "acceptable")
        with self.assertRaises(FederationError):
            self._envelope(peer, local, "project.write")
        with self.assertRaises(FederationError):
            trust.set_level(peer.instance_id, "self")

    def test_envelope_validation(self):
        local, peer = _pair()
        with self.assertRaises(FederationError):  # 无验收标准
            build_delegation_envelope(
                peer, to_instance=local.instance_id, task="x",
                acceptance_criteria=[], capability="project.read", now=NOW)
        with self.assertRaises(FederationError):  # 预算超限
            self._envelope(peer, local, budget_usd=99)
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "trusted")
        expired = evaluate_delegation(
            self._envelope(peer, local, ttl_seconds=60),
            local_instance_id=local.instance_id, trust=trust,
            now=NOW + timedelta(hours=1))
        self.assertEqual(expired["decision"], "rejected")
        wrong = evaluate_delegation(
            self._envelope(peer, peer),
            local_instance_id=local.instance_id, trust=trust, now=NOW)
        self.assertEqual(wrong["decision"], "rejected")
        forged = dict(self._envelope(peer, local), task="删文件")
        with self.assertRaises(FederationError):
            evaluate_delegation(
                forged, local_instance_id=local.instance_id,
                trust=trust, now=NOW)

    def test_receipt_binding_and_audit_gate(self):
        local, peer = _pair()
        envelope = self._envelope(peer, local)
        with self.assertRaises(FederationError):
            build_acceptance_receipt(
                local, envelope, status="completed",
                result_summary="done", audit_verdict="FAIL", now=NOW)
        receipt = build_acceptance_receipt(
            local, envelope, status="completed",
            result_summary="巡检完成含 src", audit_verdict="PASS", now=NOW)
        verdict = verify_receipt(receipt, envelope, identity=local)
        self.assertTrue(verdict["signature_verified"])
        tampered = dict(receipt, result_summary="伪造")
        with self.assertRaises(FederationError):
            verify_receipt(tampered, envelope)


class MemoryShareTests(unittest.TestCase):
    def test_default_deny(self):
        local, peer = _pair()
        policy = MemorySharePolicy()
        self.assertFalse(policy.evaluate(
            peer.instance_id, "shared", now=NOW)["allowed"])
        package = policy.export_package(
            local, to_instance=peer.instance_id, namespace="shared",
            items=[{"text": "经验", "category": "review"}], now=NOW)
        self.assertFalse(package["allowed"])
        self.assertEqual(package["items"], [])

    def test_whitelist_export_filters_category_and_secrets(self):
        local, peer = _pair()
        policy = MemorySharePolicy()
        policy.allow(peer.instance_id, "shared", categories=["review"])
        package = policy.export_package(
            local, to_instance=peer.instance_id, namespace="shared",
            items=[
                {"text": "巡检经验", "category": "review"},
                {"text": "私有笔记", "category": "private"},
                {"text": "api_key=abc123", "category": "review"},
            ], now=NOW)
        self.assertTrue(package["allowed"])
        self.assertEqual(len(package["items"]), 1)
        self.assertEqual(package["dropped"], 2)
        self.assertIn("digest", package)
        # 角色私有命名空间未白名单仍拒绝
        self.assertFalse(policy.evaluate(
            peer.instance_id, "engineering", now=NOW)["allowed"])

    def test_whitelist_expiry(self):
        _, peer = _pair()
        policy = MemorySharePolicy()
        policy.allow(peer.instance_id, "shared",
                     expires_at="2026-12-26T13:00:00+00:00")
        self.assertTrue(policy.evaluate(
            peer.instance_id, "shared", now=NOW)["allowed"])
        self.assertFalse(policy.evaluate(
            peer.instance_id, "shared",
            now=NOW + timedelta(hours=2))["allowed"])

    def test_status_defaults(self):
        status = federation_status()
        self.assertFalse(status["enabled"])
        self.assertEqual(status["trust_default"], "untrusted")
        self.assertEqual(status["memory_sharing_default"], "deny")


class CliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "federation.py"), *args],
            capture_output=True, encoding="utf-8", errors="replace",
            cwd=ROOT, timeout=60)

    def test_cli_status_and_share_check(self):
        proc = self._run("status", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["trust_default"], "untrusted")
        proc = self._run("share-check", "--to", "xg-" + "a" * 16)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("拒绝", proc.stdout)
        proc = self._run("delegate", "--to", "bad", "--task", "x",
                         "--accept", "y")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
