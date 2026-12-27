"""安全审计 R5 A路回归：M1-M8 + B路检查点 + 低危。

离线：不联网、不启动生产。subprocess encoding=utf-8，
sqlite closing。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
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

from xg_platform.asymmetric_signing import (  # noqa: E402
    AsymmetricSigningError, PinStore, PinnedPublicKey,
    build_rotation_proof, create_signing_keypair,
    save_signing_keypair)
from xg_platform.data_backup import (  # noqa: E402
    _is_secret_json_key, is_secret_name)
from xg_platform.federation import (  # noqa: E402
    FederationAuditLog, FederationError, TrustRegistry,
    build_acceptance_receipt, build_delegation_envelope,
    create_identity, evaluate_delegation,
    verify_receipt)
from xg_platform.observability import write_audit_checkpoint  # noqa: E402
from xg_platform.production_readiness import (  # noqa: E402
    INSTALL_SCRIPT_NAME, REHEARSAL_SCRIPT_NAME, ROLLBACK_SCRIPT_NAME,
    collect_production_readiness, load_unknown_bundle,
    production_readiness_summary, render_install_script,
    render_rollback_script, scan_unknown_requests,
    validate_unknown_evidence, verify_production_scripts,
    write_production_scripts)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
RESOURCES = ("worker_terminated", "pipe_closed", "job_closed",
             "worker_handles_closed")


def _seed(label: str) -> bytes:
    return hashlib.sha256(("r5a-" + label).encode()).digest()


def _identity(label: str):
    return create_identity(label, secret=_seed("hmac-" + label),
                           now=NOW)


def _bundle(**overrides) -> dict:
    bundle = {
        "request_id": "req-1", "recovery_generation": 1,
        "decision": "resources_closed",
        "audit_record_id": "audit-1", "auditor_signoff": "已复核",
        "evidence": [
            {"kind": kind, "adapter_id": "os-1",
             "observed_value": "CLOSED",
             "observed_at": NOW.isoformat(),
             "nonce": f"nonce-{kind}", "signature_hex": "a" * 64}
            for kind in RESOURCES],
    }
    bundle.update(overrides)
    return bundle


def _ledger_db(path: Path, *, fenced="1", unknown=1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE guardian_requests "
                   "(request_id TEXT, state TEXT)")
        db.execute("CREATE TABLE guardian_meta "
                   "(key TEXT, value)")
        for i in range(unknown):
            db.execute("INSERT INTO guardian_requests VALUES (?,?)",
                       (f"r{i}", "UNKNOWN_QUARANTINED"))
        db.execute("INSERT INTO guardian_meta VALUES "
                   "('quarantine_fenced', ?)", (fenced,))
        db.commit()


class DowngradeTests(unittest.TestCase):
    """M1：任意钉住记录即要求非对称签名。"""

    def setUp(self):
        self.peer = _identity("peer")
        self.local = _identity("local")
        self.peer_kp = create_signing_keypair(_seed("peer-ed"), now=NOW)
        self.trust = TrustRegistry()
        self.trust.set_level(self.peer.instance_id, "trusted")

    def _envelope(self, *, asymmetric=False, now=NOW):
        return build_delegation_envelope(
            self.peer, to_instance=self.local.instance_id,
            task="巡检", acceptance_criteria=["完成"],
            capability="project.read", now=now,
            signing_keypair=self.peer_kp if asymmetric else None)

    def _evaluate(self, envelope, store, now=NOW):
        return evaluate_delegation(
            envelope, local_instance_id=self.local.instance_id,
            trust=self.trust, now=now, pin_store=store)

    def test_revoked_pin_missing_signature_rejected(self):
        store = PinStore()
        pin = store.pin(self.peer.instance_id,
                        self.peer_kp.public_key_hex, now=NOW)
        store.revoke(self.peer.instance_id, pin.key_id, now=NOW)
        verdict = self._evaluate(self._envelope(), store)
        self.assertEqual(verdict["decision"], "rejected")

    def test_expired_pin_missing_signature_rejected(self):
        store = PinStore()
        store.pin(self.peer.instance_id, self.peer_kp.public_key_hex,
                  now=NOW, expires_at=NOW + timedelta(hours=1))
        later = NOW + timedelta(hours=2)
        verdict = self._evaluate(self._envelope(now=later), store,
                                 now=later)
        self.assertEqual(verdict["decision"], "rejected")

    def test_signature_block_without_pin_store_rejected(self):
        verdict = self._evaluate(self._envelope(asymmetric=True), None)
        self.assertEqual(verdict["decision"], "rejected")

    def test_receipt_revoked_no_hmac_fallback(self):
        envelope = build_delegation_envelope(
            self.local, to_instance=self.peer.instance_id,
            task="巡检", acceptance_criteria=["完成"],
            capability="project.read", now=NOW)
        receipt = build_acceptance_receipt(
            self.peer, envelope, status="accepted", now=NOW)
        store = PinStore()
        pin = store.pin(self.peer.instance_id,
                        self.peer_kp.public_key_hex, now=NOW)
        store.revoke(self.peer.instance_id, pin.key_id, now=NOW)
        # 即使 HMAC 可由 peer 本机自验，有撤销记录一律拒绝。
        result = verify_receipt(receipt, envelope,
                                identity=self.peer, now=NOW,
                                pin_store=store)
        self.assertFalse(result["ok"])

    def test_receipt_signature_block_without_pin_store_rejected(self):
        envelope = build_delegation_envelope(
            self.local, to_instance=self.peer.instance_id,
            task="巡检", acceptance_criteria=["完成"],
            capability="project.read", now=NOW)
        receipt = build_acceptance_receipt(
            self.peer, envelope, status="accepted", now=NOW,
            signing_keypair=self.peer_kp)
        result = verify_receipt(receipt, envelope,
                                identity=self.peer, now=NOW,
                                pin_store=None)
        self.assertFalse(result["ok"])


class SignedAtWindowTests(unittest.TestCase):
    """M2：signed_at 回填与 retiring/过期绝对截止。"""

    def setUp(self):
        self.peer = _identity("peer")
        self.kp = create_signing_keypair(_seed("peer-ed"), now=NOW)
        self.store = PinStore()
        self.block = self.kp.sign_payload({"a": 1}, context="ctx")

    def _verify(self, signed_at, now):
        return self.store.verify_payload(
            self.peer.instance_id, {"a": 1}, self.block,
            context="ctx", signed_at=signed_at, now=now)["verified"]

    def test_future_signed_at_rejected(self):
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW)
        self.assertFalse(self._verify(NOW + timedelta(hours=1), NOW))
        self.assertTrue(self._verify(NOW + timedelta(seconds=300), NOW))

    def test_expired_pin_absolute_deadline(self):
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW, expires_at=NOW + timedelta(days=1))
        # 签发在窗口内、7 天 TTL 内评估：可用。
        self.assertTrue(self._verify(NOW, NOW + timedelta(days=2)))
        # now 超过 expires+7 天：回填旧 signed_at 拒绝。
        self.assertFalse(self._verify(NOW, NOW + timedelta(days=9)))

    def test_retiring_overlap_zero(self):
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW - timedelta(days=1))
        new_kp = create_signing_keypair(_seed("peer-ed-new"), now=NOW)
        proof = build_rotation_proof(
            self.peer.instance_id, self.kp, new_kp, now=NOW)
        self.store.rotate(self.peer.instance_id,
                          new_kp.public_key_hex, proof, now=NOW,
                          overlap_seconds=0)
        # signed_at<=轮换时刻且 now<=轮换+7 天：可用。
        self.assertTrue(self._verify(NOW, NOW + timedelta(hours=1)))
        # 轮换后签发拒绝；now 超过轮换+7 天拒绝。
        self.assertFalse(self._verify(NOW + timedelta(seconds=1),
                                      NOW + timedelta(hours=1)))
        self.assertFalse(self._verify(NOW, NOW + timedelta(days=8)))

    def test_not_yet_valid_pin_rejected(self):
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW, not_before=NOW + timedelta(days=1))
        self.assertFalse(self._verify(NOW, NOW))


class UnknownEvidenceTests(unittest.TestCase):
    """M3：枚举/新鲜度/未知字段/结构结论语义。"""

    def test_structure_ok_but_never_clearance(self):
        result = validate_unknown_evidence(_bundle(), now=NOW)
        self.assertTrue(result["structure_ok"], result)
        self.assertEqual(result["clearance_decision"],
                         "keep_quarantined")
        self.assertFalse(result["decision_is_clearance"])
        self.assertIn("不构成清除依据", result["note"])

    def test_observed_value_enum(self):
        bundle = _bundle()
        bundle["evidence"][0]["observed_value"] = "still_open"
        self.assertFalse(
            validate_unknown_evidence(bundle, now=NOW)["ok"])

    def test_unknown_fields_rejected(self):
        self.assertFalse(validate_unknown_evidence(
            _bundle(extra="x"), now=NOW)["ok"])
        bundle = _bundle()
        bundle["evidence"][0]["extra"] = "x"
        self.assertFalse(
            validate_unknown_evidence(bundle, now=NOW)["ok"])

    def test_observed_at_freshness(self):
        bundle = _bundle()
        bundle["evidence"][0]["observed_at"] = (
            NOW - timedelta(days=31)).isoformat()
        self.assertFalse(
            validate_unknown_evidence(bundle, now=NOW)["ok"])
        bundle = _bundle()
        bundle["evidence"][0]["observed_at"] = (
            NOW + timedelta(seconds=301)).isoformat()
        self.assertFalse(
            validate_unknown_evidence(bundle, now=NOW)["ok"])

    def test_bundle_file_dup_keys_and_recursion(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.json"
            path.write_text('{"a": 1, "a": 2}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_unknown_bundle(path)
            path.write_text("[" * 5000 + "]" * 5000,
                            encoding="utf-8")
            with self.assertRaises(ValueError):
                load_unknown_bundle(path)

    def test_cli_wording_not_clearance(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.json"
            bundle = _bundle()
            stamp = datetime.now(timezone.utc).isoformat()
            for entry in bundle["evidence"]:
                entry["observed_at"] = stamp
            path.write_text(json.dumps(bundle), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable,
                 str(ROOT / "tools" / "production_readiness.py"),
                 "unknown-validate", "--file", str(path)],
                capture_output=True, text=True, encoding="utf-8",
                timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("结构校验", proc.stdout)
            self.assertIn("不构成清除依据", proc.stdout)
            self.assertNotIn("resources_closed", proc.stdout)


class UnknownScanTests(unittest.TestCase):
    """M4：扫描 fail-open 修复。"""

    def test_error_ledger_is_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "broken.sqlite3").write_bytes(b"not a database")
            scan = scan_unknown_requests(data)
            self.assertTrue(scan["blockers"], scan)

    def test_truncation_marked(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            for i in range(51):
                with closing(sqlite3.connect(
                        data / f"db{i:02d}.sqlite3")) as db:
                    db.execute("CREATE TABLE t (x TEXT)")
                    db.commit()
            scan = scan_unknown_requests(data)
            self.assertTrue(scan["truncated"])
            self.assertEqual(scan["databases_found"], 51)
            self.assertTrue(scan["blockers"])

    def test_fenced_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            _ledger_db(data / "a.sqlite3", fenced=1)
            scan = scan_unknown_requests(data)
            self.assertTrue(scan["quarantine_fenced"])
            self.assertFalse(scan["blockers"], scan)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            _ledger_db(data / "a.sqlite3", fenced="yes")
            scan = scan_unknown_requests(data)
            self.assertTrue(scan["quarantine_fenced"])
            self.assertTrue(scan["blockers"])

    @unittest.skipUnless(os.name == "posix", "symlink 需要 POSIX")
    def test_symlink_db_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            _ledger_db(Path(tmp) / "real.sqlite3")
            data.mkdir()
            (data / "link.sqlite3").symlink_to(
                Path(tmp) / "real.sqlite3")
            scan = scan_unknown_requests(data)
            self.assertTrue(scan["blockers"])
            self.assertEqual(scan["unknown_quarantined"], 0)

    def test_view_counted_and_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            with closing(sqlite3.connect(
                    data / "v.sqlite3")) as db:
                db.execute("CREATE TABLE real_requests "
                           "(request_id TEXT, state TEXT)")
                db.execute("INSERT INTO real_requests VALUES "
                           "('r1', 'UNKNOWN_QUARANTINED')")
                db.execute("CREATE VIEW guardian_requests AS "
                           "SELECT * FROM real_requests")
                db.execute("CREATE TABLE guardian_meta "
                           "(key TEXT, value TEXT)")
                db.execute("INSERT INTO guardian_meta VALUES "
                           "('quarantine_fenced', '0')")
                db.commit()
            scan = scan_unknown_requests(data)
            self.assertEqual(scan["unknown_quarantined"], 1)
            self.assertTrue(scan["blockers"])

    def test_nested_one_level_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            _ledger_db(data / "sub" / "nested.sqlite3", unknown=2)
            scan = scan_unknown_requests(data)
            self.assertEqual(scan["unknown_quarantined"], 2)

    def test_collect_includes_scan_blockers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / "broken.sqlite3").write_bytes(b"junk")
            report = collect_production_readiness(root, data)
            self.assertTrue(any("UNKNOWN 扫描" in b
                                for b in report["hard_blockers"]),
                            report["hard_blockers"])


class PinStoreIntegrityTests(unittest.TestCase):
    """M5/M6：DoS 防护与 HMAC 完整性。"""

    def setUp(self):
        self.peer = _identity("peer")
        self.kp = create_signing_keypair(_seed("peer-ed"), now=NOW)
        self.store = PinStore()
        self.store.pin(self.peer.instance_id, self.kp.public_key_hex,
                       now=NOW)

    def test_save_signs_and_tamper_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "federation" / "pinned_keys.json"
            self.store.save(path)
            key_path = path.with_name("pinned_keys.key")
            self.assertTrue(key_path.is_file())
            if os.name == "posix":
                self.assertEqual(key_path.stat().st_mode & 0o777,
                                 0o600)
            loaded = PinStore.load(path)
            self.assertFalse(loaded.legacy_unsigned)
            self.assertEqual(loaded.to_dict()["integrity"],
                             "hmac-sha256")
            # 篡改：换公钥并同步 key_id/fingerprint，HMAC 仍拒绝。
            payload = json.loads(path.read_text(encoding="utf-8"))
            evil = create_signing_keypair(_seed("evil"), now=NOW)
            payload["pins"][0]["public_key_hex"] = evil.public_key_hex
            payload["pins"][0]["key_id"] = evil.key_id
            payload["pins"][0]["fingerprint"] = evil.fingerprint
            path.write_text(json.dumps(payload), encoding="utf-8")
            if os.name == "posix":
                os.chmod(path, 0o600)
            with self.assertRaises(AsymmetricSigningError):
                PinStore.load(path)

    def test_rollback_unsigned_rejected_and_legacy_migrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pinned_keys.json"
            legacy_payload = {
                "schema_version": 1, "kind": "pinned_public_keys",
                "pins": [p.to_dict() for p in self.store._pins()]}
            path.write_text(json.dumps(legacy_payload),
                            encoding="utf-8")
            if os.name == "posix":
                os.chmod(path, 0o600)
            loaded = PinStore.load(path)  # 无密钥旧文件：迁移
            self.assertTrue(loaded.legacy_unsigned)
            loaded.save(path)  # 首次 save 签名
            self.assertFalse(loaded.legacy_unsigned)
            # 回滚到无签名旧文件（密钥已存在）：拒绝。
            path.write_text(json.dumps(legacy_payload),
                            encoding="utf-8")
            if os.name == "posix":
                os.chmod(path, 0o600)
            with self.assertRaises(AsymmetricSigningError):
                PinStore.load(path)

    def test_signed_without_key_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pinned_keys.json"
            self.store.save(path)
            path.with_name("pinned_keys.key").unlink()
            with self.assertRaises(AsymmetricSigningError):
                PinStore.load(path)

    def test_load_count_checked_before_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pinned_keys.json"
            payload = {"schema_version": 1,
                       "kind": "pinned_public_keys",
                       "pins": [{"bogus": i} for i in range(257)]}
            path.write_text(json.dumps(payload), encoding="utf-8")
            if os.name == "posix":
                os.chmod(path, 0o600)
            with self.assertRaisesRegex(AsymmetricSigningError,
                                        "数量超限"):
                PinStore.load(path)

    def test_load_recursion_error_converted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pinned_keys.json"
            path.write_text("[" * 5000 + "]" * 5000,
                            encoding="utf-8")
            if os.name == "posix":
                os.chmod(path, 0o600)
            with self.assertRaises(AsymmetricSigningError):
                PinStore.load(path)

    def test_cache_and_tamper_invalidation(self):
        self.assertTrue(self.store.has_any_pin(self.peer.instance_id))
        first = self.store._pins()
        self.assertEqual([p.key_id for p in first],
                         [p.key_id for p in self.store._pins()])
        self.store.pins = list(self.store.pins) + [first[0]]
        with self.assertRaises(AsymmetricSigningError):
            self.store._pins()  # 指纹变化触发复验，重复拒绝


class SecureWriteTests(unittest.TestCase):
    """M7：祖先链接拒绝、父目录权限收紧。"""

    @unittest.skipUnless(os.name == "posix", "symlink 需要 POSIX")
    def test_ancestor_symlink_rejected(self):
        kp = create_signing_keypair(_seed("peer-ed"), now=NOW)
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(AsymmetricSigningError):
                save_signing_keypair(kp, link / "signing_key.json")

    @unittest.skipUnless(os.name == "posix", "权限位需要 POSIX")
    def test_parent_permission_tightened(self):
        store = PinStore()
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "federation"
            parent.mkdir()
            os.chmod(parent, 0o755)
            store.save(parent / "pinned_keys.json")
            self.assertEqual(parent.stat().st_mode & 0o777, 0o700)


class ScriptIntegrityTests(unittest.TestCase):
    """M8：全校验落盘/manifest/verify/binPath/确认短语。"""

    def test_manifest_verify_and_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = write_production_scripts(root, root / "data")
            self.assertTrue(
                (root / "data"
                 / "production_scripts_manifest.json").is_file())
            self.assertEqual(len(
                result["scripts"][INSTALL_SCRIPT_NAME]["sha256"]), 64)
            verdict = verify_production_scripts(root, root / "data")
            self.assertTrue(verdict["ok"], verdict)
            target = root / "data" / INSTALL_SCRIPT_NAME
            target.write_bytes(target.read_bytes() + b"# tamper\r\n")
            verdict = verify_production_scripts(root, root / "data")
            self.assertFalse(verdict["ok"])

    @unittest.skipUnless(os.name == "posix", "symlink 需要 POSIX")
    def test_all_targets_validated_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / ROLLBACK_SCRIPT_NAME).symlink_to(
                Path(tmp) / "elsewhere.ps1")
            with self.assertRaises(ValueError):
                write_production_scripts(root, data)
            self.assertFalse((data / REHEARSAL_SCRIPT_NAME).exists())
            self.assertFalse((data / INSTALL_SCRIPT_NAME).exists())

    def test_binpath_and_case_sensitive_phrase(self):
        install = render_install_script(ROOT)
        self.assertIn(sys.executable, install)
        self.assertIn("-cne 'INSTALL PRODUCTION'", install)
        self.assertIn("-cne 'ROLLBACK PRODUCTION'",
                      render_rollback_script(ROOT))

    def test_cli_scripts_verify_full_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = [sys.executable,
                    str(ROOT / "tools" / "production_readiness.py"),
                    "--root", tmp, "--data-dir", str(root / "data")]
            proc = subprocess.run(
                [*base, "scripts"], capture_output=True, text=True,
                encoding="utf-8", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertRegex(proc.stdout, r"sha256 [0-9a-f]{64}")
            proc = subprocess.run(
                [*base, "scripts", "--verify"], capture_output=True,
                text=True, encoding="utf-8", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)


class FederationCheckpointTests(unittest.TestCase):
    """B路 H3/M7：检查点 in_flight/首写崩溃/触发器。"""

    def test_checkpoint_ahead_one_in_flight_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = FederationAuditLog(Path(tmp) / "federation_audit"
                                     ".sqlite3")
            log.record("identity_initialized", decision="recorded")
            # 模拟检查点先写、commit 未达：检查点恰领先一行。
            write_audit_checkpoint(
                log.db_path, table="federation_audit", rows=2,
                head_seq=2, head_hash="f" * 64)
            verdict = log.verify()
            # 持续领先一行与尾删不可区分：verify fail-closed
            self.assertFalse(verdict["ok"], verdict)
            self.assertEqual(verdict["checkpoint_ahead_by"], 1)
            with self.assertRaises(FederationError):
                log.record("advertisement_built",
                           decision="recorded")
            row = log.record("advertisement_built",
                             decision="recorded",
                             recover_in_flight=True)
            self.assertTrue(row["recovered_in_flight"])
            self.assertTrue(log.verify()["ok"])

    def test_checkpoint_ahead_two_not_tolerated(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = FederationAuditLog(Path(tmp) / "federation_audit"
                                     ".sqlite3")
            log.record("identity_initialized", decision="recorded")
            write_audit_checkpoint(
                log.db_path, table="federation_audit", rows=3,
                head_seq=3, head_hash="f" * 64)
            self.assertFalse(log.verify()["ok"])
            with self.assertRaises(FederationError):
                log.record("advertisement_built", decision="recorded")

    def test_first_write_crash_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = FederationAuditLog(
                Path(tmp) / "a" / "federation_audit.sqlite3")
            source.record("identity_initialized", decision="recorded")
            target_dir = Path(tmp) / "b"
            target_dir.mkdir()
            # 首写崩溃：DB 文件已在（0 行）+ 密钥已生成 + 无检查点。
            (target_dir / "federation_audit.checkpoint.key") \
                .write_bytes(
                    (Path(tmp) / "a"
                     / "federation_audit.checkpoint.key").read_bytes())
            if os.name == "posix":
                os.chmod(target_dir
                         / "federation_audit.checkpoint.key", 0o600)
            db_path = target_dir / "federation_audit.sqlite3"
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("CREATE TABLE federation_audit "
                           "(audit_id TEXT PRIMARY KEY, at TEXT, "
                           "event TEXT, peer_instance TEXT, "
                           "decision TEXT, detail_preview TEXT, "
                           "detail_digest TEXT)")
                db.commit()
            log = FederationAuditLog(db_path)
            row = log.record("identity_initialized",
                             decision="recorded")
            self.assertEqual(row["chain_seq"], 1)
            self.assertTrue(log.verify()["ok"])

    def test_trigger_rejects_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = FederationAuditLog(Path(tmp) / "federation_audit"
                                     ".sqlite3")
            log.record("identity_initialized", decision="recorded")
            with closing(sqlite3.connect(log.db_path)) as db:
                db.execute(
                    "CREATE TRIGGER evil AFTER INSERT ON "
                    "federation_audit BEGIN "
                    "DELETE FROM federation_audit "
                    "WHERE chain_seq = NEW.chain_seq; END")
                db.commit()
            with self.assertRaises(FederationError):
                log.record("advertisement_built", decision="recorded")


class LowSeverityTests(unittest.TestCase):
    def test_fullmatch_trailing_newline(self):
        peer = _identity("peer")
        kp = create_signing_keypair(_seed("peer-ed"), now=NOW)
        with self.assertRaises(AsymmetricSigningError):
            PinnedPublicKey(
                instance_id=peer.instance_id + "\n",
                public_key_hex=kp.public_key_hex,
                pinned_at=NOW.isoformat())

    def test_canonical_rejects_tuple_and_non_str_key(self):
        kp = create_signing_keypair(_seed("peer-ed"), now=NOW)
        with self.assertRaises(AsymmetricSigningError):
            kp.sign_payload({"a": (1, 2)}, context="ctx")
        with self.assertRaises(AsymmetricSigningError):
            kp.sign_payload({1: "x"}, context="ctx")

    def test_weak_seeds_rejected(self):
        rfc_seed = bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b3269197"
            "03bac031cae7f60")
        with self.assertRaises(AsymmetricSigningError):
            create_signing_keypair(rfc_seed, now=NOW)
        with self.assertRaises(AsymmetricSigningError):
            create_signing_keypair(
                hashlib.sha256(b"test").digest(), now=NOW)

    def test_same_key_multiple_instances_rejected(self):
        peer, other = _identity("peer"), _identity("other")
        kp = create_signing_keypair(_seed("peer-ed"), now=NOW)
        store = PinStore()
        store.pin(peer.instance_id, kp.public_key_hex, now=NOW)
        with self.assertRaises(AsymmetricSigningError):
            store.pin(other.instance_id, kp.public_key_hex, now=NOW)

    def test_backup_secret_vocab(self):
        self.assertTrue(is_secret_name("signing_key.json"))
        self.assertTrue(is_secret_name("my_seed.json"))
        self.assertTrue(is_secret_name("seed_hex.json"))
        self.assertTrue(_is_secret_json_key("seed_hex"))
        self.assertTrue(_is_secret_json_key("signing_key"))

    def test_empty_script_and_entry_not_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / INSTALL_SCRIPT_NAME).write_bytes(b"")
            entry = root / "tools" / "production_service_entry.py"
            entry.parent.mkdir()
            entry.write_bytes(b"")
            summary = production_readiness_summary(root, data)
            self.assertNotIn(INSTALL_SCRIPT_NAME,
                             summary["scripts_present"])
            self.assertFalse(summary["production_entry_present"])
            self.assertEqual(summary["production_started_status"],
                             "unknown_not_measured")

    def test_proof_file_dup_and_recursion(self):
        spec = importlib.util.spec_from_file_location(
            "federation_cli", ROOT / "tools" / "federation.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proof.json"
            path.write_text('{"a": 1, "a": 2}', encoding="utf-8")
            with self.assertRaises(FederationError):
                module._read_proof_file(str(path))
            path.write_text("[" * 5000 + "]" * 5000,
                            encoding="utf-8")
            with self.assertRaises(FederationError):
                module._read_proof_file(str(path))


if __name__ == "__main__":
    unittest.main()
