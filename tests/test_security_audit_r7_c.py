"""安全审计 R7 C 路回归：验收/doctor/quickstart/手册口径。

覆盖 H1（v0.9 paper_lab/多模态深化纳入验收与 doctor）、
M1（磁盘 fail 豁免披露）、M2（check_docs 项数/子命令真校验）、
M3（doctor WAL sidecar 诚实口径）、M4（doctor warn 口径）、
M6（审计步报告记录未重跑、doctor 结构化复用）与低危项
（手册审计索引 R6、quickstart critical 退出码、
acceptance 隔离 --data-dir 明示忽略）。

全部离线；CLI 子进程 encoding=utf-8；sqlite 一律 closing。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import quickstart  # noqa: E402
from xg_platform import doctor as doctor_module  # noqa: E402
from xg_platform.acceptance import (  # noqa: E402
    ACCEPTANCE_STEP_COUNT, REQUIRED_TOOLS, _r4_report_structured,
    check_docs, format_acceptance, multimodal_deepening_probe,
    paper_lab_probe, run_acceptance)
from xg_platform.doctor import collect_doctor  # noqa: E402

_CREDENTIAL_ENV = ("MODEL_API_KEY", "OPENAI_API_KEY", "OKX_API_KEY",
                   "OKX_API_SECRET", "OKX_PASSPHRASE")


def _by_name(report: dict) -> dict:
    return {c["name"]: c for c in report["checks"]}


class DocsCheckTests(unittest.TestCase):
    """M2/H1：REQUIRED_TOOLS 补齐、项数与子命令真校验。"""

    def test_required_tools_and_real_docs_ok(self):
        self.assertIn("strategy_lab.py", REQUIRED_TOOLS)
        self.assertIn("scheduler_setup.py", REQUIRED_TOOLS)
        result = check_docs(ROOT)
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["tools_checked"], len(REQUIRED_TOOLS))

    def _drift_root(self, tmp: str, manual: str) -> Path:
        root = Path(tmp)
        (root / "docs").mkdir(parents=True)
        (root / "tools").mkdir()
        (root / "docs" / "USER_MANUAL.md").write_text(
            manual, encoding="utf-8")
        (root / "tools" / "quickstart.py").write_text(
            (ROOT / "tools" / "quickstart.py").read_text(
                encoding="utf-8"), encoding="utf-8")
        return root

    def test_manual_step_count_drift_detected(self):
        manual = (ROOT / "docs" / "USER_MANUAL.md").read_text(
            encoding="utf-8")
        drifted = manual.replace(
            f"共 {ACCEPTANCE_STEP_COUNT} 项", "共 35 项")
        self.assertNotEqual(drifted, manual)
        with tempfile.TemporaryDirectory() as tmp:
            result = check_docs(self._drift_root(tmp, drifted))
        self.assertFalse(result["ok"])
        self.assertTrue(any("验收项数" in p
                            for p in result["problems"]),
                        result["problems"])

    def test_manual_subcommand_drift_detected(self):
        manual = (ROOT / "docs" / "USER_MANUAL.md").read_text(
            encoding="utf-8")
        drifted = manual.replace(
            "tools\\strategy_lab.py drill", "tools\\strategy_lab.py")
        self.assertNotEqual(drifted, manual)
        with tempfile.TemporaryDirectory() as tmp:
            result = check_docs(self._drift_root(tmp, drifted))
        self.assertTrue(
            any("strategy_lab.py drill" in p
                for p in result["problems"]), result["problems"])

    def test_manual_audit_index_points_to_r7(self):
        manual = (ROOT / "docs" / "USER_MANUAL.md").read_text(
            encoding="utf-8")
        self.assertIn("SECURITY_AUDIT_R7", manual)
        self.assertNotIn("已知残余风险见 `docs/SECURITY_AUDIT_R1.md`",
                         manual)


class ProbeTests(unittest.TestCase):
    """H1：paper_lab/多模态深化真实行为探针。"""

    def test_paper_lab_probe(self):
        detail = paper_lab_probe()
        for marker in ("seek", "帧上限", "robustness", "工作量",
                       "drill 五场景 PASS"):
            self.assertIn(marker, detail)

    def test_multimodal_deepening_probe(self):
        detail = multimodal_deepening_probe()
        for marker in ("语音确认不授权", "超时丢弃", "零调用",
                       "dispatch 恒 False", "脱敏"):
            self.assertIn(marker, detail)

    def test_r4_structured_rejects_scattered_markers(self):
        scattered = "高危 3 高危 2 中危 残余 非对称签名 1898"
        self.assertFalse(_r4_report_structured(scattered))
        real = (ROOT / "docs" / "SECURITY_AUDIT_R4.md").read_text(
            encoding="utf-8")
        self.assertTrue(_r4_report_structured(real))


class AcceptanceExemptionTests(unittest.TestCase):
    """M1/M6/低危：豁免披露、审计措辞、data-dir 忽略、项数不变。"""

    @classmethod
    def setUpClass(cls):
        fake_doctor = {
            "verdict": "fail",
            "counts": {"ok": 1, "warn": 0, "fail": 1},
            "checks": [{"category": "数据", "name": "磁盘空间",
                        "status": "fail", "detail": "可用 0.1 GB",
                        "fix": "清理磁盘"}],
        }
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(doctor_module, "collect_doctor",
                                  return_value=fake_doctor):
            cls.report = run_acceptance(
                ROOT, data_dir=Path(tmp) / "ignored", isolated=True)
        cls.text = format_acceptance(cls.report)

    def test_step_count_unchanged_and_deepening_included(self):
        self.assertEqual(len(self.report["steps"]),
                         ACCEPTANCE_STEP_COUNT)
        by_name = {s["name"]: s for s in self.report["steps"]}
        quant = by_name["量化模拟实验室（纯模拟）"]["detail"]
        self.assertIn("paper_lab", quant)
        self.assertIn("drill 五场景 PASS", quant)
        multi = by_name["多模态深化（会话/截图/播报）"]["detail"]
        self.assertIn("语音确认不授权", multi)
        self.assertIn("零调用", multi)

    def test_disk_exemption_disclosed_everywhere(self):
        self.assertEqual(self.report["failed"], 0)
        self.assertEqual(self.report["verdict"],
                         "PASS_WITH_WARNINGS")
        kinds = [c["kind"] for c in self.report["caveats"]]
        self.assertIn("exempted_doctor_disk_fail", kinds)
        # 健康步磁盘豁免取决于宿主余量（沙箱在小 tmpfs 时也会触发）
        self.assertGreaterEqual(len(self.report["exemptions"]), 1)
        by_name = {s["name"]: s for s in self.report["steps"]}
        self.assertIn("豁免项", by_name["doctor 自检"]["detail"])
        self.assertIn("PASS_WITH_WARNINGS", self.text)
        self.assertIn("豁免/披露", self.text)
        blob = json.dumps(self.report, ensure_ascii=False)
        self.assertIn("exempted_doctor_disk_fail", blob)

    def test_data_dir_ignored_disclosed(self):
        self.assertTrue(self.report["data_dir_ignored"])
        kinds = [c["kind"] for c in self.report["caveats"]]
        self.assertIn("data_dir_ignored", kinds)
        self.assertIn("隔离模式忽略 --data-dir", self.text)

    def test_audit_steps_say_report_record_not_rerun(self):
        by_name = {s["name"]: s for s in self.report["steps"]}
        for name in ("安全审计 R4 口径", "安全审计 R5 口径",
                     "安全审计 R6 口径", "安全审计 R7 口径"):
            detail = by_name[name]["detail"]
            self.assertIn("报告记录", detail, name)
            self.assertIn("未重跑审计", detail, name)


class DoctorWarnTests(unittest.TestCase):
    """M3/M4/H1/M6：doctor warn 口径、WAL sidecar、新检查。"""

    def test_new_checks_ok_on_real_root(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {}, clear=False):
            for name in _CREDENTIAL_ENV:
                os.environ.pop(name, None)
            report = collect_doctor(ROOT, Path(tmp) / "data")
        by_name = _by_name(report)
        self.assertEqual(
            by_name["模拟盘实验室 paper_lab"]["status"], "ok",
            by_name["模拟盘实验室 paper_lab"])
        self.assertEqual(by_name["多模态语音/OCR"]["status"], "ok")
        self.assertIn("深化", by_name["多模态语音/OCR"]["detail"])
        for name in ("安全审计 R4", "安全审计 R5", "安全审计 R6",
                     "安全审计 R7"):
            self.assertEqual(by_name[name]["status"], "ok", name)
            self.assertIn("未重跑审计", by_name[name]["detail"])
        self.assertIn("WAL sidecar（只读口径）", by_name)
        self.assertTrue(report["readonly_caveats"])

    def test_write_policy_deviation_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "write_policy.json").write_text(
                json.dumps({"auto_approve": {
                    "enabled": True, "max_bytes": 131072,
                    "rate_limit": 20, "rate_window_seconds": 60,
                    "denied_prefixes": []}}), encoding="utf-8")
            report = collect_doctor(root, root / "data")
        check = _by_name(report)["始终允许写策略"]
        self.assertEqual(check["status"], "warn", check)
        for marker in ("偏离基线", "65536", "次/小时",
                       "denied_prefixes 为空"):
            self.assertIn(marker, check["detail"])
        self.assertTrue(check["fix"])

    def test_write_policy_baseline_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = collect_doctor(ROOT, Path(tmp) / "data")
        check = _by_name(report)["始终允许写策略"]
        self.assertEqual(check["status"], "ok", check)

    def test_credential_env_presence_warns_without_value(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(
                        os.environ,
                        {"OKX_API_KEY": "r7c-secret-value"}):
            report = collect_doctor(ROOT, Path(tmp) / "data")
        check = _by_name(report)["真实凭据环境变量"]
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("OKX_API_KEY", check["detail"])
        self.assertNotIn("r7c-secret-value",
                         json.dumps(report, ensure_ascii=False))

    def test_enabled_plugin_and_elevated_skill_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "plugin_state.json").write_text(
                json.dumps({"enabled": ["text_tools"]}),
                encoding="utf-8")
            (data / "skill_state.json").write_text(
                json.dumps({"enabled": ["weekly_report"],
                            "installed": [], "disabled": []}),
                encoding="utf-8")
            report = collect_doctor(ROOT, data)
        by_name = _by_name(report)
        plugin = by_name["插件"]
        self.assertEqual(plugin["status"], "warn", plugin)
        self.assertIn("text_tools", plugin["detail"])
        skill = by_name["技能风险门"]
        self.assertEqual(skill["status"], "warn", skill)
        self.assertIn("weekly_report", skill["detail"])

    def test_wal_sidecar_created_by_readonly_open_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            db_path = data / "agent_state.sqlite3"
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE t (x INTEGER)")
                db.execute("INSERT INTO t VALUES (1)")
                db.commit()
            # 正常关闭后 sidecar 被 checkpoint 清理
            self.assertFalse(
                (data / "agent_state.sqlite3-wal").exists())
            report = collect_doctor(root, data)
            check = _by_name(report)["WAL sidecar（只读口径）"]
            self.assertEqual(check["status"], "warn", check)
            self.assertIn("新出现", check["detail"])
            self.assertIn("不删除", check["detail"])
            self.assertTrue(report["wal_sidecars_new"])
            self.assertTrue(check["fix"])


class QuickstartExitTests(unittest.TestCase):
    """低危：健康 critical 退出码非零。"""

    def test_critical_health_nonzero_exit(self):
        payload = {"env_ok": True,
                   "health": {"status": "critical"}}
        with mock.patch.object(quickstart, "collect_quickstart",
                               return_value=payload), \
                mock.patch.object(quickstart, "format_quickstart",
                                  return_value="x"):
            self.assertEqual(quickstart.main([]), 1)
            self.assertEqual(quickstart.main(["--json"]), 1)

    def test_healthy_zero_exit(self):
        payload = {"env_ok": True, "health": {"status": "healthy"}}
        with mock.patch.object(quickstart, "collect_quickstart",
                               return_value=payload), \
                mock.patch.object(quickstart, "format_quickstart",
                                  return_value="x"):
            self.assertEqual(quickstart.main([]), 0)

    def test_cli_subprocess_utf8(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "quickstart.py"),
             "--no-demo", "--json"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120, cwd=ROOT)
        payload = json.loads(proc.stdout)
        expected = 1 if (not payload["env_ok"]
                         or payload["health"]["status"]
                         == "critical") else 0
        self.assertEqual(proc.returncode, expected, proc.stderr)


if __name__ == "__main__":
    unittest.main()
