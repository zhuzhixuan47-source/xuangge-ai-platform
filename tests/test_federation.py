"""协作网络联邦骨架测试：身份/广告/委托/信任/记忆共享（离线）。

R3 安全审计回归：evaluate 永不 acceptable、verify_* 无自验
签名 ok=False、严 schema、时间窗/重放、密钥过滤扩围、直构造
校验、身份安全落盘、控制字符拒绝。
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.federation import (  # noqa: E402
    FederationError, InstanceIdentity, MemorySharePolicy,
    TrustRegistry, build_acceptance_receipt,
    build_capability_advertisement, build_delegation_envelope,
    create_identity, evaluate_delegation, federation_status,
    load_identity, save_identity, verify_advertisement,
    verify_receipt, verify_share_package)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _secret(label: bytes) -> bytes:
    return hashlib.sha256(label).digest()


def _pair():
    local = create_identity("本机", secret=_secret(b"local-test"),
                            now=NOW)
    peer = create_identity("对端", secret=_secret(b"peer-test"),
                           now=NOW)
    return local, peer


def _redigest(obj: dict, **changes) -> dict:
    """篡改后重算无密钥摘要，模拟攻击者（摘要不构成可信证据）。"""
    forged = json.loads(json.dumps(obj))
    forged.update(changes)
    body = {k: v for k, v in forged.items()
            if k not in ("digest", "signature")}
    forged["digest"] = hashlib.sha256(json.dumps(
        body, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    return forged


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class IdentityAdvertisementTests(unittest.TestCase):
    def test_identity_save_load_roundtrip_and_tamper(self):
        local, _ = _pair()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "identity.json"
            save_identity(local, path)
            if os.name == "posix":
                self.assertEqual(
                    stat.S_IMODE(path.stat().st_mode), 0o600)
            loaded = load_identity(path)
            self.assertEqual(loaded.instance_id, local.instance_id)
            with self.assertRaises(FederationError):  # 默认不覆盖
                save_identity(local, path)
            save_identity(local, path, overwrite=True)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["instance_id"] = "xg-" + "0" * 16
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(FederationError):
                load_identity(path)
            payload["instance_id"] = local.instance_id
            payload["extra"] = "x"  # 未知字段拒绝
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(FederationError):
                load_identity(path)

    def test_identity_weak_secret_and_direct_construction(self):
        for weak in (b"L" * 32, b"short", b"correct horse battery "
                     b"staple 123456", bytes(range(32)),
                     _secret(b"x") * 2, "not-bytes"):
            with self.assertRaises(FederationError, msg=repr(weak)):
                create_identity("本机", secret=weak, now=NOW)
        local, peer = _pair()
        with self.assertRaises(FederationError):  # ID 与密钥不匹配
            InstanceIdentity(instance_id=peer.instance_id,
                             display_name="冒充",
                             created_at=_iso(NOW),
                             _secret=_secret(b"local-test"))
        with self.assertRaises(FederationError):  # 控制字符
            create_identity("本机\x00\x1b[31m", now=NOW)

    def test_identity_symlink_oversize_and_permissions(self):
        local, _ = _pair()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target.json"
            save_identity(local, target)
            link = Path(tmp) / "link.json"
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("平台不支持符号链接")
            with self.assertRaises(FederationError):
                load_identity(link)
            with self.assertRaises(FederationError):
                save_identity(local, link, overwrite=True)
            big = Path(tmp) / "big.json"
            big.write_text("x" * (17 * 1024), encoding="utf-8")
            if os.name == "posix":
                big.chmod(0o600)
            with self.assertRaises(FederationError):  # load 限大小
                load_identity(big)
            if os.name == "posix":
                target.chmod(0o644)
                with self.assertRaises(FederationError):
                    load_identity(target)

    def test_advertisement_verify_and_no_secret_leak(self):
        local, peer = _pair()
        manifest = build_capability_advertisement(local, now=NOW)
        self.assertNotIn("secret", json.dumps(manifest).lower()
                         .replace("secret_hex", ""))
        verdict = verify_advertisement(manifest, identity=local, now=NOW)
        self.assertTrue(verdict["ok"])
        self.assertTrue(verdict["signature_verified"])
        self.assertEqual(verdict["trust"], "untrusted")
        # F03：无自验签名 ok=False（匿名/身份不一致/签名不匹配）
        anon = verify_advertisement(manifest, now=NOW)
        self.assertFalse(anon["ok"])
        self.assertFalse(anon["signature_verified"])
        wrong = verify_advertisement(manifest, identity=peer, now=NOW)
        self.assertFalse(wrong["ok"])
        bad_sig = dict(manifest, signature="0" * 64)
        self.assertFalse(verify_advertisement(
            bad_sig, identity=local, now=NOW)["ok"])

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

    def test_advertisement_strict_schema_gates_and_window(self):
        local, _ = _pair()
        manifest = build_capability_advertisement(local, now=NOW)
        # F06：五门逐项翻转（重算摘要后仍拒绝）
        for gate, safe in manifest["safety_gates"].items():
            gates = dict(manifest["safety_gates"])
            gates[gate] = (not safe) if isinstance(safe, bool) \
                else "allow"
            with self.assertRaises(FederationError, msg=gate):
                verify_advertisement(
                    _redigest(manifest, safety_gates=gates), now=NOW)
        gates = dict(manifest["safety_gates"], extra_gate=True)
        with self.assertRaises(FederationError):  # 安全门未知字段
            verify_advertisement(
                _redigest(manifest, safety_gates=gates), now=NOW)
        with self.assertRaises(FederationError):  # 未知字段
            verify_advertisement(
                _redigest(manifest, admin=True), now=NOW)
        missing = {k: v for k, v in manifest.items()
                   if k != "platform_version"}
        with self.assertRaises(FederationError):  # 缺失字段
            verify_advertisement(_redigest(missing), now=NOW)
        with self.assertRaises(FederationError):  # schema 类型
            verify_advertisement(
                _redigest(manifest, schema_version=True), now=NOW)
        with self.assertRaises(FederationError):  # 能力重复
            verify_advertisement(_redigest(
                manifest,
                capabilities=["project.read", "project.read"]),
                now=NOW)
        with self.assertRaises(FederationError):  # issued 来自未来
            verify_advertisement(_redigest(
                manifest, issued_at=_iso(NOW + timedelta(hours=1)),
                expires_at=_iso(NOW + timedelta(hours=2))), now=NOW)
        with self.assertRaises(FederationError):  # TTL 过长/永不过期
            verify_advertisement(_redigest(
                manifest,
                expires_at=_iso(NOW + timedelta(days=365))), now=NOW)
        with self.assertRaises(FederationError):  # 控制字符
            verify_advertisement(_redigest(
                manifest, display_name="冒充\x1b[31m"), now=NOW)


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
        self.assertFalse(verdict["signature_verified"])
        self.assertIn("默认不信任", verdict["reason"])

    def test_known_needs_confirmation_and_capability_limit(self):
        local, peer = _pair()
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "known")
        ok = evaluate_delegation(
            self._envelope(peer, local, "task.summarize"),
            local_instance_id=local.instance_id, trust=trust, now=NOW)
        self.assertEqual(ok["decision"], "needs_confirmation")
        self.assertFalse(ok["signature_verified"])
        over = evaluate_delegation(
            self._envelope(peer, local, "project.read"),
            local_instance_id=local.instance_id, trust=trust, now=NOW)
        self.assertEqual(over["decision"], "rejected")

    def test_trusted_never_acceptable_signature_unverified(self):
        # F01：trusted 也永不 acceptable，签名未核验一律人工确认
        local, peer = _pair()
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "trusted")
        verdict = evaluate_delegation(
            self._envelope(peer, local),
            local_instance_id=local.instance_id, trust=trust, now=NOW)
        self.assertEqual(verdict["decision"], "needs_confirmation")
        self.assertFalse(verdict["signature_verified"])
        self.assertIn("签名未核验", verdict["reason"])
        with self.assertRaises(FederationError):
            self._envelope(peer, local, "project.write")
        with self.assertRaises(FederationError):
            trust.set_level(peer.instance_id, "self")

    def test_impersonated_trusted_still_needs_confirmation(self):
        # F01 回归：攻击者冒充 trusted 实例 ID、重算摘要，
        # 最多 needs_confirmation，绝不 acceptable。
        local, peer = _pair()
        attacker = create_identity(
            "攻击者", secret=_secret(b"attacker-test"), now=NOW)
        forged = _redigest(self._envelope(attacker, local),
                           from_instance=peer.instance_id)
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "trusted")
        verdict = evaluate_delegation(
            forged, local_instance_id=local.instance_id,
            trust=trust, now=NOW)
        self.assertEqual(verdict["decision"], "needs_confirmation")
        self.assertFalse(verdict["signature_verified"])

    def test_replay_seen_registry(self):
        local, peer = _pair()
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "trusted")
        seen: set = set()
        envelope = self._envelope(peer, local)
        first = evaluate_delegation(
            envelope, local_instance_id=local.instance_id,
            trust=trust, now=NOW, seen_delegations=seen)
        self.assertEqual(first["decision"], "needs_confirmation")
        replay = evaluate_delegation(
            envelope, local_instance_id=local.instance_id,
            trust=trust, now=NOW, seen_delegations=seen)
        self.assertEqual(replay["decision"], "rejected")
        self.assertIn("重放", replay["reason"])
        # nonce 复用（不同 delegation_id）同样拒绝
        seen2: set = set()
        evaluate_delegation(
            self._envelope(peer, local, nonce="a" * 16),
            local_instance_id=local.instance_id, trust=trust,
            now=NOW, seen_delegations=seen2)
        nonce_replay = evaluate_delegation(
            self._envelope(peer, local, nonce="a" * 16),
            local_instance_id=local.instance_id, trust=trust,
            now=NOW, seen_delegations=seen2)
        self.assertEqual(nonce_replay["decision"], "rejected")

    def test_envelope_validation(self):
        local, peer = _pair()
        with self.assertRaises(FederationError):  # 无验收标准
            build_delegation_envelope(
                peer, to_instance=local.instance_id, task="x",
                acceptance_criteria=[], capability="project.read", now=NOW)
        with self.assertRaises(FederationError):  # 预算超限
            self._envelope(peer, local, budget_usd=99)
        with self.assertRaises(FederationError):  # 预算 NaN
            self._envelope(peer, local, budget_usd=float("nan"))
        with self.assertRaises(FederationError):  # 委托给自己
            self._envelope(peer, peer)
        with self.assertRaises(FederationError):  # 控制字符
            build_delegation_envelope(
                peer, to_instance=local.instance_id,
                task="巡检\x00\x1b[31m", acceptance_criteria=["含 src"],
                capability="project.read", now=NOW)
        with self.assertRaises(FederationError):  # nonce 格式
            self._envelope(peer, local, nonce="zz")
        with self.assertRaises(FederationError):  # 验收标准重复
            build_delegation_envelope(
                peer, to_instance=local.instance_id, task="巡检",
                acceptance_criteria=["含 src", "含 src"],
                capability="project.read", now=NOW)
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "trusted")
        expired = evaluate_delegation(
            self._envelope(peer, local, ttl_seconds=60),
            local_instance_id=local.instance_id, trust=trust,
            now=NOW + timedelta(hours=1))
        self.assertEqual(expired["decision"], "rejected")
        third = create_identity("第三方", secret=_secret(b"third-test"),
                                now=NOW)
        wrong = evaluate_delegation(
            self._envelope(peer, third),
            local_instance_id=local.instance_id, trust=trust, now=NOW)
        self.assertEqual(wrong["decision"], "rejected")
        forged = dict(self._envelope(peer, local), task="删文件")
        with self.assertRaises(FederationError):
            evaluate_delegation(
                forged, local_instance_id=local.instance_id,
                trust=trust, now=NOW)

    def test_envelope_strict_schema_and_window(self):
        local, peer = _pair()
        trust = TrustRegistry()
        trust.set_level(peer.instance_id, "trusted")
        envelope = self._envelope(peer, local)
        future = _redigest(
            envelope, issued_at=_iso(NOW + timedelta(hours=1)),
            expires_at=_iso(NOW + timedelta(hours=2)))
        self.assertEqual(evaluate_delegation(
            future, local_instance_id=local.instance_id,
            trust=trust, now=NOW)["decision"], "rejected")
        for changes in (
                {"expires_at": _iso(NOW + timedelta(days=365))},
                {"delegation_id": "dlg-xyz"},
                {"nonce": "not-hex!"},
                {"capability": "project.write"},
                {"task": "巡检\x1b[31m"},
                {"admin": True},
                {"schema_version": 2}):
            with self.assertRaises(FederationError, msg=str(changes)):
                evaluate_delegation(
                    _redigest(envelope, **changes),
                    local_instance_id=local.instance_id,
                    trust=trust, now=NOW)

    def test_receipt_binding_and_audit_gate(self):
        local, peer = _pair()
        envelope = self._envelope(peer, local)
        with self.assertRaises(FederationError):
            build_acceptance_receipt(
                local, envelope, status="completed",
                result_summary="done", audit_verdict="FAIL", now=NOW)
        with self.assertRaises(FederationError):  # 签名者须为收件人
            build_acceptance_receipt(
                peer, envelope, status="accepted", now=NOW)
        receipt = build_acceptance_receipt(
            local, envelope, status="completed",
            result_summary="巡检完成含 src", audit_verdict="PASS", now=NOW)
        self.assertIn("expires_at", receipt)
        verdict = verify_receipt(receipt, envelope, identity=local,
                                 now=NOW)
        self.assertTrue(verdict["ok"])
        self.assertTrue(verdict["signature_verified"])
        # F03：无自验签名 ok=False
        self.assertFalse(verify_receipt(
            receipt, envelope, now=NOW)["ok"])
        self.assertFalse(verify_receipt(
            receipt, envelope, identity=peer, now=NOW)["ok"])
        self.assertFalse(verify_receipt(
            dict(receipt, signature="0" * 64), envelope,
            identity=local, now=NOW)["ok"])
        tampered = dict(receipt, result_summary="伪造")
        with self.assertRaises(FederationError):
            verify_receipt(tampered, envelope, now=NOW)

    def test_receipt_strict_binding_status_audit_window_replay(self):
        local, peer = _pair()
        envelope = self._envelope(peer, local)
        receipt = build_acceptance_receipt(
            local, envelope, status="completed",
            result_summary="巡检完成含 src", audit_verdict="PASS", now=NOW)
        for changes in (
                {"status": "done"},
                {"audit_verdict": "MAYBE"},
                {"audit_verdict": "FAIL"},
                {"from_instance": peer.instance_id,
                 "to_instance": local.instance_id},
                {"delegation_id": "dlg-" + "0" * 32},
                {"envelope_digest": "0" * 64},
                {"schema_version": 2},
                {"admin": True},
                {"receipt_id": "rcpt-xyz"},
                {"issued_at": _iso(NOW + timedelta(hours=1)),
                 "expires_at": _iso(NOW + timedelta(hours=2))},
                {"result_summary": "完成\x1b[31m",
                 "result_sha256": hashlib.sha256(
                     "完成\x1b[31m".encode()).hexdigest()}):
            with self.assertRaises(FederationError, msg=str(changes)):
                verify_receipt(_redigest(receipt, **changes),
                               envelope, identity=local, now=NOW)
        with self.assertRaises(FederationError):  # 回执过期
            verify_receipt(receipt, envelope, identity=local,
                           now=NOW + timedelta(days=8))
        seen: set = set()
        self.assertTrue(verify_receipt(
            receipt, envelope, identity=local, now=NOW,
            seen_receipts=seen)["ok"])
        replay = verify_receipt(
            receipt, envelope, identity=local, now=NOW,
            seen_receipts=seen)
        self.assertFalse(replay["ok"])
        self.assertIn("重放", replay["reason"])


class TrustPolicyConstructionTests(unittest.TestCase):
    def test_trust_registry_direct_construction(self):
        _, peer = _pair()
        registry = TrustRegistry({peer.instance_id: "trusted"})
        self.assertEqual(registry.level_of(peer.instance_id), "trusted")
        self.assertEqual(TrustRegistry(
            {peer.instance_id: "untrusted"}).levels, {})
        for bad in ({peer.instance_id: "self"},
                    {peer.instance_id: "admin"},
                    {"bad-id": "trusted"},
                    {peer.instance_id: 3}):
            with self.assertRaises(FederationError, msg=str(bad)):
                TrustRegistry(bad)
        registry.levels[peer.instance_id] = "self"  # 事后篡改
        with self.assertRaises(FederationError):
            registry.level_of(peer.instance_id)
        with self.assertRaises(FederationError):
            registry.to_dict()

    def test_memory_policy_direct_construction(self):
        _, peer = _pair()
        policy = MemorySharePolicy([{
            "instance_id": peer.instance_id, "namespace": "shared",
            "categories": ["review"], "expires_at": None}])
        self.assertTrue(policy.evaluate(
            peer.instance_id, "shared", now=NOW)["allowed"])
        for bad_entry in (
                {"instance_id": peer.instance_id,
                 "namespace": "shared", "categories": "review",
                 "expires_at": None},  # 子串匹配防线：字符串拒绝
                {"instance_id": peer.instance_id,
                 "namespace": "shared", "categories": ["review"],
                 "expires_at": None, "admin": True},
                {"instance_id": peer.instance_id,
                 "namespace": "sha*", "categories": None,
                 "expires_at": None},
                {"instance_id": "bad", "namespace": "shared",
                 "categories": None, "expires_at": None},
                {"instance_id": peer.instance_id,
                 "namespace": "shared", "categories": ["api_key"],
                 "expires_at": None}):
            with self.assertRaises(FederationError, msg=str(bad_entry)):
                MemorySharePolicy([bad_entry])
        policy.whitelist[0]["categories"] = "review"  # 事后篡改
        with self.assertRaises(FederationError):
            policy.evaluate(peer.instance_id, "shared", now=NOW)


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
        with self.assertRaises(FederationError):
            verify_share_package(package, now=NOW)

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
                {"text": "子串类别", "category": "rev"},
                {"text": "命名空间不符", "category": "review",
                 "namespace": "engineering"},
            ], now=NOW)
        self.assertTrue(package["allowed"])
        self.assertEqual(len(package["items"]), 1)
        self.assertEqual(package["dropped"], 4)
        self.assertIn("digest", package)
        self.assertIn("expires_at", package)
        self.assertIn("share_id", package)
        # 角色私有命名空间未白名单仍拒绝
        self.assertFalse(policy.evaluate(
            peer.instance_id, "engineering", now=NOW)["allowed"])
        # F10：共享包 verify——无自验签名 ok=False，自验 ok=True
        self.assertFalse(verify_share_package(package, now=NOW)["ok"])
        self.assertFalse(verify_share_package(
            package, identity=peer, now=NOW)["ok"])
        verified = verify_share_package(
            package, identity=local,
            local_instance_id=peer.instance_id,
            expected_namespace="shared", now=NOW)
        self.assertTrue(verified["ok"])
        self.assertTrue(verified["signature_verified"])

    def test_secret_format_filter_expanded(self):
        local, peer = _pair()
        policy = MemorySharePolicy()
        policy.allow(peer.instance_id, "shared", categories=["review"])
        secret_texts = [
            "AKIAIOSFODNN7EXAMPLE",
            "ghp_" + "A" * 36,
            "github_pat_" + "A" * 30,
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
            "signaturepart123",
            "Bearer abcdefgh12345678",
            "a" * 64,
            "密码是 hunter2secret",
            "口令：abc123456",
            "api key: xyz123",
            "a.p.i-k.e.y=xyz123",
            "p@ssw0rd=xyz123",
            "ａｐｉ＿ｋｅｙ＝xyz123",
            "https://user:pass123@example.com/path",
            "-----BEGIN PRIVATE KEY-----",
            "sk-" + "A" * 24,
            "密钥为 abcdef123456",
            "密 码 是 hunter2secret",
            "\u0430pi_key=xyz123",  # 西里尔同形字 а
            "pwd=xyz123456",
            "Bearer abc123",
            "sk_live_" + "A" * 24,
        ]
        items = [{"text": text, "category": "review"}
                 for text in secret_texts]
        items.append({"text": "巡检经验", "category": "review"})
        package = policy.export_package(
            local, to_instance=peer.instance_id, namespace="shared",
            items=items, now=NOW)
        self.assertEqual(len(package["items"]), 1, package)
        self.assertEqual(package["dropped"], len(secret_texts))
        # 零宽字符绕过：控制/格式字符整包拒绝
        with self.assertRaises(FederationError):
            policy.export_package(
                local, to_instance=peer.instance_id,
                namespace="shared",
                items=[{"text": "api\u200bkey=xyz",
                        "category": "review"}], now=NOW)

    def test_category_scan_and_sensitive_default_drop(self):
        local, peer = _pair()
        policy = MemorySharePolicy()
        policy.allow(peer.instance_id, "shared")  # 未限定 category
        package = policy.export_package(
            local, to_instance=peer.instance_id, namespace="shared",
            items=[
                {"text": "巡检经验", "category": "review"},
                {"text": "干净文本", "category": "api_key"},
                {"text": "干净文本", "category": "private"},
                {"text": "干净文本", "category": "密码"},
                {"text": "干净文本", "category": "AKIAIOSFODNN7EXAMPLE"},
            ], now=NOW)
        self.assertEqual(len(package["items"]), 1, package)
        self.assertEqual(package["dropped"], 4)
        with self.assertRaises(FederationError):  # 条目未知字段
            policy.export_package(
                local, to_instance=peer.instance_id,
                namespace="shared",
                items=[{"text": "经验", "category": "review",
                        "secret_note": "x"}], now=NOW)
        with self.assertRaises(FederationError):  # 控制字符
            policy.allow(peer.instance_id, "shared\x1b[31m")

    def test_share_package_rescan_split_secret(self):
        local, peer = _pair()
        policy = MemorySharePolicy()
        policy.allow(peer.instance_id, "shared", categories=["review"])
        with self.assertRaises(FederationError):  # 64hex 拆两条
            policy.export_package(
                local, to_instance=peer.instance_id,
                namespace="shared",
                items=[{"text": "a" * 32, "category": "review"},
                       {"text": "b" * 32, "category": "review"}],
                now=NOW)

    def test_share_package_verify_strict_and_replay(self):
        local, peer = _pair()
        policy = MemorySharePolicy()
        policy.allow(peer.instance_id, "shared", categories=["review"])
        package = policy.export_package(
            local, to_instance=peer.instance_id, namespace="shared",
            items=[{"text": "巡检经验", "category": "review"}], now=NOW)
        with self.assertRaises(FederationError):  # 过期
            verify_share_package(package, identity=local,
                                 now=NOW + timedelta(days=2))
        with self.assertRaises(FederationError):  # 未知字段
            verify_share_package(_redigest(package, admin=True),
                                 identity=local, now=NOW)
        with self.assertRaises(FederationError):  # 含密钥条目
            verify_share_package(_redigest(package, items=[{
                "text": "AKIAIOSFODNN7EXAMPLE", "category": "review",
                "namespace": "shared"}]), identity=local, now=NOW)
        with self.assertRaises(FederationError):  # 收件人不符
            verify_share_package(package, identity=local,
                                 local_instance_id=local.instance_id,
                                 now=NOW)
        with self.assertRaises(FederationError):  # issued 未来
            verify_share_package(_redigest(
                package, issued_at=_iso(NOW + timedelta(hours=1)),
                expires_at=_iso(NOW + timedelta(hours=2))),
                identity=local, now=NOW)
        seen: set = set()
        self.assertTrue(verify_share_package(
            package, identity=local, now=NOW,
            seen_packages=seen)["ok"])
        replay = verify_share_package(
            package, identity=local, now=NOW, seen_packages=seen)
        self.assertFalse(replay["ok"])
        self.assertIn("重放", replay["reason"])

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
        self.assertEqual(status["delegation_decision_ceiling"],
                         "needs_confirmation")
        self.assertTrue(status["evaluate_never_acceptable"])
        self.assertFalse(status["asymmetric_signature_verified"])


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
        self.assertEqual(payload["delegation_decision_ceiling"],
                         "needs_confirmation")
        proc = self._run("share-check", "--to", "xg-" + "a" * 16)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("拒绝", proc.stdout)
        proc = self._run("delegate", "--to", "bad", "--task", "x",
                         "--accept", "y")
        self.assertEqual(proc.returncode, 2)
        proc = self._run("share-check", "--to", "xg-" + "a" * 16,
                         "--namespace", "shared\x1b[31m")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
