"""安全审计 R8 C 路回归：发布包密钥扫描/链接、写批准祖先别名、
SQLite 只读 URI 转义、沙箱默认禁用与输出限长、可观测清洗与
审计链覆盖口径、播报脱敏补漏、h2d UTF-8。

全部离线：临时目录构造，不联网、不启动 Listener/SCM。
子进程 encoding=utf-8，sqlite 连接一律 closing，
符号链接在 Windows 无权限时 skip。
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.code_sandbox import (  # noqa: E402
    CodeSandboxConfig, run_code_sandbox, run_project_test)
from xg_platform.metrics_history import collect_trends  # noqa: E402
from xg_platform.multimodal import build_speech_script  # noqa: E402
from xg_platform.observability import (  # noqa: E402
    AUDIT_CHAIN_COVERAGE_NOTE, AlertStore, _clean_text,
    verify_audit_chains)
from xg_platform.release_package import (  # noqa: E402
    MANIFEST_NAME, ReleasePackageError, export_package, package_name,
    verify_package)
from xg_platform.write_approval import (  # noqa: E402
    WriteApprovalError, WriteApprovalGate, validate_write_target)

# 动态构造假密钥，避免本测试文件自身被发布包密钥扫描排除。
FAKE_SK = "sk-" + "A1b2" * 12
FAKE_AKIA = "AKIA" + "Z9" * 8
FAKE_BEARER = "Bearer " + "aB3dE6" * 8
FAKE_PEM = ("-----BEGIN PRIVATE KEY-----\n" + "QUJD" * 20
            + "\n-----END PRIVATE KEY-----")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _symlink_or_skip(test: unittest.TestCase, target: Path,
                     link: Path, *, is_dir: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:
        test.skipTest(f"symlink unavailable: {exc}")


def _mini_project(root: Path) -> Path:
    _write(root / "README.md", "# demo\n")
    _write(root / "src" / "app.py", "print('ok')\n")
    _write(root / "docs" / "GUIDE.md", "# guide\n")
    return root


class ReleaseSecretScanTests(unittest.TestCase):
    def test_secret_values_in_py_md_toml_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            _write(root / "src" / "leaked.py", f'KEY = "{FAKE_SK}"\n')
            _write(root / "docs" / "LEAK.md",
                   f"aws {FAKE_AKIA}\n{FAKE_PEM}\n")
            _write(root / "pyproject.toml",
                   f'[project]\nname = "x"\n# {FAKE_BEARER}\n')
            result = export_package(root)
            self.assertFalse(result["secrets_included"])
            self.assertGreaterEqual(
                result["excluded"]["secret_text_value"], 3)
            with zipfile.ZipFile(result["zip_path"]) as archive:
                blob = b"".join(
                    archive.read(name) for name in archive.namelist())
            for secret in (FAKE_SK, FAKE_AKIA, "QUJD" * 20):
                self.assertNotIn(secret.encode(), blob)
            self.assertTrue(
                verify_package(Path(result["zip_path"]))["ok"])

    def test_sidecar_symlink_refused_victim_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            releases = root / "data" / "releases"
            releases.mkdir(parents=True)
            victim = Path(tmp) / "victim.txt"
            victim.write_text("original", encoding="utf-8")
            sidecar = releases / f"{package_name()}.zip.sha256"
            _symlink_or_skip(self, victim, sidecar)
            with self.assertRaises(ReleasePackageError):
                export_package(root)
            self.assertEqual(
                victim.read_text(encoding="utf-8"), "original")

    def test_predictable_tmp_symlink_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            releases = root / "data" / "releases"
            releases.mkdir(parents=True)
            victim = Path(tmp) / "victim.bin"
            victim.write_bytes(b"original")
            planted = releases / f".{package_name()}.zip.tmp"
            _symlink_or_skip(self, victim, planted)
            result = export_package(root)
            self.assertEqual(victim.read_bytes(), b"original")
            self.assertTrue(Path(result["zip_path"]).is_file())
            self.assertTrue(
                Path(result["sidecar_path"]).is_file())
            self.assertFalse(
                Path(result["sidecar_path"]).is_symlink())

    def test_verify_rejects_duplicate_and_oversized_and_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            result = export_package(root)
            prefix = package_name()
            manifest = {
                "version": "0.0.0", "secrets_included": False,
                "data_included": False,
                "files": [{"path": "src/app.py",
                           "sha256": hashlib.sha256(
                               b"x").hexdigest(), "size": 1}],
            }
            dup = Path(tmp) / "dup.zip"
            with zipfile.ZipFile(dup, "w") as archive:
                archive.writestr(
                    f"{prefix}/{MANIFEST_NAME}", json.dumps(manifest))
                archive.writestr(f"{prefix}/src/app.py", "x")
                archive.writestr(f"{prefix}/src/app.py", "x")
            verdict = verify_package(dup)
            self.assertFalse(verdict["ok"])
            self.assertTrue(any("重复条目" in i
                                for i in verdict["issues"]))

            big = Path(tmp) / "big.zip"
            manifest["files"] = [{
                "path": "src/big.py", "sha256": "0" * 64,
                "size": 17 * 1024 * 1024}]
            with zipfile.ZipFile(
                    big, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(
                    f"{prefix}/{MANIFEST_NAME}", json.dumps(manifest))
                archive.writestr(f"{prefix}/src/big.py",
                                 b"0" * (17 * 1024 * 1024))
            verdict = verify_package(big)
            self.assertFalse(verdict["ok"])
            self.assertTrue(any("大小超上限" in i
                                for i in verdict["issues"]))

            secret_pkg = Path(tmp) / "secret.zip"
            payload = f'KEY = "{FAKE_SK}"\n'.encode()
            manifest["files"] = [{
                "path": "src/app.py",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size": len(payload)}]
            with zipfile.ZipFile(secret_pkg, "w") as archive:
                archive.writestr(
                    f"{prefix}/{MANIFEST_NAME}", json.dumps(manifest))
                archive.writestr(f"{prefix}/src/app.py", payload)
            verdict = verify_package(secret_pkg)
            self.assertFalse(verdict["ok"])
            self.assertTrue(any("密钥形态" in i
                                for i in verdict["issues"]))
            self.assertTrue(
                verify_package(Path(result["zip_path"]))["ok"])


class WriteApprovalAncestorTests(unittest.TestCase):
    def _project(self, root: Path) -> None:
        (root / "config" / "sub").mkdir(parents=True)
        (root / "docs" / "sub").mkdir(parents=True)

    def test_ancestor_symlink_alias_refused_at_submit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._project(root)
            (root / "docs").rename(root / "docs_real")
            _symlink_or_skip(self, root / "config", root / "docs",
                             is_dir=True)
            with self.assertRaises(WriteApprovalError):
                validate_write_target("docs/sub/note.md", root=root)

    def test_execute_alias_after_approval_refused_and_audited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            self._project(root)
            gate = WriteApprovalGate(
                root=root, db_path=Path(tmp) / "approvals.sqlite3",
                enabled=True)
            request = gate.submit(
                agent_id="engineering", path="docs/sub/note.md",
                content="hello\n", summary="note")
            gate.decide(request["request_id"], approve=True,
                        decided_by="cameron")
            # 批准后把 docs 换成指向 config 的链接（祖先别名）。
            (root / "docs").rename(root / "docs_real")
            _symlink_or_skip(self, root / "config", root / "docs",
                             is_dir=True)
            with self.assertRaises(WriteApprovalError):
                gate.execute(request["request_id"])
            self.assertFalse(
                (root / "config" / "sub" / "note.md").exists())
            events = [row["event"] for row in
                      gate.audit_trail(request["request_id"])]
            self.assertIn("execute_refused", events)


class ReadonlyUriTests(unittest.TestCase):
    FIXED_FILES = (
        "src/xg_platform/agent_improvement.py",
        "src/xg_platform/automation_rules.py",
        "src/xg_platform/data_backup.py",
        "src/xg_platform/document_tools.py",
        "src/xg_platform/local_console.py",
        "src/xg_platform/metrics_history.py",
        "src/xg_platform/scheduler_setup.py",
        "src/xg_platform/strategy_lab.py",
        "src/xg_platform/task_queue.py",
        "tools/dashboard.py",
        "tools/platform_status.py",
    )

    def test_no_unescaped_file_uri_in_fixed_files(self):
        # agent_chat.py:407 由 A 路处理，本路跳过（报告注明）。
        for relative in self.FIXED_FILES:
            text = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn('f"file:', text, relative)

    @unittest.skipIf(os.name == "nt", "? not valid in Windows paths")
    def test_hash_and_question_in_path_reads_real_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data#frag?mode=rwc"
            data_dir.mkdir()
            db_path = data_dir / "agent_state.sqlite3"
            with closing(sqlite3.connect(db_path)) as db:
                db.execute(
                    "CREATE TABLE metric_snapshots ("
                    "id INTEGER PRIMARY KEY, captured_at TEXT, "
                    "source TEXT, health_score REAL, "
                    "health_status TEXT, task_success_rate REAL, "
                    "audit_pass_rate REAL, tasks_total INTEGER, "
                    "tasks_completed INTEGER, goals_completed INTEGER, "
                    "memory_total INTEGER, "
                    "alerts_unacknowledged INTEGER)")
                db.execute(
                    "INSERT INTO metric_snapshots VALUES "
                    "(1, '2026-12-26T00:00:00+00:00', 'manual', 99, "
                    "'healthy', 1, 1, 1, 1, 1, 1, 0)")
                db.commit()
            trends = collect_trends(data_dir)
            self.assertTrue(trends["available"], trends)
            self.assertEqual(trends["count"], 1)


class CodeSandboxGateTests(unittest.TestCase):
    def test_default_and_disabled_do_not_execute(self):
        for config in (None, CodeSandboxConfig(),
                       CodeSandboxConfig(enabled=False)):
            result = run_code_sandbox("print(42)", config=config)
            self.assertEqual(result["status"], "not_enabled")
            self.assertEqual(result["stdout"], "")
        result = run_project_test("tests/test_skills.py")
        self.assertEqual(result["status"], "not_enabled")

    def test_enabled_still_executes(self):
        result = run_code_sandbox(
            "print(6 * 7)", config=CodeSandboxConfig(enabled=True))
        self.assertEqual(result["status"], "ok")
        self.assertIn("42", result["stdout"])

    def test_stderr_flood_killed_and_bounded(self):
        result = run_code_sandbox(
            "raise ValueError('x' * 500000)",
            config=CodeSandboxConfig(enabled=True))
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["output_limit_exceeded"])
        self.assertTrue(result["truncated"])
        self.assertLess(len(result["stderr"]), 3000)


class ObservabilityCleanTests(unittest.TestCase):
    def test_clean_strips_bidi_zero_width_ansi(self):
        dirty = "正\u202e常\u200b告\x1b[31m警\u2066"
        self.assertEqual(_clean_text(dirty), "正常告警")

    def test_alert_roundtrip_cleaned(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AlertStore(Path(tmp) / "agent_state.sqlite3")
            store.raise_alert(
                source="he\u200balth", severity="warning",
                category="x\u202ey", message="配\u2066置损坏",
                dedupe_key="k1")
            rows = store.list_alerts()
            self.assertEqual(rows[0]["source"], "health")
            self.assertEqual(rows[0]["category"], "xy")
            self.assertEqual(rows[0]["message"], "配置损坏")

    def test_audit_chain_coverage_note(self):
        self.assertIn("goal_audit", AUDIT_CHAIN_COVERAGE_NOTE)
        self.assertIn("rule_audit", AUDIT_CHAIN_COVERAGE_NOTE)
        self.assertIn("intake_audit", AUDIT_CHAIN_COVERAGE_NOTE)
        with tempfile.TemporaryDirectory() as tmp:
            chains = verify_audit_chains(Path(tmp))
            self.assertTrue(chains)
            for chain in chains:
                self.assertEqual(chain["coverage_note"],
                                 AUDIT_CHAIN_COVERAGE_NOTE)


class SpeechRedactionTests(unittest.TestCase):
    def test_secret_key_mnemonic_pin_redacted(self):
        cases = (
            ("secret key is hunter2value please note", "hunter2value"),
            ("mnemonic: apple banana cherry dragon eagle falcon "
             "grape hotel igloo jungle kite lemon", "apple"),
            ("助记词：苹果 香蕉 樱桃 龙 鹰 猎鹰 葡萄 酒店", "苹果"),
            ("pin is 1234 do not share", "1234"),
            ("pin code is 2468", "2468"),
        )
        for text, secret in cases:
            spoken = build_speech_script(text).plain_text
            self.assertNotIn(secret, spoken, text)
            self.assertIn("略", spoken, text)

    def test_normal_speech_not_harmed(self):
        spoken = build_speech_script(
            "the pin is on the map and the secret key is required "
            "for login, mnemonic devices help memory").plain_text
        self.assertIn("pin is on the map", spoken)
        self.assertIn("secret key is required", spoken)
        self.assertIn("mnemonic devices help memory", spoken)


class H2dUtf8Tests(unittest.TestCase):
    def test_h2d_stdio_and_subprocess_utf8(self):
        text = (ROOT / "tools" / "h2d_acceptance.py").read_text(
            encoding="utf-8")
        self.assertIn("reconfigure(encoding=\"utf-8\"", text)
        self.assertIn("encoding=\"utf-8\"", text)
        proc = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, 'tools'); "
             "import h2d_acceptance; print('中文-ok')"],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("中文-ok", proc.stdout)


if __name__ == "__main__":
    unittest.main()
