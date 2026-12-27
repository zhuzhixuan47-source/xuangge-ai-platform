"""v1.0 准备：全平台整合演练回归（端到端/故障恢复/清单校验）。"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.integration_drill import (  # noqa: E402
    build_v1_launch_checklist, check_v1_checklist_doc,
    render_v1_launch_checklist_markdown, run_end_to_end_drill,
    run_fault_recovery_drill, validate_v1_launch_checklist)


class EndToEndDrillTests(unittest.TestCase):
    def test_full_chain_passes_offline_isolated(self):
        report = run_end_to_end_drill(ROOT)
        self.assertIn(report["verdict"],
                      ("PASS", "PASS_WITH_WARNINGS"), report["stages"])
        self.assertEqual(
            [s["id"] for s in report["stages"]],
            ["dialogue", "goal", "collaboration", "report",
             "backup", "health-console"])
        self.assertTrue(all(s["status"] == "PASS"
                            for s in report["stages"]))
        self.assertEqual(report["passed"], report["total"])
        safety = report["safety"]
        self.assertTrue(safety["isolated_sandbox"])
        for key in ("real_data_touched", "network_requests",
                    "listener_started", "scm_started",
                    "real_model_connected", "live_trading",
                    "credentials_read"):
            self.assertFalse(safety[key], key)
        # 报告不泄漏临时沙箱绝对路径
        dumped = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("xg-drill-e2e-", dumped)
        details = " ".join(s["detail"] for s in report["stages"])
        self.assertIn("写意图被拦截", details)
        self.assertIn("审计员独立复核 PASS", details)
        self.assertIn("只规划不执行", details)


class FaultRecoveryDrillTests(unittest.TestCase):
    def test_crash_corruption_rollback_pass(self):
        report = run_fault_recovery_drill(ROOT)
        self.assertIn(report["verdict"],
                      ("PASS", "PASS_WITH_WARNINGS"), report["stages"])
        self.assertEqual(
            [s["id"] for s in report["stages"]],
            ["crash-queue", "crash-goal", "corruption-backup",
             "corruption-audit-chain", "corruption-database",
             "rollback-refuses-tampered", "rollback-restore"])
        details = " ".join(s["detail"] for s in report["stages"])
        self.assertIn("未自动重放", details)
        self.assertIn("新鲜 running 不误伤", details)
        self.assertIn("篡改备份校验拒绝", details)
        self.assertIn("哈希链检出", details)
        self.assertIn("fail-closed", details)
        self.assertIn("回滚至原哈希", details)
        dumped = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("xg-drill-fault-", dumped)


class BackupCorruptionFailClosedTests(unittest.TestCase):
    """演练发现：篡改压缩流抛 zlib.error 须归一为 ok=False。"""

    def test_verify_tampered_compressed_stream_never_raises(self):
        import tempfile
        from xg_platform.acceptance import _build_sandbox
        from xg_platform.agent_chat import build_chat_service
        from xg_platform.data_backup import create_backup, verify_backup
        with tempfile.TemporaryDirectory() as tmp:
            root = _build_sandbox(ROOT, Path(tmp))
            service = build_chat_service(
                root=root, data_dir=root / "data",
                registry_path=root / "config" / "agents.json")
            service.handle_text("帮我瞅瞅项目结构咋样")
            made = create_backup(root, keep=3)
            raw = Path(made["path"]).read_bytes()
            # 精准篡改最大条目的压缩数据区（容器填充区字节
            # 不在内容哈希覆盖内，不冒充内容篡改）：多个位置
            # 都必须 fail-closed 返回，不抛异常。
            with zipfile.ZipFile(made["path"]) as archive:
                info = max(archive.infolist(),
                           key=lambda i: i.compress_size)
                name_len = int.from_bytes(
                    raw[info.header_offset + 26:
                        info.header_offset + 28], "little")
                extra_len = int.from_bytes(
                    raw[info.header_offset + 28:
                        info.header_offset + 30], "little")
                data_start = (info.header_offset + 30
                              + name_len + extra_len)
            offsets = [data_start + info.compress_size // 4,
                       data_start + info.compress_size // 2,
                       data_start + 3 * info.compress_size // 4]
            for offset in offsets:
                mutated = bytearray(raw)
                mutated[offset] ^= 0xFF
                target = root / "data" / f"tampered-{offset}.zip"
                target.write_bytes(bytes(mutated))
                result = verify_backup(target, root=root)
                self.assertFalse(result["ok"], offset)
                self.assertTrue(result["issues"], offset)
            # 非 zip 垃圾同样拒绝
            garbage = root / "data" / "garbage.zip"
            garbage.write_bytes(b"not a zip" * 128)
            self.assertFalse(verify_backup(garbage, root=root)["ok"])
            with self.assertRaises(zipfile.BadZipFile):
                zipfile.ZipFile(garbage)


class V1ChecklistTests(unittest.TestCase):
    def test_checklist_draft_valid_and_never_auto_executes(self):
        checklist = build_v1_launch_checklist()
        self.assertTrue(checklist["validation"]["ok"],
                        checklist["validation"])
        self.assertEqual(checklist["status"], "draft_not_approved")
        self.assertEqual(checklist["target_version"], "1.0.0")
        self.assertTrue(checklist["approval_required"])
        self.assertFalse(checklist["production_started"])
        for item in checklist["items"]:
            self.assertFalse(item["auto_execute"], item["id"])
            self.assertEqual(item["status"], "pending", item["id"])
            self.assertTrue(item["evidence"].strip(), item["id"])
        phases = [i["phase"] for i in checklist["items"]]
        self.assertLess(phases.index("approval"),
                        phases.index("launch"))
        ids = {i["id"] for i in checklist["items"]}
        for required in ("approval-production-listener-scm",
                         "approval-real-model", "approval-okx-live",
                         "drill-end-to-end", "drill-fault-recovery",
                         "rollback-from-backup"):
            self.assertIn(required, ids)

    def test_checklist_validation_rejects_tampering(self):
        base = build_v1_launch_checklist()
        cases = []
        auto = copy.deepcopy(base)
        auto["items"][0]["auto_execute"] = True
        cases.append(auto)
        done = copy.deepcopy(base)
        done["items"][0]["status"] = "done"
        cases.append(done)
        dup = copy.deepcopy(base)
        dup["items"][1]["id"] = dup["items"][0]["id"]
        cases.append(dup)
        no_approval = copy.deepcopy(base)
        no_approval["items"] = [
            i for i in no_approval["items"]
            if i["phase"] != "approval"]
        cases.append(no_approval)
        no_rollback = copy.deepcopy(base)
        no_rollback["items"] = [
            i for i in no_rollback["items"]
            if i["phase"] != "rollback"]
        cases.append(no_rollback)
        approved = copy.deepcopy(base)
        approved["status"] = "approved"
        cases.append(approved)
        missing = copy.deepcopy(base)
        missing["items"] = [
            i for i in missing["items"]
            if i["id"] != "drill-fault-recovery"]
        cases.append(missing)
        for case in cases:
            result = validate_v1_launch_checklist(case)
            self.assertFalse(result["ok"], case["items"][:1])
            self.assertTrue(result["problems"])
        self.assertFalse(validate_v1_launch_checklist(None)["ok"])
        self.assertFalse(validate_v1_launch_checklist({})["ok"])

    def test_checklist_doc_matches_data(self):
        result = check_v1_checklist_doc(ROOT)
        self.assertTrue(result["ok"], result)
        rendered = render_v1_launch_checklist_markdown()
        doc = (ROOT / "docs" / "V1_LAUNCH_CHECKLIST.md").read_text(
            encoding="utf-8")
        self.assertEqual(doc.strip(), rendered.strip())
        self.assertIn("不构成上线批准", doc)


class IntegrationDrillCliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "integration_drill.py"),
             *args],
            capture_output=True, text=True, encoding="utf-8",
            timeout=300, cwd=ROOT)

    def test_cli_all_json_pass(self):
        proc = self._run("all", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        report = json.loads(proc.stdout)
        self.assertIn(report["verdict"],
                      ("PASS", "PASS_WITH_WARNINGS"))
        self.assertIn(report["end_to_end"]["verdict"],
                      ("PASS", "PASS_WITH_WARNINGS"))
        self.assertIn(report["fault_recovery"]["verdict"],
                      ("PASS", "PASS_WITH_WARNINGS"))
        self.assertTrue(report["checklist"]["ok"])
        self.assertFalse(report["safety"]["listener_started"])

    def test_cli_checklist_and_markdown(self):
        proc = self._run("checklist")
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        self.assertIn("不构成上线批准", proc.stdout)
        proc = self._run("checklist", "--markdown")
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        self.assertIn("`approval-cameron-v1`", proc.stdout)
        self.assertIn("- [ ]", proc.stdout)

    def test_cli_rejects_bad_mode(self):
        proc = self._run("launch-now")
        self.assertEqual(proc.returncode, 2)
        proc = self._run("e2e", "--markdown")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
