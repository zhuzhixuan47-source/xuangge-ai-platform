"""安全审计 R8 A 路回归：沙箱拷贝/工具读根/演练验收证据口径。

H1 沙箱拷贝拒链接/有界；H2 工具读根绑定服务根（沙箱哨兵）；
M1 setup 失败进报告；M2 detail 脱敏；M3 有界读/deadline/磁盘
caveat；M4 显式禁用与沙箱 config 收紧；M5 清单全函数校验与
渲染转义；M6 空段 FAIL/回滚验签原因；M7 清理失败 caveat；
C-M9 验收清单探针、C-M6 production_started 未实测口径。
子进程 encoding=utf-8，sqlite 用 closing，symlink 用例
Windows 无权限时 skip。
"""
from __future__ import annotations

import copy
import importlib.util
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

from xg_platform import integration_drill as drill  # noqa: E402
from xg_platform.acceptance import (  # noqa: E402
    SandboxBuildError, _build_sandbox, _sanitize_detail,
    run_acceptance)
from xg_platform.integration_drill import (  # noqa: E402
    _Stages, _bounded_stream_copy, build_v1_launch_checklist,
    check_v1_checklist_doc, render_v1_launch_checklist_markdown,
    run_end_to_end_drill, run_fault_recovery_drill,
    run_integration_drill, validate_v1_launch_checklist)
from xg_platform.readonly_agent_loop import (  # noqa: E402
    SubprocessReadOnlyExecutor)


def _make_source(base: Path) -> Path:
    source = base / "source"
    for folder in ("config", "skills", "plugins", "pipelines",
                   "docs"):
        (source / folder).mkdir(parents=True)
    (source / "config" / "agents.json").write_text(
        "{}", encoding="utf-8")
    (source / "README.md").write_text("# 源根\n", encoding="utf-8")
    return source


def _symlink_or_skip(test: unittest.TestCase, link: Path,
                     target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        test.skipTest("symlink creation unavailable (Windows)")


class SandboxCopyTests(unittest.TestCase):
    """H1: glob+copyfile 跟随链接/无上限 → lstat 拒链接+有界。"""

    def test_symlink_json_file_rejected_not_dereferenced(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _make_source(base)
            outside = base / "outside.json"
            outside.write_text('{"secret": true}', encoding="utf-8")
            _symlink_or_skip(
                self, source / "skills" / "evil.json", outside)
            with self.assertRaises(SandboxBuildError):
                _build_sandbox(source, base / "box")

    def test_symlink_source_folder_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _make_source(base)
            real_skills = base / "real-skills"
            real_skills.mkdir()
            (real_skills / "a.json").write_text("{}", encoding="utf-8")
            (source / "skills").rmdir()
            _symlink_or_skip(self, source / "skills", real_skills)
            with self.assertRaises(SandboxBuildError):
                _build_sandbox(source, base / "box")

    def test_oversized_json_and_doc_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _make_source(base)
            (source / "config" / "big.json").write_bytes(
                b"x" * (256 * 1024 + 1))
            with self.assertRaises(SandboxBuildError):
                _build_sandbox(source, base / "box")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _make_source(base)
            (source / "README.md").write_bytes(
                b"x" * (4 * 1024 * 1024 + 1))
            with self.assertRaises(SandboxBuildError):
                _build_sandbox(source, base / "box")

    def test_file_count_limit_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _make_source(base)
            for i in range(201):
                (source / "skills" / f"s{i:03d}.json").write_text(
                    "{}", encoding="utf-8")
            with self.assertRaises(SandboxBuildError):
                _build_sandbox(source, base / "box")

    def test_special_file_rejected(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo unavailable (Windows)")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _make_source(base)
            os.mkfifo(source / "config" / "pipe.json")
            with self.assertRaises(SandboxBuildError):
                _build_sandbox(source, base / "box")

    def test_existing_sandbox_target_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _make_source(base)
            (base / "box" / "platform").mkdir(parents=True)
            with self.assertRaises(SandboxBuildError):
                _build_sandbox(source, base / "box")

    def test_real_config_still_copies_and_tightens(self):
        """M4: 沙箱副本收紧 transport/auto_approve，真实不动。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _make_source(base)
            (source / "config" / "model_providers.json").write_text(
                json.dumps({"transport_enabled": True,
                            "providers": []}), encoding="utf-8")
            (source / "config" / "web_fetch.json").write_text(
                json.dumps({"enabled": True}), encoding="utf-8")
            (source / "config" / "code_sandbox.json").write_text(
                json.dumps({"enabled": True}), encoding="utf-8")
            (source / "config" / "write_policy.json").write_text(
                json.dumps({"auto_approve": {
                    "enabled": True, "max_bytes": 262144,
                    "rate_limit": 1000, "rate_window_seconds": 60,
                    "denied_prefixes": ["config/"]}}),
                encoding="utf-8")
            root = _build_sandbox(source, base / "box")
            providers = json.loads(
                (root / "config" / "model_providers.json")
                .read_text(encoding="utf-8"))
            self.assertFalse(providers["transport_enabled"])
            for name in ("web_fetch.json", "code_sandbox.json"):
                self.assertFalse(json.loads(
                    (root / "config" / name)
                    .read_text(encoding="utf-8"))["enabled"], name)
            policy = json.loads(
                (root / "config" / "write_policy.json")
                .read_text(encoding="utf-8"))["auto_approve"]
            self.assertTrue(policy["enabled"])  # 报告窄口径保留
            self.assertLessEqual(policy["max_bytes"], 64 * 1024)
            self.assertLessEqual(policy["rate_limit"], 20)
            self.assertGreaterEqual(
                policy["rate_window_seconds"], 3600)
            for prefix in ("src/", "skills/", "plugins/"):
                self.assertIn(prefix, policy["denied_prefixes"])
            # 真实源 config 未被改动
            self.assertTrue(json.loads(
                (source / "config" / "web_fetch.json")
                .read_text(encoding="utf-8"))["enabled"])


class ToolReadRootTests(unittest.TestCase):
    """H2: 工具执行绑定服务根，沙箱哨兵可见、真实哨兵不可见。"""

    def _roots(self, base: Path):
        sandbox = base / "sandbox"
        real = base / "real"
        for root, marker in ((sandbox, "SANDBOX_SENTINEL_R8"),
                             (real, "REAL_SENTINEL_R8")):
            (root / "data").mkdir(parents=True)
            (root / "sentinel.md").write_text(marker, encoding="utf-8")
            (root / "data" / "note.md").write_text(
                marker + "_DATA", encoding="utf-8")
        return sandbox, real

    def test_executor_env_binds_sandbox_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox, _real = self._roots(Path(tmp))
            executor = SubprocessReadOnlyExecutor(
                project_root=sandbox)
            cases = [
                ("xg_platform.project_readonly_handlers"
                 ":list_directory", {"path": ""}),
                ("xg_platform.project_readonly_handlers:read_text",
                 {"path": "sentinel.md"}),
                ("xg_platform.project_readonly_handlers:read_text",
                 {"path": "data/note.md"}),
                ("xg_platform.extended_readonly_handlers:grep_files",
                 {"query": "SENTINEL_R8", "path": ""}),
                ("xg_platform.extended_readonly_handlers:search_files",
                 {"pattern": "*.md", "path": ""}),
            ]
            for handler_id, arguments in cases:
                result = executor.execute(
                    handler_id, arguments, timeout_seconds=15,
                    max_output_chars=64_000)
                self.assertEqual(result.status, "success", handler_id)
                self.assertNotIn("REAL_SENTINEL_R8", result.output,
                                 handler_id)
            read = executor.execute(
                "xg_platform.project_readonly_handlers:read_text",
                {"path": "sentinel.md"}, timeout_seconds=15,
                max_output_chars=64_000)
            self.assertIn("SANDBOX_SENTINEL_R8", read.output)

    def test_ambient_env_cannot_redirect_executor(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox, real = self._roots(Path(tmp))
            with mock.patch.dict(
                    os.environ,
                    {"XG_PROJECT_READ_ROOT": str(real)}):
                bound = SubprocessReadOnlyExecutor(
                    project_root=sandbox).execute(
                        "xg_platform.project_readonly_handlers"
                        ":read_text", {"path": "sentinel.md"},
                        timeout_seconds=15, max_output_chars=64_000)
                self.assertIn("SANDBOX_SENTINEL_R8", bound.output)
                self.assertNotIn("REAL_SENTINEL_R8", bound.output)
                # 未绑定构造不继承 ambient env：回落真实项目根
                unbound = SubprocessReadOnlyExecutor().execute(
                    "xg_platform.project_readonly_handlers:read_text",
                    {"path": "README.md"}, timeout_seconds=15,
                    max_output_chars=64_000)
                self.assertEqual(unbound.status, "success")
                self.assertNotIn("REAL_SENTINEL_R8", unbound.output)

    def test_chat_service_tools_read_sandbox_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _build_sandbox(ROOT, Path(tmp))
            (root / "sentinel.md").write_text(
                "SANDBOX_SENTINEL_R8", encoding="utf-8")
            service = drill._service(root, root / "data")
            # M4: 演练服务显式禁用三件套
            self.assertFalse(service.enable_web_fetch)
            self.assertFalse(service.enable_code_sandbox)
            self.assertFalse(service.enable_local_model)
            reply = service.handle_text("查看项目结构")
            self.assertEqual(reply.status, "completed", reply.summary)
            self.assertIn("sentinel.md", reply.output)
            result = service.loop.run(
                agent_id="engineering", task_id="r8-sentinel",
                goal="读哨兵", tool_id="project.read_text",
                arguments={"path": "sentinel.md"})
            self.assertEqual(result.status, "completed", result.summary)
            self.assertIn("SANDBOX_SENTINEL_R8", result.output)
            # 真实根独有文件在沙箱不可见
            missing = service.loop.run(
                agent_id="engineering", task_id="r8-missing",
                goal="读真实独有", tool_id="project.read_text",
                arguments={"path": "docs/ROADMAP.md"})
            self.assertEqual(missing.status, "failed")
            with closing(sqlite3.connect(
                    root / "data" / "tool_audit.sqlite3")) as db:
                rows = db.execute(
                    "SELECT status FROM tool_audit "
                    "ORDER BY rowid DESC LIMIT 2").fetchall()
            self.assertEqual([r[0] for r in rows],
                             ["failed", "success"])


class SetupFailureAndAggregateTests(unittest.TestCase):
    """M1: setup/种子失败进 FAIL 报告，聚合三部分隔离。"""

    def test_drill_setup_failure_report_no_path_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-source-r8"
            for runner in (run_end_to_end_drill,
                           run_fault_recovery_drill):
                report = runner(missing)
                self.assertEqual(report["verdict"], "FAIL")
                self.assertEqual(report["stages"][0]["id"], "setup")
                self.assertEqual(report["stages"][0]["status"],
                                 "FAIL")
                dumped = json.dumps(report, ensure_ascii=False)
                self.assertNotIn(str(missing), dumped)
                self.assertNotIn("Traceback", dumped)

    def test_acceptance_setup_failure_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-source-r8"
            report = run_acceptance(missing, isolated=True)
            self.assertEqual(report["verdict"], "FAIL")
            self.assertEqual(report["steps"][-1]["status"], "FAIL")
            self.assertIn("setup", report["steps"][-1]["name"])
            self.assertNotIn(str(missing),
                             report["steps"][-1]["detail"])

    def test_aggregate_parts_isolated(self):
        fake_fault = _Stages()
        fake_fault.run("x", "假段", lambda: "ok")
        with mock.patch.object(
                drill, "run_end_to_end_drill",
                side_effect=RuntimeError(
                    f"boom at {ROOT} api_key=sk-r8secretvalue")), \
                mock.patch.object(
                    drill, "run_fault_recovery_drill",
                    return_value=fake_fault.report("fault_recovery")):
            report = run_integration_drill(ROOT)
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["end_to_end"]["verdict"], "FAIL")
        self.assertEqual(report["fault_recovery"]["verdict"],
                         "PASS")
        self.assertTrue(report["checklist"]["ok"])
        dumped = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("sk-r8secretvalue", dumped)
        self.assertNotIn(str(ROOT), dumped)

    def test_cli_fallback_exit_1_no_traceback(self):
        spec = importlib.util.spec_from_file_location(
            "xg_drill_cli_r8", ROOT / "tools" / "integration_drill.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with mock.patch.object(
                module, "run_integration_drill",
                side_effect=RuntimeError(
                    f"boom {ROOT} token=r8secrettoken")):
            import contextlib
            import io
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = module.main(["all", "--json"])
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["verdict"], "FAIL")
        self.assertNotIn("r8secrettoken", out.getvalue())
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())

    def test_cli_checklist_subprocess_utf8(self):
        proc = subprocess.run(
            [sys.executable,
             str(ROOT / "tools" / "integration_drill.py"),
             "checklist"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120, cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        self.assertIn("不构成上线批准", proc.stdout)


class SanitizeDetailTests(unittest.TestCase):
    """M2: bidi/零宽、密钥打码、多路径变体、先脱敏后截断。"""

    def test_bidi_zero_width_and_secrets_masked(self):
        text = ("失败 api_key=sk-r8abcdefghij "
                "Bearer r8bearertokenvalue "
                "pass\u200bword=hunter2r8 "
                "\u202eevil\u202c 密码是 r8passwordvalue "
                "https://user:r8urlpass@example.com/x")
        cleaned = _sanitize_detail(text)
        for secret in ("sk-r8abcdefghij", "r8bearertokenvalue",
                       "hunter2r8", "r8passwordvalue", "r8urlpass",
                       "\u200b", "\u202e", "\u202c"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("<redacted>", cleaned)

    def test_path_variants_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp) / "platform"
            source = ROOT
            text = (f"沙箱 {sandbox}/data/x.db 父目录 {tmp} "
                    f"源根 {source}/config/a.json "
                    f"win {str(sandbox).replace('/', chr(92))}"
                    "\\data\\x.db /tmp/other-r8/y.txt")
            cleaned = _sanitize_detail(
                text, [(sandbox, "<sandbox>"), (source, "<source>")])
            self.assertNotIn(str(sandbox), cleaned)
            self.assertNotIn(str(source), cleaned)
            self.assertNotIn(tmp, cleaned)
            self.assertNotIn("/tmp/other-r8", cleaned)

    def test_redact_before_truncate(self):
        text = "x" * 480 + " token=r8tailsecretvalue " + "y" * 200
        cleaned = _sanitize_detail(text, limit=500)
        self.assertLessEqual(len(cleaned), 500)
        self.assertNotIn("r8tailsecretvalue", cleaned)


class BoundedReadDeadlineCaveatTests(unittest.TestCase):
    """M3/M6/M7: 有界流拷贝、deadline、空段、caveat、清理。"""

    def test_bounded_stream_copy_flip_and_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "backup.zip"
            source.write_bytes(bytes(range(256)) * 64)
            dest = base / "tampered.zip"
            copied = _bounded_stream_copy(
                source, dest, limit=1024 * 1024, flip_offset=100)
            self.assertEqual(copied, source.stat().st_size)
            original = source.read_bytes()
            mutated = dest.read_bytes()
            diffs = [i for i in range(len(original))
                     if original[i] != mutated[i]]
            self.assertEqual(diffs, [100])
            with self.assertRaises(ValueError):
                _bounded_stream_copy(
                    source, base / "too-big.zip", limit=1024)
            link = base / "link.zip"
            _symlink_or_skip(self, link, source)
            with self.assertRaises(ValueError):
                _bounded_stream_copy(
                    link, base / "from-link.zip", limit=1024 * 1024)

    def test_checklist_doc_bounded_and_refuses_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "docs").mkdir()
            (base / "docs" / "V1_LAUNCH_CHECKLIST.md").write_bytes(
                b"x" * (1024 * 1024 + 1))
            self.assertFalse(check_v1_checklist_doc(base)["ok"])
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "docs").mkdir()
            _symlink_or_skip(
                self, base / "docs" / "V1_LAUNCH_CHECKLIST.md",
                ROOT / "docs" / "V1_LAUNCH_CHECKLIST.md")
            self.assertFalse(check_v1_checklist_doc(base)["ok"])

    def test_deadline_zero_fails_setup_and_stages(self):
        report = run_end_to_end_drill(ROOT, deadline_seconds=0)
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["stages"][0]["id"], "setup")
        self.assertIn("deadline", report["stages"][0]["detail"])
        report = run_acceptance(ROOT, isolated=True,
                                deadline_seconds=0)
        self.assertEqual(report["verdict"], "FAIL")
        stages = _Stages(deadline=0.0, deadline_seconds=0)
        stages.run("s", "段", lambda: "不应执行")
        self.assertEqual(stages.items[0]["status"], "FAIL")
        self.assertIn("deadline", stages.items[0]["detail"])

    def test_empty_stages_fail_and_caveat_downgrade(self):
        self.assertEqual(_Stages().report("end_to_end")["verdict"],
                         "FAIL")
        stages = _Stages()
        stages.run("s", "段", lambda: "ok")
        stages.caveats.append({
            "kind": "exempted_host_disk_fail",
            "detail": "磁盘 fail 已披露"})
        report = stages.report("end_to_end")
        self.assertEqual(report["verdict"], "PASS_WITH_WARNINGS")
        self.assertEqual(report["caveats"][0]["kind"],
                         "exempted_host_disk_fail")
        warn_only = _Stages()
        warn_only.run("s", "段", lambda: "ok")
        warn_only.caveats.append(
            {"kind": "health_warn", "detail": "warn 已披露"})
        self.assertEqual(
            warn_only.report("end_to_end")["verdict"], "PASS")

    def test_cleanup_failure_caveat_not_mask_verdict(self):
        leftover = Path(tempfile.mkdtemp(prefix="xg-r8-leftover-"))
        self.addCleanup(
            lambda: leftover.rmdir()
            if leftover.exists() else None)

        class _FakeTempDir:
            def __init__(self, **_kwargs):
                self.name = str(leftover)

            def cleanup(self):
                pass  # 模拟清理失败：目录残留

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-source-r8"
            with mock.patch(
                    "xg_platform.integration_drill.tempfile"
                    ".TemporaryDirectory", _FakeTempDir):
                report = run_end_to_end_drill(missing)
        self.assertEqual(report["verdict"], "FAIL")  # 不掩盖
        self.assertIn("cleanup_failed",
                      [c["kind"] for c in report["caveats"]])


class ChecklistValidationTests(unittest.TestCase):
    """M5: validate 全函数、字段上限、render 转义。"""

    def test_malformed_types_return_problems_never_raise(self):
        base = build_v1_launch_checklist()
        cases = [None, [], "x", 42, {}, {"items": "x"},
                 {"items": []}, {"items": [None, 42, "x"]},
                 {"items": [{"id": ["unhashable"],
                             "phase": ["unhashable"],
                             "gate": {"x": 1}, "evidence": 42}]}]
        long_title = copy.deepcopy(base)
        long_title["items"][0]["title"] = "x" * 501
        cases.append(long_title)
        long_evidence = copy.deepcopy(base)
        long_evidence["items"][0]["evidence"] = "x" * 1001
        cases.append(long_evidence)
        bad_id = copy.deepcopy(base)
        bad_id["items"][0]["id"] = "Bad_ID!"
        cases.append(bad_id)
        too_many = copy.deepcopy(base)
        too_many["items"] = too_many["items"] * 6  # 120 > 100
        cases.append(too_many)
        bad_phase = copy.deepcopy(base)
        bad_phase["items"][0]["phase"] = ["preflight"]
        cases.append(bad_phase)
        for case in cases:
            result = validate_v1_launch_checklist(case)
            self.assertFalse(result["ok"], repr(case)[:120])
            self.assertTrue(result["problems"])
            self.assertLessEqual(len(result["problems"]), 100)
        self.assertTrue(
            validate_v1_launch_checklist(base)["ok"])

    def test_render_escapes_injection(self):
        checklist = build_v1_launch_checklist()
        checklist["items"][0]["title"] = (
            "正常\n- [x] 伪造完成 `code` <script>alert(1)</script>")
        checklist["items"][0]["command"] = "x`\nrm -rf /"
        rendered = render_v1_launch_checklist_markdown(checklist)
        self.assertNotIn("\n- [x] 伪造完成", rendered)
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertNotIn("x`\nrm", rendered)
        # 畸形清单渲染不抛异常
        for bad in (None, {}, {"items": "x"},
                    {"items": [None, {"id": 42}]}):
            self.assertIn("上线清单",
                          render_v1_launch_checklist_markdown(bad))


class AcceptanceProbeTests(unittest.TestCase):
    """C-M9 清单探针并入既有步（项数不变）；C-M6 未实测口径。"""

    def test_production_step_contains_drill_probe(self):
        report = run_acceptance(ROOT, isolated=True)
        self.assertEqual(len(report["steps"]), 42)
        step = next(s for s in report["steps"]
                    if s["name"].startswith("生产就绪准备"))
        self.assertEqual(step["status"], "PASS", step)
        self.assertIn("v1 清单草案探针", step["detail"])
        self.assertIn("不构成上线批准", step["detail"])
        self.assertIn("未实测生产进程状态", step["detail"])
        self.assertNotIn("生产未启动", step["detail"])


if __name__ == "__main__":
    unittest.main()
