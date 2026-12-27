"""全平台整合验收测试（v1.1 正式版，离线零成本）。

验收默认隔离沙箱：不污染真实 data/，不启动 Listener/SCM，
不发网络请求。CLI 子进程 encoding=utf-8。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.acceptance import (  # noqa: E402
    check_docs, format_acceptance, run_acceptance)

EXPECTED_STEPS = (
    "文档一致性", "晨间巡检（技能）", "自然语言对话",
    "安全门（写意图拦截）", "技能目录", "自主目标", "任务队列",
    "自动化规则", "自动化日历与效果（只读复验）",
    "报告生成（审批门）", "备份与恢复演练",
    "健康与审计链", "控制台聚合（不启动服务）", "doctor 自检",
    "Ollama 本地模型（默认禁用）", "多模态（语音/OCR 安全口径）",
    "联邦骨架（默认不信任）",
    "本地模型对话（默认 Mock 降级）", "备份签名与加密口径",
    "控制台手机端体验（不启动服务）", "量化组合回测（纯模拟）",
    "目标终身预算（跨运行上限）", "技能风险门（高风险默认禁用）",
    "联邦审计链（检查点锚点）", "知识文档版本溯源",
    "检索评估与记忆衰减", "安全审计 R4 口径",
    "生产就绪准备（不启动生产）", "非对称签名与公钥钉住",
    "性能与可靠性 R2",
    "协作竞标与仲裁（离线模拟）", "可视化报告（离线渲染）",
    "安全审计 R5 口径",
    "插件与技能市场（本地离线）", "自动化规则链（有界防环）",
    "安全审计 R6 口径",
    "量化模拟实验室（纯模拟）", "多模态深化（会话/截图/播报）",
    "安全审计 R7 口径",
    "全平台整合演练（隔离离线）", "文档完整性（只读校验）",
    "安全审计 R8 口径",
    "日常实用化（模板/简报）",
    "本地模型实用化（体检/模板/用量）", "安全审计 R9 口径",
)


class AcceptanceTests(unittest.TestCase):
    def test_docs_consistency(self):
        result = check_docs(ROOT)
        self.assertTrue(result["ok"], result["problems"])
        self.assertGreaterEqual(result["tools_checked"], 24)

    def test_docs_check_detects_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "tools").mkdir()
            (root / "docs" / "USER_MANUAL.md").write_text(
                "py tools\\nonexistent_tool.py\n", encoding="utf-8")
            (root / "pyproject.toml").write_text(
                'version = "9.9.9"\n', encoding="utf-8")
            (root / "README.md").write_text(
                "当前版本：9.9.9\n", encoding="utf-8")
            (root / "CHANGELOG.md").write_text("# 空\n", encoding="utf-8")
            result = check_docs(root)
            self.assertFalse(result["ok"])
            joined = "；".join(result["problems"])
            self.assertIn("nonexistent_tool.py", joined)
            self.assertIn("9.9.9", joined)

    def test_isolated_acceptance_all_pass(self):
        before = sorted(p.name for p in (ROOT / "data").glob("*")) \
            if (ROOT / "data").is_dir() else []
        report = run_acceptance(ROOT, isolated=True)
        self.assertIn(report["verdict"], ("PASS", "PASS_WITH_WARNINGS"),
                      format_acceptance(report))
        self.assertEqual(report["failed"], 0)
        self.assertEqual(report["passed"], len(EXPECTED_STEPS))
        self.assertEqual(
            tuple(s["name"] for s in report["steps"]), EXPECTED_STEPS)
        for step in report["steps"]:
            self.assertEqual(step["status"], "PASS", step)
            self.assertTrue(step["detail"], step)
        text = format_acceptance(report)
        self.assertIn("整合验收", text)
        self.assertIn("PASS 45 / FAIL 0", text)
        self.assertIn("v1.1 正式版验收通过", text)
        # 隔离模式不污染真实 data/
        after = sorted(p.name for p in (ROOT / "data").glob("*")) \
            if (ROOT / "data").is_dir() else []
        self.assertEqual(before, after)

    def test_cli_text_and_json(self):
        base = [sys.executable, str(ROOT / "tools" / "acceptance.py")]
        proc = subprocess.run(base, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=300, cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("整合验收", proc.stdout)
        self.assertIn("结论：PASS", proc.stdout)
        proc = subprocess.run(base + ["--json"], capture_output=True,
                              text=True, encoding="utf-8",
                              errors="replace", timeout=300, cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertIn(report["verdict"], ("PASS", "PASS_WITH_WARNINGS"))
        self.assertTrue(report["isolated"])
        self.assertEqual(len(report["steps"]), len(EXPECTED_STEPS))


if __name__ == "__main__":
    unittest.main()
