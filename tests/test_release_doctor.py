"""发布打包准备测试：版本一致、doctor 只读自检、可移植包排除密钥。

全部离线：临时目录构造迷你项目，不发请求、不启动 Listener/SCM。
CLI 子进程 encoding=utf-8。
"""
import hashlib
import json
import os
import sqlite3
from contextlib import closing
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import xg_platform  # noqa: E402
from xg_platform.doctor import collect_doctor, format_doctor  # noqa: E402
from xg_platform.release_package import (  # noqa: E402
    MANIFEST_NAME, ReleasePackageError, export_package, verify_package)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _mini_project(root: Path) -> Path:
    """构造可通过 doctor/打包的迷你项目（含应被排除的密钥/数据）。"""
    version = xg_platform.__version__
    _write(root / "pyproject.toml",
           f'[project]\nname = "xg-ai-platform"\n'
           f'version = "{version}"\nrequires-python = ">=3.12"\n')
    _write(root / "README.md",
           f"# 轩哥 AI 智能体平台\n\n> 当前版本：{version}\n")
    _write(root / "CHANGELOG.md", f"# 变更日志\n\n## {version}\n")
    _write(root / ".gitignore", "data/*\n.env\n")
    _write(root / "src/xg_platform/__init__.py",
           f'__version__ = "{version}"\n')
    _write(root / "src/xg_platform/credential_store.py",
           "# 正常源码，文件名含 credential 不应被误伤\n")
    _write(root / "tools/agent_chat.py", "# 对话入口\n")
    _write(root / "tools/doctor.py", "# 自检入口\n")
    _write(root / "docs/USER_MANUAL.md", "# 用户手册\n")
    _write(root / "docs/CREDENTIAL_STORE_DESIGN.md", "# 设计文档\n")
    _write(root / "docs/SECURITY_AUDIT_R4.md",
           "# 安全审计 R4\n\n## 一、发现\n### A 路 中危 12\n"
           "### B 路 高危 3 中危 10\n### C 路 高危 2 中危 6\n"
           "## 二、残余风险\n非对称签名+公钥钉住。\n"
           "## 三、行为变化\n见报告。\n## 四、验证\n1898 tests。\n")
    _write(root / "docs/PRODUCTION_READINESS.md",
           "# 生产就绪准备\n\n不构成上线批准；UNKNOWN 保持隔离；"
           "脚本默认 dry-run。\n")
    _write(root / "docs/PERFORMANCE_R2.md",
           "# 性能与可靠性 R2\n\nLinux 全量 1943 tests，"
           "零新增相关失败，故障 fail-closed。\n")
    _write(root / "docs/SECURITY_AUDIT_R5.md",
           "# 安全审计 R5\n\n## 一、发现\n### A 路 中危 8\n"
           "### B 路 高危 3 中危 7\n### C 路 中危 6\n## 二、无问题\n"
           "## 三、残余风险\nEd25519 非恒定时间。\n"
           "## 四、回归\n共 86 例。\n")
    _write(root / "docs/SECURITY_AUDIT_R6.md",
           "# 安全审计 R6\n\n## 一、发现\n### A 路 中危 5\n"
           "### B 路 高危 1 中危 7\n### C 路 中危 5\n## 二、无问题\n"
           "## 三、残余风险\n离线清单无签名。\n"
           "## 四、回归\n新增回归 70 例。\n")
    _write(root / "docs/SECURITY_AUDIT_R7.md",
           "# 安全审计 R7\n\n## 一、发现\n### A 路 中危 5\n"
           "### B 路 高危 1 中危 8\n### C 路 高危 1 中危 6\n"
           "## 二、无问题\n见报告。\n"
           "## 三、残余风险\n播报脱敏模式匹配局限。\n"
           "## 四、回归\n新增回归 77 例。\n")
    _write(root / "docs/SECURITY_AUDIT_R8.md",
           "# 安全审计 R8\n\n## 一、发现\n"
           "### A 路 高危 2 中危 7\n"
           "### B 路 高危 3 中危 8\n"
           "### C 路 高危 2 中危 7\n"
           "## 二、历轮残余状态\n见报告。\n"
           "## 三、查过且无问题\n见报告。\n"
           "## 四、残余风险\nWindows 实机未验。\n"
           "## 五、回归\n新增回归 69 例。\n")
    from xg_platform.integration_drill import (
        render_v1_launch_checklist_markdown)
    _write(root / "docs/V1_LAUNCH_CHECKLIST.md",
           render_v1_launch_checklist_markdown())
    _write(root / "config/agents.json", json.dumps({
        "schema_version": 1,
        "agents": [{
            "id": "commander", "name": "总指挥", "enabled": True,
            "mode": "orchestrator",
            "permissions": ["task.route", "task.summarize"],
        }],
    }, ensure_ascii=False))
    _write(root / "config/write_policy.json",
           '{"auto_approve": {"enabled": false}}')
    _write(root / "config/web_fetch.json", '{"enabled": false}')
    _write(root / "config/code_sandbox.json", '{"enabled": false}')
    # 应被排除：密钥文件、含密钥值 JSON、运行数据、隐藏文件
    _write(root / "config/.env", "MODEL_API_KEY=should-not-ship\n")
    _write(root / "config/private.key", "-----BEGIN PRIVATE KEY-----\n")
    _write(root / "config/secret.json", '{"note": "x"}')
    _write(root / "config/leaked.json",
           '{"api_key": "sk-should-not-ship"}')
    # R5 M4: 损坏 DB 现在是 blocker，迷你夹具用合法空库
    (root / "data").mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(
            root / "data/agent_state.sqlite3")) as _db:
        _db.execute("CREATE TABLE t (x INTEGER)")
    _write(root / "data/reports/platform_report.md", "# 运行报告\n")
    _write(root / "docs/.hidden.json", "{}")
    return root


class VersionConsistencyTests(unittest.TestCase):
    def test_version_unified_everywhere(self):
        version = xg_platform.__version__
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        self.assertEqual(version, "1.1.0")  # v1.1 正式版
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{version}"', pyproject)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"当前版本：{version}", readme)
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(version, changelog)
        checklist = ROOT / "docs" / "RELEASE_CHECKLIST.md"
        self.assertTrue(checklist.is_file())
        self.assertIn("doctor", checklist.read_text(encoding="utf-8"))

    def test_console_footer_shows_version(self):
        from xg_platform.local_console import _PAGE
        self.assertIn(f"v{xg_platform.__version__}", _PAGE)
        self.assertNotIn("__XG_VERSION__", _PAGE)


class DoctorTests(unittest.TestCase):
    def test_doctor_report_shape_and_categories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            with mock.patch.dict(os.environ, {}, clear=False):
                for name in ("MODEL_API_KEY", "OPENAI_API_KEY",
                             "OKX_API_KEY", "XG_ENABLE_WEB_FETCH",
                             "XG_ENABLE_CODE_SANDBOX"):
                    os.environ.pop(name, None)
                report = collect_doctor(root, root / "data")
        self.assertEqual(report["version"], xg_platform.__version__)
        self.assertTrue(report["readonly"])
        categories = {c["category"] for c in report["checks"]}
        self.assertEqual(categories, {"环境", "配置", "数据", "安全门"})
        names = {c["name"] for c in report["checks"]}
        for expected in ("版本号一致", "模型路由配置", "审计哈希链",
                         "始终允许写策略", "网页抓取 web.fetch",
                         "代码沙箱 code.run", "生产 Listener/SCM",
                         "Ollama 本地模型", "多模态语音/OCR",
                         "协作网络联邦骨架", "本地模型对话",
                         "备份签名与加密", "控制台手机端体验",
                         "量化组合模拟", "目标终身预算",
                         "技能风险门", "联邦审计链",
                         "知识文档版本", "检索评估与记忆衰减",
                         "安全审计 R4", "生产就绪准备",
                         "非对称签名与公钥钉住",
                         "性能与可靠性 R2", "协作竞标与仲裁",
                         "可视化报告", "安全审计 R5",
                         "自动化日历与效果", "插件与技能市场",
                         "自动化规则链", "安全审计 R6",
                         "模拟盘实验室 paper_lab",
                         "安全审计 R7", "全平台整合演练",
                         "文档完整性", "安全审计 R8",
                         "安全审计 R9",
                         "日常实用化（模板/简报）",
                         "本地模型实用化（体检/模板/用量）"):
            self.assertIn(expected, names)
        # 非 ok 项必须带修复建议
        for check in report["checks"]:
            if check["status"] != "ok":
                self.assertTrue(check["fix"], check)
        by_name = {c["name"]: c for c in report["checks"]}
        for name in ("Ollama 本地模型", "多模态语音/OCR",
                     "协作网络联邦骨架", "本地模型对话",
                     "备份签名与加密", "控制台手机端体验",
                     "量化组合模拟", "目标终身预算",
                     "技能风险门", "联邦审计链",
                     "知识文档版本", "检索评估与记忆衰减",
                     "安全审计 R4", "生产就绪准备",
                     "非对称签名与公钥钉住",
                     "性能与可靠性 R2", "协作竞标与仲裁",
                     "可视化报告", "安全审计 R5",
                     "自动化日历与效果", "插件与技能市场",
                     "自动化规则链", "安全审计 R6",
                         "模拟盘实验室 paper_lab",
                         "安全审计 R7", "全平台整合演练",
                         "安全审计 R8"):
            self.assertEqual(by_name[name]["status"], "ok", by_name[name])
        text = format_doctor(report)
        self.assertIn("doctor 自检", text)
        self.assertIn("【安全门】", text)

    def test_doctor_is_readonly_on_empty_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = sorted(p.relative_to(root).as_posix()
                            for p in root.rglob("*"))
            report = collect_doctor(root, root / "data")
            after = sorted(p.relative_to(root).as_posix()
                           for p in root.rglob("*"))
            self.assertEqual(before, after)  # 不建目录/文件/数据库
            self.assertFalse((root / "data").exists())
        self.assertEqual(report["verdict"], "fail")  # 缺文件如实报 fail
        self.assertGreater(report["counts"]["fail"], 0)

    def test_doctor_flags_broken_config_with_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            _write(root / "config/web_fetch.json", "{broken json")
            _write(root / "config/model_providers.json",
                   '{"transport_enabled": true}')
            report = collect_doctor(root, root / "data")
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertEqual(by_name["web_fetch.json"]["status"], "fail")
        self.assertTrue(by_name["web_fetch.json"]["fix"])
        self.assertEqual(by_name["模型路由配置"]["status"], "fail")
        self.assertIn("transport_enabled",
                      by_name["模型路由配置"]["fix"])

    def test_doctor_never_leaks_credential_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            with mock.patch.dict(
                    os.environ,
                    {"MODEL_API_KEY": "sk-very-secret-value"}):
                report = collect_doctor(root, root / "data")
        blob = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("sk-very-secret-value", blob)
        self.assertIn("MODEL_API_KEY", blob)  # 只报存在

    def test_doctor_cli_json_and_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "doctor.py"),
                 "--root", str(root), "--json"],
                capture_output=True, encoding="utf-8", errors="replace",
                timeout=120)
            self.assertIn(proc.returncode, (0, 1), proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["version"],
                             xg_platform.__version__)
            self.assertIn(report["verdict"], ("ok", "warn", "fail"))


class ReleasePackageTests(unittest.TestCase):
    def test_export_excludes_secrets_and_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            result = export_package(root)
            zip_path = Path(result["zip_path"])
            self.assertTrue(zip_path.is_file())
            self.assertEqual(
                zip_path.parent, (root / "data" / "releases").resolve())
            self.assertFalse(result["secrets_included"])
            self.assertFalse(result["data_included"])
            self.assertGreaterEqual(result["excluded"]["secret_file"], 2)
            self.assertGreaterEqual(
                result["excluded"]["secret_json_value"], 1)
            with zipfile.ZipFile(zip_path) as archive:
                names = archive.namelist()
                blob = b"".join(archive.read(n) for n in names)
            joined = "\n".join(names)
            for forbidden in (".env", "private.key", "secret.json",
                              "leaked.json", "agent_state.sqlite3",
                              "platform_report.md", ".hidden.json",
                              "should-not-ship"):
                self.assertNotIn(forbidden, joined)
            self.assertNotIn(b"should-not-ship", blob)
            # 正常源码/文档不被密钥名规则误伤
            self.assertIn("credential_store.py", joined)
            self.assertIn("CREDENTIAL_STORE_DESIGN.md", joined)
            self.assertIn(MANIFEST_NAME, joined)
            # 旁置 sha256 与实际一致
            sidecar = Path(result["sidecar_path"]).read_text(
                encoding="utf-8")
            digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
            self.assertIn(digest, sidecar)
            self.assertEqual(result["zip_sha256"], digest)

    def test_verify_package_ok_and_tamper_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            result = export_package(root)
            ok = verify_package(Path(result["zip_path"]))
            self.assertTrue(ok["ok"], ok)
            self.assertEqual(ok["version"], xg_platform.__version__)
            # 篡改：重打包时改一个文件内容，清单哈希应不符
            tampered = root / "data" / "releases" / "tampered.zip"
            with zipfile.ZipFile(result["zip_path"]) as src, \
                    zipfile.ZipFile(tampered, "w") as dst:
                for name in src.namelist():
                    raw = src.read(name)
                    if name.endswith("README.md"):
                        raw = raw + b"tampered"
                    dst.writestr(name, raw)
            bad = verify_package(tampered)
            self.assertFalse(bad["ok"])
            self.assertTrue(any("README.md" in issue
                                for issue in bad["issues"]), bad)

    def test_verify_rejects_data_and_secret_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefix = f"xuangge-ai-platform-{xg_platform.__version__}"
            manifest = {
                "version": xg_platform.__version__,
                "secrets_included": False, "data_included": False,
                "files": [],
            }
            evil = root / "evil.zip"
            with zipfile.ZipFile(evil, "w") as archive:
                archive.writestr(f"{prefix}/{MANIFEST_NAME}",
                                 json.dumps(manifest))
                archive.writestr(f"{prefix}/data/agent_state.sqlite3",
                                 b"x")
                archive.writestr(f"{prefix}/config/.env", b"KEY=1")
            result = verify_package(evil)
            self.assertFalse(result["ok"])
            joined = "；".join(result["issues"])
            self.assertIn("运行数据", joined)
            self.assertIn("密钥", joined)

    def test_export_output_must_stay_in_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            with self.assertRaises(ReleasePackageError):
                export_package(root, root / "src" / "releases")
            with self.assertRaises(ReleasePackageError):
                export_package(root, Path(tmp).parent / "outside")

    def test_export_cli_and_verify_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_project(Path(tmp))
            proc = subprocess.run(
                [sys.executable,
                 str(ROOT / "tools" / "export_package.py"),
                 "--root", str(root), "--json"],
                capture_output=True, encoding="utf-8", errors="replace",
                timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(proc.stdout)
            proc = subprocess.run(
                [sys.executable,
                 str(ROOT / "tools" / "export_package.py"),
                 "verify", result["zip_path"]],
                capture_output=True, encoding="utf-8", errors="replace",
                timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("校验通过", proc.stdout)


if __name__ == "__main__":
    unittest.main()
