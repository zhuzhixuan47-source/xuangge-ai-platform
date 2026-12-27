"""v0.6 生产就绪准备测试：清单/演练脚本/UNKNOWN 处置/就绪聚合。

全部离线：不启动 Listener/SCM、不执行生成的 PowerShell 脚本、
不发真实请求。subprocess encoding=utf-8，sqlite closing。
"""
from __future__ import annotations

import json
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

from xg_platform.production_readiness import (  # noqa: E402
    H2D_NOT_TESTED, INSTALL_SCRIPT_NAME, REHEARSAL_SCRIPT_NAME,
    ROLLBACK_SCRIPT_NAME, build_launch_checklist,
    collect_production_readiness, production_readiness_summary,
    render_install_script, render_rehearsal_script,
    render_rollback_script, scan_unknown_requests,
    validate_checklist, validate_unknown_evidence,
    write_production_scripts)

RESOURCES = ("worker_terminated", "pipe_closed", "job_closed",
             "worker_handles_closed")


def _bundle(**overrides) -> dict:
    now = datetime.now(timezone.utc)
    bundle = {
        "request_id": "req-unknown-1",
        "recovery_generation": 3,
        "decision": "resources_closed",
        "audit_record_id": "audit-2026-001",
        "auditor_signoff": "审计员已复核四类证据",
        "evidence": [
            {"kind": kind, "adapter_id": "os-adapter-1",
             "observed_value": "confirmed",
             "observed_at": now.isoformat(),
             "nonce": f"nonce-{kind}",
             "signature_hex": "a" * 64}
            for kind in RESOURCES],
    }
    bundle.update(overrides)
    return bundle


class ChecklistTests(unittest.TestCase):
    def test_checklist_structure_and_gates(self):
        checklist = build_launch_checklist()
        self.assertTrue(checklist["validation"]["ok"],
                        checklist["validation"])
        self.assertTrue(checklist["approval_required"])
        self.assertFalse(checklist["production_started"])
        items = checklist["items"]
        phases = [item["phase"] for item in items]
        self.assertLess(phases.index("approval"),
                        phases.index("install"))
        self.assertTrue(all(item["auto_execute"] is False
                            for item in items))
        self.assertTrue(all(item["rollback"] for item in items
                            if item["phase"] == "install"))
        ids = {item["id"] for item in items}
        for check_id, _ in H2D_NOT_TESTED:
            self.assertIn(f"verify-h2d-{check_id}", ids)
        names = {s["name"] for s in checklist["services"]}
        self.assertEqual(names, {"XGPlatformGuardian",
                                 "XGPlatformGateway"})

    def test_validate_rejects_tampered_checklist(self):
        checklist = build_launch_checklist()
        checklist["items"] = [
            item for item in checklist["items"]
            if item["phase"] != "approval"]
        result = validate_checklist(checklist)
        self.assertFalse(result["ok"])
        self.assertTrue(any("批准" in p for p in result["problems"]))

        checklist = build_launch_checklist()
        checklist["items"][0]["auto_execute"] = True
        self.assertFalse(validate_checklist(checklist)["ok"])

        checklist = build_launch_checklist()
        checklist["production_started"] = True
        self.assertFalse(validate_checklist(checklist)["ok"])


class ScriptTests(unittest.TestCase):
    def test_scripts_dry_run_and_guards(self):
        install = render_install_script(ROOT)
        self.assertIn("dry-run", install)
        self.assertIn("-Execute", install)
        self.assertIn("INSTALL PRODUCTION", install)
        self.assertIn("production_service_entry.py", install)
        self.assertIn("start= demand", install)
        self.assertNotIn("sc.exe start", install)
        rollback = render_rollback_script(ROOT)
        self.assertIn("dry-run", rollback)
        self.assertIn("ROLLBACK PRODUCTION", rollback)
        self.assertIn("sc.exe delete", rollback)
        rehearsal = render_rehearsal_script(ROOT)
        self.assertIn("Get-Service", rehearsal)
        self.assertNotIn("sc.exe create", rehearsal)
        self.assertNotIn("sc.exe delete", rehearsal)
        self.assertNotIn("Start-Service", rehearsal)

    def test_write_scripts_only_to_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = write_production_scripts(root, root / "data")
            self.assertFalse(result["executed"])
            self.assertFalse(result["production_started"])
            for name in (REHEARSAL_SCRIPT_NAME, INSTALL_SCRIPT_NAME,
                         ROLLBACK_SCRIPT_NAME):
                path = root / "data" / name
                self.assertTrue(path.is_file(), name)
                self.assertEqual(
                    result["scripts"][name]["bytes"],
                    path.stat().st_size)
                # utf-8-sig BOM 保证 PowerShell 识别中文注释
                self.assertTrue(
                    path.read_bytes().startswith(b"\xef\xbb\xbf"))


class UnknownEvidenceTests(unittest.TestCase):
    def test_valid_bundle_passes_but_never_auto_clears(self):
        result = validate_unknown_evidence(_bundle())
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["decision"], "resources_closed")
        self.assertFalse(result["auto_clear"])
        self.assertEqual(result["missing_kinds"], [])

    def test_missing_evidence_or_signoff_keeps_quarantine(self):
        bundle = _bundle()
        bundle["evidence"] = bundle["evidence"][:3]
        result = validate_unknown_evidence(bundle)
        self.assertFalse(result["ok"])
        self.assertEqual(result["decision"], "keep_quarantined")
        self.assertIn("worker_handles_closed",
                      result["missing_kinds"])

        result = validate_unknown_evidence(
            _bundle(auditor_signoff=""))
        self.assertFalse(result["ok"])
        self.assertEqual(result["decision"], "keep_quarantined")

    def test_replay_future_and_bad_signature_rejected(self):
        bundle = _bundle()
        bundle["evidence"][1]["nonce"] = bundle["evidence"][0]["nonce"]
        self.assertFalse(validate_unknown_evidence(bundle)["ok"])

        bundle = _bundle()
        future = datetime.now(timezone.utc) + timedelta(hours=1)
        bundle["evidence"][0]["observed_at"] = future.isoformat()
        self.assertFalse(validate_unknown_evidence(bundle)["ok"])

        bundle = _bundle()
        bundle["evidence"][0]["signature_hex"] = "XYZ"
        self.assertFalse(validate_unknown_evidence(bundle)["ok"])

        self.assertFalse(validate_unknown_evidence("nope")["ok"])
        self.assertFalse(validate_unknown_evidence(
            _bundle(decision="clear_now"))["ok"])


class UnknownScanTests(unittest.TestCase):
    def test_scan_readonly_counts_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            # 无 data/ledger 时不建库、存量为零
            empty = scan_unknown_requests(Path(tmp) / "missing")
            self.assertEqual(empty["unknown_quarantined"], 0)
            self.assertFalse((Path(tmp) / "missing").exists())

            db_path = data / "guardian.sqlite3"
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("CREATE TABLE guardian_requests "
                           "(request_id TEXT, state TEXT)")
                db.execute("CREATE TABLE guardian_meta "
                           "(key TEXT, value TEXT)")
                db.executemany(
                    "INSERT INTO guardian_requests VALUES (?, ?)",
                    [("r1", "UNKNOWN_QUARANTINED"),
                     ("r2", "UNKNOWN_QUARANTINED"),
                     ("r3", "CLOSED"), ("r4", "STARTED")])
                db.execute("INSERT INTO guardian_meta VALUES "
                           "('quarantine_fenced', '1')")
                db.commit()
            scan = scan_unknown_requests(data)
            self.assertEqual(scan["unknown_quarantined"], 2)
            self.assertEqual(scan["non_closed"], 3)
            self.assertTrue(scan["quarantine_fenced"])
            self.assertTrue(scan["readonly"])


class ReadinessTests(unittest.TestCase):
    def test_aggregate_honest_not_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = collect_production_readiness(root, root / "data")
            self.assertEqual(report["verdict"], "not_ready")
            self.assertTrue(report["approval_required"])
            self.assertFalse(report["production_started"])
            self.assertTrue(report["readonly"])
            blockers = "；".join(report["blockers"])
            self.assertIn("生产入口", blockers)
            self.assertIn("Cameron 单独批准未下", blockers)
            self.assertIn("scm_service_install_start_stop", blockers)
            self.assertFalse((root / "data").exists())  # 只读不建目录

    def test_summary_default_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = production_readiness_summary(
                Path(tmp), Path(tmp) / "data")
            self.assertTrue(summary["checklist_ok"])
            self.assertEqual(summary["unknown_quarantined"], 0)
            self.assertEqual(len(summary["h2d_not_tested"]), 7)
            self.assertFalse(summary["production_started"])

    def test_doctor_includes_readiness_check(self):
        from xg_platform.doctor import collect_doctor
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = collect_doctor(root, root / "data")
            by_name = {c["name"]: c for c in report["checks"]}
            self.assertIn("生产就绪准备", by_name)
            self.assertEqual(by_name["生产就绪准备"]["status"], "ok",
                             by_name["生产就绪准备"])
            self.assertFalse((root / "data").exists())


class CliTests(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable,
             str(ROOT / "tools" / "production_readiness.py"), *args],
            capture_output=True, text=True, encoding="utf-8",
            timeout=120)

    def test_cli_checklist_and_readiness(self):
        proc = self._run("checklist", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["validation"]["ok"])

        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run("--root", tmp, "--data-dir",
                             str(Path(tmp) / "data"),
                             "readiness", "--json")
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "not_ready")
            self.assertTrue(payload["hard_blockers"])

    def test_cli_scripts_and_unknown_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = self._run("--root", tmp, "--data-dir",
                             str(root / "data"), "scripts")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("只生成未执行", proc.stdout)
            self.assertTrue(
                (root / "data" / INSTALL_SCRIPT_NAME).is_file())

            bundle_path = root / "bundle.json"
            bundle_path.write_text(
                json.dumps(_bundle()), encoding="utf-8")
            proc = self._run("unknown-validate", "--file",
                             str(bundle_path))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("永不自动清除", proc.stdout)

            bundle_path.write_text(
                json.dumps(_bundle(audit_record_id="")),
                encoding="utf-8")
            proc = self._run("unknown-validate", "--file",
                             str(bundle_path))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("keep_quarantined", proc.stdout)

    def test_doctor_cli_production_readiness_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "doctor.py"),
                 "--root", tmp, "--data-dir",
                 str(Path(tmp) / "data"),
                 "--production-readiness", "--json"],
                capture_output=True, text=True, encoding="utf-8",
                timeout=120)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "not_ready")
            self.assertFalse(payload["production_started"])


if __name__ == "__main__":
    unittest.main()
