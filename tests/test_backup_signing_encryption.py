"""备份签名与口令加密测试（v0.4，离线、零成本）。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.data_backup import (  # noqa: E402
    BackupError, backup_signing_status, create_backup,
    is_encrypted_backup, list_backups, plan_restore, restore_backup,
    restore_drill, signing_key_path, verify_backup)

PASSPHRASE = "correct-horse-2026"
MARKER = "sensitive-marker-content"


def _make_root(base: Path) -> Path:
    root = base / "platform"
    (root / "data").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "agents.json").write_text(
        json.dumps({"agents": [MARKER]}), encoding="utf-8")
    (root / "data" / "tasks.json").write_text(
        '{"schema_version": 1, "tasks": [], "audit": []}',
        encoding="utf-8")
    return root


def _craft_unsigned(path: Path) -> Path:
    raw = b'{"agents": ["legacy"]}'
    manifest = {
        "backup_version": 1, "secrets_included": False,
        "files": [{"arcname": "config/agents.json", "kind": "json",
                   "size_bytes": len(raw),
                   "sha256": hashlib.sha256(raw).hexdigest()}]}
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("config/agents.json", raw)
    return path


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = _make_root(self.base)

    def test_signed_backup_verifies_and_key_not_packed(self):
        result = create_backup(self.root)
        zip_path = Path(result["path"])
        self.assertTrue(result["signed"])
        self.assertFalse(result["encrypted"])
        self.assertEqual(result["manifest"]["encryption"], "none")
        self.assertIn("signature", result["manifest"])
        key_path = signing_key_path(self.root)
        self.assertTrue(key_path.is_file())
        key_hex = json.loads(
            key_path.read_text(encoding="utf-8"))["key_hex"]
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            blob = b"".join(archive.read(n) for n in names)
        self.assertNotIn(key_hex.encode(), blob)
        self.assertFalse(any("signing-key" in n for n in names))
        report = verify_backup(zip_path, root=self.root)
        self.assertTrue(report["ok"], report["issues"])
        self.assertTrue(report["signed"])
        self.assertTrue(report["signature_verified"])
        # 不给 root 只验哈希，签名明确未核验
        unchecked = verify_backup(zip_path)
        self.assertTrue(unchecked["ok"])
        self.assertIsNone(unchecked["signature_verified"])
        status = backup_signing_status(self.root)
        self.assertTrue(status["key_present"])
        self.assertEqual(status["key_id"], result["key_id"])
        self.assertNotIn(key_hex, json.dumps(status))

    def test_forged_manifest_fails_signature_and_restore(self):
        result = create_backup(self.root)
        original = Path(result["path"])
        forged = self.base / "forged.zip"
        # 攻击者改文件并重算清单哈希，但无签名密钥
        with zipfile.ZipFile(original) as src:
            manifest = json.loads(src.read("manifest.json"))
            entries = {n: src.read(n) for n in src.namelist()}
        evil = b'{"agents": ["evil"]}'
        entries["config/agents.json"] = evil
        for entry in manifest["files"]:
            if entry["arcname"] == "config/agents.json":
                entry["size_bytes"] = len(evil)
                entry["sha256"] = hashlib.sha256(evil).hexdigest()
        entries["manifest.json"] = json.dumps(manifest).encode()
        with zipfile.ZipFile(forged, "w") as dst:
            for name, raw in entries.items():
                dst.writestr(name, raw)
        # 哈希自洽：不验签会通过，强制验签必须拒绝
        self.assertTrue(verify_backup(forged)["ok"])
        report = verify_backup(forged, root=self.root)
        self.assertFalse(report["ok"])
        self.assertFalse(report["signature_verified"])
        self.assertTrue(any("签名" in i for i in report["issues"]))
        with self.assertRaises(BackupError):
            restore_drill(forged, self.base / "drill", root=self.root)
        with self.assertRaises(BackupError):
            plan_restore(forged, self.root)
        with self.assertRaises(BackupError):
            restore_backup(forged, self.root, force=True)
        self.assertIn(MARKER, (self.root / "config" / "agents.json")
                      .read_text(encoding="utf-8"))

    def test_unsigned_legacy_requires_explicit_allow(self):
        legacy = _craft_unsigned(self.base / "legacy.zip")
        self.assertTrue(verify_backup(legacy)["ok"])
        report = verify_backup(legacy, root=self.root)
        self.assertFalse(report["ok"])
        self.assertFalse(report["signed"])
        with self.assertRaises(BackupError):
            restore_backup(legacy, self.root, force=True)
        plan = plan_restore(
            legacy, self.root, allow_unsigned_legacy=True)
        self.assertFalse(plan["signed"])
        restored = restore_backup(
            legacy, self.root, force=True,
            confirm_digest=plan["confirm_code"],
            allow_unsigned_legacy=True)
        self.assertTrue(restored["ok"])
        self.assertIn("legacy", (self.root / "config" / "agents.json")
                      .read_text(encoding="utf-8"))

    def test_missing_signing_key_rejects_signed_backup(self):
        result = create_backup(self.root)
        zip_path = Path(result["path"])
        signing_key_path(self.root).unlink()
        report = verify_backup(zip_path, root=self.root)
        self.assertFalse(report["ok"])
        self.assertTrue(any("密钥缺失" in i for i in report["issues"]))
        with self.assertRaises(BackupError):
            restore_backup(zip_path, self.root, force=True)


class EncryptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = _make_root(self.base)

    def test_encrypted_roundtrip_and_wrong_passphrase(self):
        result = create_backup(
            self.root, encrypt=True, passphrase=PASSPHRASE)
        enc_path = Path(result["path"])
        self.assertTrue(result["encrypted"])
        self.assertTrue(enc_path.name.endswith(".zip.enc"))
        self.assertTrue(is_encrypted_backup(enc_path))
        self.assertNotIn(MARKER.encode(), enc_path.read_bytes())
        self.assertIn(enc_path, list_backups(
            self.root / "data" / "backups"))
        # 无口令 / 错误口令：校验拒绝
        self.assertFalse(
            verify_backup(enc_path, root=self.root)["ok"])
        wrong = verify_backup(
            enc_path, root=self.root, passphrase="wrong-pass-123")
        self.assertFalse(wrong["ok"])
        self.assertTrue(any("MAC" in i for i in wrong["issues"]))
        # 正确口令：验签 + 演练 + 恢复往返
        report = verify_backup(
            enc_path, root=self.root, passphrase=PASSPHRASE)
        self.assertTrue(report["ok"], report["issues"])
        self.assertTrue(report["encrypted"])
        self.assertTrue(report["signature_verified"])
        drill = restore_drill(
            enc_path, self.base / "drill", root=self.root,
            passphrase=PASSPHRASE)
        self.assertTrue(drill["ok"], drill["issues"])
        (self.root / "config" / "agents.json").write_text(
            '{"agents": ["changed"]}', encoding="utf-8")
        with self.assertRaises(BackupError):
            restore_backup(
                enc_path, self.root, force=True,
                passphrase="wrong-pass-123")
        self.assertIn("changed", (self.root / "config" / "agents.json")
                      .read_text(encoding="utf-8"))
        plan = plan_restore(
            enc_path, self.root, passphrase=PASSPHRASE)
        self.assertTrue(plan["encrypted"])
        restored = restore_backup(
            enc_path, self.root, force=True,
            confirm_digest=plan["confirm_code"],
            passphrase=PASSPHRASE)
        self.assertTrue(restored["ok"])
        self.assertIn(MARKER, (self.root / "config" / "agents.json")
                      .read_text(encoding="utf-8"))

    def test_encrypt_requires_explicit_passphrase(self):
        with self.assertRaises(BackupError):
            create_backup(self.root, encrypt=True)
        with self.assertRaises(BackupError):
            create_backup(self.root, encrypt=True, passphrase="short")
        with self.assertRaises(BackupError):
            create_backup(self.root, passphrase=PASSPHRASE)
        self.assertEqual(
            list_backups(self.root / "data" / "backups"), [])

    def test_tampered_ciphertext_rejected(self):
        result = create_backup(
            self.root, encrypt=True, passphrase=PASSPHRASE)
        enc_path = Path(result["path"])
        raw = bytearray(enc_path.read_bytes())
        raw[-1] ^= 0xFF
        tampered = self.base / "tampered.zip.enc"
        tampered.write_bytes(bytes(raw))
        report = verify_backup(
            tampered, root=self.root, passphrase=PASSPHRASE)
        self.assertFalse(report["ok"])

    def test_backup_cli_encrypt_verify_restore(self):
        env = dict(os.environ, XG_BACKUP_PASSPHRASE=PASSPHRASE)

        def run(*argv, env_override=None):
            return subprocess.run(
                [sys.executable, str(ROOT / "tools" / "backup.py"),
                 "--root", str(self.root), *argv],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
                env=env_override or env)

        proc = run("create", "--encrypt")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("口令加密", proc.stdout)
        self.assertIn("HMAC 签名", proc.stdout)
        backups = list_backups(self.root / "data" / "backups")
        self.assertEqual(len(backups), 1)
        enc_path = backups[0]
        proc = run("verify", str(enc_path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("签名已验", proc.stdout)
        bad_env = dict(os.environ,
                       XG_BACKUP_PASSPHRASE="wrong-pass-123")
        proc = run("verify", str(enc_path), env_override=bad_env)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("校验失败", proc.stdout)
        proc = run("restore", str(enc_path))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("恢复预览（未执行）", proc.stdout)
        self.assertIn("签名已验", proc.stdout)
        # 明文签名备份 CLI 校验同样强制验签
        proc = run("create")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plain = [p for p in list_backups(self.root / "data" / "backups")
                 if p.name.endswith(".zip")]
        self.assertEqual(len(plain), 1)
        proc = run("verify", str(plain[0]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("签名已验", proc.stdout)


if __name__ == "__main__":
    unittest.main()
