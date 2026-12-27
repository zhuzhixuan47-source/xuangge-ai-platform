"""v0.6 非对称签名骨架测试：Ed25519/钉住/轮换/信封回执验签。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.asymmetric_signing import (  # noqa: E402
    AsymmetricSigningError, PinStore, PinnedPublicKey,
    asymmetric_signing_status, build_rotation_proof,
    create_signing_keypair, key_id_for_public_key,
    load_signing_keypair, public_key_from_seed,
    save_signing_keypair, sign_message, validate_public_key,
    verify_message, verify_signature_block)
from xg_platform.federation import (  # noqa: E402
    FederationError, TrustRegistry, build_acceptance_receipt,
    build_delegation_envelope, create_identity, evaluate_delegation,
    federation_status, verify_receipt)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _seed(label: str) -> bytes:
    return hashlib.sha256(label.encode()).digest()


def _keypair(label: str):
    return create_signing_keypair(_seed(label), now=NOW)


def _identity(label: str):
    return create_identity(label, secret=_seed("hmac-" + label),
                           now=NOW)


class Ed25519Tests(unittest.TestCase):
    def test_rfc8032_vector(self):
        seed = bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b3269197"
            "03bac031cae7f60")
        public = public_key_from_seed(seed)
        self.assertEqual(
            public.hex(),
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325a"
            "f021a68f707511a")
        signature = sign_message(seed, b"")
        self.assertEqual(
            signature.hex(),
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d"
            "873e065224901555fb8821590a33bacc61e39701cf9b46bd2"
            "5bf5f0595bbe24655141438e7a100b")
        self.assertTrue(verify_message(public, signature, b""))
        self.assertFalse(verify_message(public, signature, b"x"))

    def test_sign_verify_tamper_and_wrong_key(self):
        kp, other = _keypair("alice"), _keypair("bob")
        block = kp.sign_payload({"task": "巡检"},
                                context="delegation_envelope")
        self.assertTrue(verify_signature_block(
            {"task": "巡检"}, block, context="delegation_envelope"))
        self.assertFalse(verify_signature_block(
            {"task": "删除"}, block, context="delegation_envelope"))
        self.assertFalse(verify_signature_block(
            {"task": "巡检"}, block, context="acceptance_receipt"))
        forged = dict(block)
        forged["public_key_hex"] = other.public_key_hex
        forged["key_id"] = other.key_id
        self.assertFalse(verify_signature_block(
            {"task": "巡检"}, forged, context="delegation_envelope"))
        bad_sig = bytearray(bytes.fromhex(block["signature_hex"]))
        bad_sig[0] ^= 1
        forged2 = dict(block, signature_hex=bad_sig.hex())
        self.assertFalse(verify_signature_block(
            {"task": "巡检"}, forged2, context="delegation_envelope"))

    def test_malformed_and_small_order_rejected(self):
        kp = _keypair("carol")
        sig = kp.sign(b"hello")
        self.assertFalse(verify_message(b"\x00" * 32, sig, b"hello"))
        self.assertFalse(verify_message(kp.public_key, b"\x00" * 64,
                                        b"hello"))
        self.assertFalse(verify_message(kp.public_key, sig, "hello"))
        with self.assertRaises(AsymmetricSigningError):
            validate_public_key(b"\x00" * 32)  # 小阶/恒等相关点
        with self.assertRaises(AsymmetricSigningError):
            validate_public_key(b"\xff" * 32)  # y >= p 非规范
        with self.assertRaises(AsymmetricSigningError):
            create_signing_keypair(b"\x01" * 32)  # 低熵种子

    def test_keypair_file_roundtrip_and_no_overwrite(self):
        kp = _keypair("dave")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "federation" / "signing_key.json"
            save_signing_keypair(kp, path)
            loaded = load_signing_keypair(path)
            self.assertEqual(loaded.public_key_hex, kp.public_key_hex)
            self.assertEqual(loaded.key_id, kp.key_id)
            self.assertNotIn(kp._seed.hex(), repr(kp))
            with self.assertRaises(AsymmetricSigningError):
                save_signing_keypair(kp, path)  # 默认不覆盖
            if os.name == "posix":
                os.chmod(path, 0o644)
                with self.assertRaises(AsymmetricSigningError):
                    load_signing_keypair(path)  # 权限过宽拒绝


class PinStoreTests(unittest.TestCase):
    def setUp(self):
        self.peer = _identity("peer")
        self.kp = _keypair("peer-ed")
        self.store = PinStore()

    def test_pin_and_verify_payload(self):
        pin = self.store.pin(self.peer.instance_id,
                             self.kp.public_key_hex, now=NOW)
        self.assertEqual(pin.key_id, self.kp.key_id)
        block = self.kp.sign_payload({"a": 1}, context="ctx")
        verdict = self.store.verify_payload(
            self.peer.instance_id, {"a": 1}, block, context="ctx",
            signed_at=NOW, now=NOW)
        self.assertTrue(verdict["verified"])
        # 幂等重钉同一钥
        again = self.store.pin(self.peer.instance_id,
                               self.kp.public_key_hex, now=NOW)
        self.assertEqual(again.key_id, pin.key_id)

    def test_unpinned_and_wrong_instance_intercepted(self):
        block = self.kp.sign_payload({"a": 1}, context="ctx")
        verdict = self.store.verify_payload(
            self.peer.instance_id, {"a": 1}, block, context="ctx",
            signed_at=NOW, now=NOW)
        self.assertFalse(verdict["verified"])
        self.assertIn("未钉住", verdict["reason"])
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW)
        other = _identity("other")
        verdict = self.store.verify_payload(
            other.instance_id, {"a": 1}, block, context="ctx",
            signed_at=NOW, now=NOW)
        self.assertFalse(verdict["verified"])

    def test_second_active_key_requires_rotation(self):
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW)
        new = _keypair("peer-ed-2")
        with self.assertRaises(AsymmetricSigningError):
            self.store.pin(self.peer.instance_id, new.public_key_hex,
                           now=NOW)

    def test_revoke_immediate_and_no_repin(self):
        pin = self.store.pin(self.peer.instance_id,
                             self.kp.public_key_hex, now=NOW)
        block = self.kp.sign_payload({"a": 1}, context="ctx")
        self.store.revoke(self.peer.instance_id, pin.key_id,
                          now=NOW, reason="suspected compromise")
        verdict = self.store.verify_payload(
            self.peer.instance_id, {"a": 1}, block, context="ctx",
            signed_at=NOW - timedelta(hours=1), now=NOW)
        self.assertFalse(verdict["verified"])
        self.assertIn("撤销", verdict["reason"])
        with self.assertRaises(AsymmetricSigningError):
            self.store.pin(self.peer.instance_id,
                           self.kp.public_key_hex, now=NOW)

    def test_expiry_window(self):
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW, expires_at=NOW + timedelta(days=1))
        block = self.kp.sign_payload({"a": 1}, context="ctx")
        late = NOW + timedelta(days=2)
        verdict = self.store.verify_payload(
            self.peer.instance_id, {"a": 1}, block, context="ctx",
            signed_at=late, now=late)
        self.assertFalse(verdict["verified"])
        self.assertFalse(self.store.has_valid_pin(
            self.peer.instance_id, at=late))

    def test_rotation_double_signed_with_overlap(self):
        old_pin = self.store.pin(self.peer.instance_id,
                                 self.kp.public_key_hex, now=NOW)
        new = _keypair("peer-ed-new")
        proof = build_rotation_proof(
            self.peer.instance_id, self.kp, new, now=NOW)
        rotated = self.store.rotate(
            self.peer.instance_id, new.public_key_hex, proof,
            now=NOW, overlap_seconds=3600)
        self.assertEqual(rotated.supersedes_key_id, old_pin.key_id)
        pins = {p.key_id: p for p in
                self.store.pins_for(self.peer.instance_id)}
        self.assertEqual(pins[old_pin.key_id].status, "retiring")
        self.assertEqual(pins[new.key_id].status, "active")
        # 过渡期内旧钥签发仍可验，新钥可验
        old_block = self.kp.sign_payload({"a": 1}, context="ctx")
        self.assertTrue(self.store.verify_payload(
            self.peer.instance_id, {"a": 1}, old_block, context="ctx",
            signed_at=NOW + timedelta(minutes=30),
            now=NOW + timedelta(minutes=30))["verified"])
        new_block = new.sign_payload({"a": 1}, context="ctx")
        self.assertTrue(self.store.verify_payload(
            self.peer.instance_id, {"a": 1}, new_block, context="ctx",
            signed_at=NOW, now=NOW)["verified"])
        # 过渡期后旧钥签发拒绝
        self.assertFalse(self.store.verify_payload(
            self.peer.instance_id, {"a": 1}, old_block, context="ctx",
            signed_at=NOW + timedelta(hours=2),
            now=NOW + timedelta(hours=2))["verified"])

    def test_rotation_forged_proof_rejected(self):
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW)
        new = _keypair("peer-ed-new2")
        attacker = _keypair("attacker")
        proof = build_rotation_proof(
            self.peer.instance_id, attacker, new, now=NOW)
        # 旧钥签名不是钉住钥所签（old_key_id 也不匹配）
        with self.assertRaises(AsymmetricSigningError):
            self.store.rotate(self.peer.instance_id,
                              new.public_key_hex, proof, now=NOW)
        proof2 = build_rotation_proof(
            self.peer.instance_id, self.kp, new, now=NOW)
        proof2["new_signature_hex"] = "00" * 64
        with self.assertRaises(AsymmetricSigningError):
            self.store.rotate(self.peer.instance_id,
                              new.public_key_hex, proof2, now=NOW)
        # 失败轮换不改变钉住状态
        self.assertEqual(
            self.store.active_pin(self.peer.instance_id, at=NOW).key_id,
            self.kp.key_id)

    def test_pin_store_persistence_and_tamper(self):
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "federation" / "pinned_keys.json"
            self.store.save(path)
            loaded = PinStore.load(path)
            self.assertEqual(
                loaded.active_pin(self.peer.instance_id, at=NOW).key_id,
                self.kp.key_id)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["pins"][0]["public_key_hex"] = \
                _keypair("evil").public_key_hex
            path.write_text(json.dumps(payload), encoding="utf-8")
            if os.name == "posix":
                os.chmod(path, 0o600)
            with self.assertRaises(AsymmetricSigningError):
                PinStore.load(path)  # key_id 与公钥不匹配

    def test_direct_construction_validation(self):
        pin = PinnedPublicKey(
            instance_id=self.peer.instance_id,
            public_key_hex=self.kp.public_key_hex,
            pinned_at="2026-12-26T12:00:00+00:00")
        other = _keypair("other-ed")
        pin2 = PinnedPublicKey(
            instance_id=self.peer.instance_id,
            public_key_hex=other.public_key_hex,
            pinned_at="2026-12-26T12:00:00+00:00")
        with self.assertRaises(AsymmetricSigningError):
            PinStore(pins=[pin, pin2])  # 双 active
        with self.assertRaises(AsymmetricSigningError):
            PinStore(pins=[pin, pin])  # 重复


class FederationAsymmetricTests(unittest.TestCase):
    def setUp(self):
        self.peer = _identity("peer")
        self.local = _identity("local")
        self.peer_kp = _keypair("peer-ed")
        self.local_kp = _keypair("local-ed")
        self.trust = TrustRegistry()
        self.trust.set_level(self.peer.instance_id, "trusted")

    def _envelope(self, signed=True):
        return build_delegation_envelope(
            self.peer, to_instance=self.local.instance_id,
            task="巡检项目", acceptance_criteria=["报告生成"],
            capability="project.read", now=NOW,
            signing_keypair=self.peer_kp if signed else None)

    def test_pinned_envelope_verified_but_never_acceptable(self):
        pins = PinStore()
        pins.pin(self.peer.instance_id, self.peer_kp.public_key_hex,
                 now=NOW - timedelta(days=1))
        verdict = evaluate_delegation(
            self._envelope(), local_instance_id=self.local.instance_id,
            trust=self.trust, now=NOW, pin_store=pins)
        self.assertEqual(verdict["decision"], "needs_confirmation")
        self.assertTrue(verdict["asymmetric_signature_verified"])
        self.assertTrue(verdict["signature_verified"])
        self.assertEqual(verdict["signature_scheme"], "ed25519-pinned")
        self.assertFalse(verdict["transport_approved"])

    def test_unpinned_self_asserted_key_not_verified(self):
        verdict = evaluate_delegation(
            self._envelope(), local_instance_id=self.local.instance_id,
            trust=self.trust, now=NOW)
        # R5 M1: pin_store=None 且带签名块拒绝（防漏传降级）
        self.assertEqual(verdict["decision"], "rejected")
        self.assertFalse(verdict["asymmetric_signature_verified"])
        self.assertTrue(verdict["asymmetric_signature_present"])
        # 给了钉住表但未钉住该钥：拦截拒绝
        verdict = evaluate_delegation(
            self._envelope(), local_instance_id=self.local.instance_id,
            trust=self.trust, now=NOW, pin_store=PinStore())
        self.assertEqual(verdict["decision"], "rejected")
        self.assertIn("未钉住", verdict["reason"])

    def test_pinned_missing_signature_downgrade_rejected(self):
        pins = PinStore()
        pins.pin(self.peer.instance_id, self.peer_kp.public_key_hex,
                 now=NOW - timedelta(days=1))
        verdict = evaluate_delegation(
            self._envelope(signed=False),
            local_instance_id=self.local.instance_id,
            trust=self.trust, now=NOW, pin_store=pins)
        self.assertEqual(verdict["decision"], "rejected")
        self.assertIn("防降级", verdict["reason"])

    def test_forged_signature_rejected(self):
        pins = PinStore()
        pins.pin(self.peer.instance_id, self.peer_kp.public_key_hex,
                 now=NOW - timedelta(days=1))
        envelope = self._envelope()
        envelope["task"] = "删除项目"  # 篡改后摘要/签名均失效
        with self.assertRaises(FederationError):
            evaluate_delegation(
                envelope, local_instance_id=self.local.instance_id,
                trust=self.trust, now=NOW, pin_store=pins)
        envelope = self._envelope()
        block = dict(envelope["asymmetric_signature"])
        raw = bytearray(bytes.fromhex(block["signature_hex"]))
        raw[10] ^= 1
        block["signature_hex"] = raw.hex()
        envelope["asymmetric_signature"] = block
        verdict = evaluate_delegation(
            envelope, local_instance_id=self.local.instance_id,
            trust=self.trust, now=NOW, pin_store=pins)
        self.assertEqual(verdict["decision"], "rejected")

    def test_receipt_pinned_verification(self):
        envelope = self._envelope()
        receipt = build_acceptance_receipt(
            self.local, envelope, status="completed",
            result_summary="巡检完成", audit_verdict="PASS", now=NOW,
            signing_keypair=self.local_kp)
        pins = PinStore()
        pins.pin(self.local.instance_id, self.local_kp.public_key_hex,
                 now=NOW - timedelta(days=1))
        verdict = verify_receipt(receipt, envelope, now=NOW,
                                 pin_store=pins)
        self.assertTrue(verdict["ok"])
        self.assertTrue(verdict["asymmetric_signature_verified"])
        # 未钉住：自报公钥不构成身份
        verdict = verify_receipt(receipt, envelope, now=NOW)
        self.assertFalse(verdict["ok"])
        # 已钉住但回执无非对称块：防降级
        unsigned = build_acceptance_receipt(
            self.local, envelope, status="completed",
            result_summary="巡检完成", audit_verdict="PASS", now=NOW)
        verdict = verify_receipt(unsigned, envelope, now=NOW,
                                 pin_store=pins)
        self.assertFalse(verdict["ok"])
        self.assertIn("防降级", verdict["reason"])
        # 旧 HMAC 自验路径不变
        verdict = verify_receipt(unsigned, envelope,
                                 identity=self.local, now=NOW)
        self.assertTrue(verdict["ok"])
        self.assertFalse(verdict["asymmetric_signature_verified"])

    def test_status_honest_labels(self):
        status = federation_status()
        self.assertFalse(status["transport_approved"])
        self.assertTrue(status["evaluate_never_acceptable"])
        asym = status["asymmetric_signing"]
        self.assertTrue(asym["available"])
        self.assertFalse(asym["constant_time"])
        self.assertEqual(asym["decision_ceiling"],
                         "needs_confirmation")
        self.assertEqual(asymmetric_signing_status()["scheme"],
                         "ed25519")


class CliTests(unittest.TestCase):
    def _run(self, data_dir: Path, *args: str):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "federation.py"),
             "--data-dir", str(data_dir), *args],
            capture_output=True, text=True, encoding="utf-8",
            timeout=60)

    def test_cli_signing_key_pin_delegate_rotate_revoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            proc = self._run(data, "signing-key", "--init", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            key = json.loads(proc.stdout)
            self.assertEqual(key["scheme"], "ed25519")
            self.assertNotIn("seed", proc.stdout)
            proc = self._run(data, "identity", "--init", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            identity = json.loads(proc.stdout)
            peer_id = "xg-0123456789abcdef"
            proc = self._run(
                data, "delegate", "--to", peer_id, "--task", "巡检",
                "--accept", "报告", "--asymmetric", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            envelope = json.loads(proc.stdout)
            self.assertIn("asymmetric_signature", envelope)
            # 钉住本机公钥到对端 ID（演示拦截/轮换流程）
            proc = self._run(
                data, "pin-add", "--instance", peer_id,
                "--public-key", key["public_key_hex"], "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            proc = self._run(data, "pin-list", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["active_pins"], 1)
            # 轮换：生成新密钥文件 -> 证明 -> pin-rotate
            new_kp = _keypair("cli-new")
            new_path = Path(tmp) / "new_key.json"
            save_signing_keypair(new_kp, new_path)
            proc = self._run(
                data, "rotation-proof", "--instance", peer_id,
                "--new-key-file", str(new_path), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            proof_path = Path(tmp) / "proof.json"
            proof_path.write_text(proc.stdout, encoding="utf-8")
            proc = self._run(
                data, "pin-rotate", "--instance", peer_id,
                "--public-key", new_kp.public_key_hex,
                "--proof-file", str(proof_path), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rotated = json.loads(proc.stdout)
            self.assertEqual(rotated["key_id"], new_kp.key_id)
            proc = self._run(
                data, "pin-revoke", "--instance", peer_id,
                "--key-id", new_kp.key_id, "--reason", "test",
                "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"],
                             "revoked")
            proc = self._run(data, "status", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            status = json.loads(proc.stdout)
            self.assertTrue(
                status["asymmetric_signing"]["available"])
            self.assertFalse(status["transport_approved"])
            proc = self._run(data, "audit-verify", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])
            self.assertEqual(identity["instance_id"][:3], "xg-")

    def test_cli_rejects_bad_public_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(
                Path(tmp) / "data", "pin-add", "--instance",
                "xg-0123456789abcdef", "--public-key", "zz")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("拒绝", proc.stderr)


if __name__ == "__main__":
    unittest.main()
