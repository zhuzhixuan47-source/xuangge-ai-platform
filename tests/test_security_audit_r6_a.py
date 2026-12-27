"""安全审计 R6 A路（marketplace）回归：M1-M10 修复覆盖。"""
from __future__ import annotations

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

from xg_platform import marketplace  # noqa: E402
from xg_platform.marketplace import (  # noqa: E402
    Candidate, DependencyRequirement, MarketplaceError,
    VersionConstraint, check_updates, collect_usage,
    compatibility_matrix, load_manifest, parse_manifest,
    parse_requirement, parse_version, recommend,
    resolve_dependencies, update_kind)
from xg_platform.plugins import PluginError, parse_plugin  # noqa: E402


def _row(kind, name, version="1.0.0", *, enabled=True, deps=None,
         rating=4.0, category="通用", risk="standard", title=None):
    return {"kind": kind, "name": name, "title": title or name,
            "version": version, "category": category,
            "rating": rating, "enabled": enabled,
            "risk_level": risk, "dependencies": deps or [],
            "description": f"{name} 描述"}


def _dep(name, min_version="", max_version="", kind="plugin"):
    return {"kind": kind, "name": name, "min_version": min_version,
            "max_version_exclusive": max_version}


def _manifest(packages, **extra):
    return parse_manifest(
        {"manifest_version": 1, "packages": packages, **extra})


def _run_cli(*args, data_dir):
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / "marketplace.py"),
         "--data-dir", str(data_dir), *args],
        capture_output=True, text=True, encoding="utf-8", timeout=60)


class M1CrossKindTests(unittest.TestCase):
    def test_same_name_skill_plugin_not_merged(self):
        inventory = [
            _row("skill", "shared_tool"),
            _row("plugin", "shared_tool"),
            _row("plugin", "app_tool",
                 deps=[_dep("shared_tool", "2.0.0")]),
        ]
        packages = _manifest([
            {"kind": "skill", "name": "shared_tool",
             "version": "9.0.0"},
            {"kind": "plugin", "name": "shared_tool",
             "version": "2.0.0"},
            {"kind": "plugin", "name": "app_tool",
             "version": "1.1.0",
             "dependencies": [{"name": "shared_tool",
                               "min_version": "2.0.0"}]},
        ])
        result = check_updates(inventory, packages,
                               platform_version="0.7.0")
        by_key = {(r["kind"], r["name"]): r
                  for r in result["packages"]}
        # 插件依赖默认 plugin：选 plugin shared 2.0.0，
        # 不被同名 skill 9.0.0 合并冒充。
        app = by_key[("plugin", "app_tool")]
        self.assertEqual(app["status"], "update_available")
        self.assertEqual(app["dependency_plan"]["shared_tool"],
                         "2.0.0")
        self.assertEqual(
            by_key[("skill", "shared_tool")]["target_version"],
            "9.0.0")

    def test_dependency_platform_constraint_filters_candidate(self):
        inventory = [_row("plugin", "app_tool"),
                     _row("plugin", "lib_tool")]
        packages = _manifest([
            {"kind": "plugin", "name": "app_tool", "version": "1.1.0",
             "dependencies": [{"name": "lib_tool",
                               "min_version": "1.0.0"}]},
            {"kind": "plugin", "name": "lib_tool", "version": "2.0.0",
             "platform": {"min_version": "99.0.0"}},
            {"kind": "plugin", "name": "lib_tool", "version": "1.5.0"},
        ])
        result = check_updates(inventory, packages,
                               platform_version="0.7.0")
        app = next(r for r in result["packages"]
                   if r["name"] == "app_tool")
        # 依赖候选 2.0.0 平台不兼容，求解须过滤选 1.5.0。
        self.assertEqual(app["dependency_plan"]["lib_tool"], "1.5.0")
        # 直接求解同口径：Candidate 带 platform 并过滤。
        plan = resolve_dependencies(
            [parse_requirement("plugin:lib_tool")],
            {("plugin", "lib_tool"): [
                Candidate("lib_tool", "2.0.0",
                          platform=VersionConstraint("99.0.0")),
                Candidate("lib_tool", "1.5.0")]},
            platform_version="0.7.0")
        self.assertEqual(plan["selected"], {"lib_tool": "1.5.0"})
        only_bad = resolve_dependencies(
            [parse_requirement("plugin:lib_tool")],
            {("plugin", "lib_tool"): [
                Candidate("lib_tool", "2.0.0",
                          platform=VersionConstraint("99.0.0"))]},
            platform_version="0.7.0")
        self.assertEqual(only_bad["status"], "conflict")
        self.assertIn("平台不兼容", only_bad["conflicts"][0])

    def test_dependency_downgrade_marked_breaking(self):
        inventory = [_row("plugin", "app_tool"),
                     _row("plugin", "lib_tool", "2.0.0")]
        packages = _manifest([
            {"kind": "plugin", "name": "app_tool", "version": "1.1.0",
             "dependencies": [{"name": "lib_tool",
                               "max_version_exclusive": "2.0.0"}]},
            {"kind": "plugin", "name": "lib_tool", "version": "1.5.0"},
        ])
        result = check_updates(inventory, packages,
                               platform_version="0.7.0")
        app = next(r for r in result["packages"]
                   if r["name"] == "app_tool")
        self.assertEqual(app["status"], "update_available")
        self.assertEqual(app["update_kind"], "minor")
        self.assertTrue(app["breaking"])  # 降级计 breaking
        self.assertEqual(len(app["downgrades"]), 1)
        down = app["downgrades"][0]
        self.assertEqual(
            (down["name"], down["installed_version"],
             down["planned_version"], down["change"]),
            ("lib_tool", "2.0.0", "1.5.0", "downgrade"))
        self.assertEqual(result["summary"]["downgrade"], 1)

    def test_matrix_same_name_and_ambiguous_root(self):
        inventory = [
            _row("skill", "shared_tool", "5.0.0"),
            _row("plugin", "app_tool",
                 deps=[_dep("shared_tool", "2.0.0")]),
        ]
        matrix = compatibility_matrix(inventory)
        # 只有同名 skill 已装，插件依赖仍判 missing。
        self.assertEqual(matrix["dependency_cells"][0]["status"],
                         "missing")
        self.assertEqual(
            matrix["dependency_cells"][0]["depends_on_package"],
            "plugin:shared_tool")
        pool = {("skill", "shared_tool"): [
                    Candidate("shared_tool", "5.0.0", kind="skill")],
                ("plugin", "shared_tool"): [
                    Candidate("shared_tool", "2.0.0")]}
        ambiguous = resolve_dependencies(
            [parse_requirement("shared_tool")], pool)
        self.assertEqual(ambiguous["status"], "conflict")
        self.assertIn("指定类别", ambiguous["conflicts"][0])
        picked = resolve_dependencies(
            [parse_requirement("skill:shared_tool")], pool)
        self.assertEqual(picked["selected"],
                         {"shared_tool": "5.0.0"})

    def test_explicit_skill_dependency_kind(self):
        inventory = [_row("plugin", "app_tool"),
                     _row("plugin", "shared_tool"),
                     _row("skill", "shared_tool")]
        packages = _manifest([
            {"kind": "plugin", "name": "app_tool", "version": "1.1.0",
             "dependencies": [{"kind": "skill",
                               "name": "shared_tool",
                               "min_version": "2.0.0"}]},
            {"kind": "skill", "name": "shared_tool",
             "version": "2.0.0"},
        ])
        result = check_updates(inventory, packages,
                               platform_version="0.7.0")
        app = next(r for r in result["packages"]
                   if r["name"] == "app_tool")
        self.assertIn(
            {"kind": "skill", "name": "shared_tool",
             "version": "2.0.0"},
            app["dependency_plan_packages"])


class M2ManifestReadTests(unittest.TestCase):
    def _write_manifest(self, path: Path):
        path.write_text(json.dumps(
            {"manifest_version": 1, "packages": []}),
            encoding="utf-8")

    def test_symlink_fifo_dir_missing_oversized_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "real.json"
            self._write_manifest(real)
            link = base / "link.json"
            try:
                link.symlink_to(real)
            except OSError:
                link = None
            if link is not None:
                with self.assertRaises(MarketplaceError):
                    load_manifest(link)
            if hasattr(os, "mkfifo"):
                fifo = base / "fifo.json"
                os.mkfifo(fifo)
                with self.assertRaises(MarketplaceError):
                    load_manifest(fifo)  # 不挂死
            with self.assertRaises(MarketplaceError):
                load_manifest(base)  # 目录
            with self.assertRaises(MarketplaceError):
                load_manifest(base / "missing.json")
            big = base / "big.json"
            big.write_bytes(b" " * (marketplace.MAX_MANIFEST_BYTES
                                    + 1))
            with self.assertRaises(MarketplaceError):
                load_manifest(big)

    def test_race_swap_symlink_delete_grow_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "target.json"
            self._write_manifest(target)
            real_open = os.open

            def swap_to_symlink(path, flags, *a, **kw):
                Path(path).unlink()
                try:
                    Path(path).symlink_to(target)
                except OSError:
                    self.skipTest("symlink not permitted")
                return real_open(path, flags, *a, **kw)

            victim = base / "victim.json"
            self._write_manifest(victim)
            with mock.patch.object(marketplace.os, "open",
                                   side_effect=swap_to_symlink):
                with self.assertRaises(MarketplaceError):
                    load_manifest(victim)

            def delete_first(path, flags, *a, **kw):
                Path(path).unlink()
                return real_open(path, flags, *a, **kw)

            victim2 = base / "victim2.json"
            self._write_manifest(victim2)
            with mock.patch.object(marketplace.os, "open",
                                   side_effect=delete_first):
                with self.assertRaises(MarketplaceError):
                    load_manifest(victim2)

            def grow_first(path, flags, *a, **kw):
                Path(path).write_bytes(
                    b" " * (marketplace.MAX_MANIFEST_BYTES + 1))
                return real_open(path, flags, *a, **kw)

            victim3 = base / "victim3.json"
            self._write_manifest(victim3)
            with mock.patch.object(marketplace.os, "open",
                                   side_effect=grow_first):
                with self.assertRaises(MarketplaceError):
                    load_manifest(victim3)


class M3UsageSqliteTests(unittest.TestCase):
    def _make_db(self, data_dir: Path, ddl: str, rows=()):
        with closing(sqlite3.connect(
                data_dir / "agent_state.sqlite3")) as conn:
            conn.execute(ddl)
            conn.executemany(
                "INSERT INTO agent_tasks VALUES (?, ?)", rows) \
                if rows else None
            conn.commit()

    def test_view_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with closing(sqlite3.connect(
                    data_dir / "agent_state.sqlite3")) as conn:
                conn.execute(
                    "CREATE TABLE real_tasks "
                    "(tool_id TEXT, status TEXT)")
                conn.execute(
                    "INSERT INTO real_tasks VALUES "
                    "('skill:weekly_report', 'completed')")
                conn.execute(
                    "CREATE VIEW agent_tasks AS "
                    "SELECT * FROM real_tasks")
                conn.commit()
            usage = collect_usage(data_dir=data_dir)
            self.assertEqual(usage["skills"], {})
            self.assertIn("not a table", usage["errors"]["skills"])

    def test_symlink_and_oversized_db_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            real = data_dir / "real.sqlite3"
            with closing(sqlite3.connect(real)) as conn:
                conn.execute(
                    "CREATE TABLE agent_tasks "
                    "(tool_id TEXT, status TEXT)")
                conn.commit()
            try:
                (data_dir / "agent_state.sqlite3").symlink_to(real)
            except OSError:
                self.skipTest("symlink not permitted")
            usage = collect_usage(data_dir=data_dir)
            self.assertEqual(usage["skills"], {})
            self.assertIsNotNone(usage["errors"]["skills"])
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._make_db(
                data_dir,
                "CREATE TABLE agent_tasks "
                "(tool_id TEXT, status TEXT)",
                [("skill:weekly_report", "completed")])
            with mock.patch.object(marketplace,
                                   "MAX_USAGE_DB_BYTES", 10):
                usage = collect_usage(data_dir=data_dir)
            self.assertEqual(usage["skills"], {})
            self.assertIn("too large", usage["errors"]["skills"])

    def test_progress_budget_aborts(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._make_db(
                data_dir,
                "CREATE TABLE agent_tasks "
                "(tool_id TEXT, status TEXT)",
                [("skill:weekly_report", "completed")] * 5000)
            with mock.patch.object(
                    marketplace, "USAGE_DB_PROGRESS_INTERVAL", 1), \
                    mock.patch.object(
                        marketplace,
                        "USAGE_DB_MAX_PROGRESS_CALLBACKS", 5):
                usage = collect_usage(data_dir=data_dir)
            self.assertEqual(usage["skills"], {})
            self.assertIsNotNone(usage["errors"]["skills"])


def _valid_plugin(**overrides):
    data = {
        "name": "test_plugin", "title": "测试插件",
        "version": "1.0.0", "description": "只读测试插件",
        "capabilities": ["text.process"],
        "tools": [{
            "tool_id": "text.count", "description": "字数统计",
            "capability": "text.process", "risk": "read_only",
            "handler": "text.word_count",
            "input_schema": {"text": "string"}}],
        "category": "文本处理", "rating": 4.0,
    }
    data.update(overrides)
    return data


class M4TerminalInjectionTests(unittest.TestCase):
    BAD = ["\x1b[31m红", "标题\x7f", "标题\x85", "标题\u202e转",
           "标题\u2066", "a\tb", "a\nb"]

    def test_plugin_text_fields_reject_control_bidi(self):
        parse_plugin(_valid_plugin())  # 基线合法
        for bad in self.BAD:
            for field in ("title", "description", "category"):
                with self.assertRaises(PluginError,
                                       msg=f"{field}={bad!r}"):
                    parse_plugin(_valid_plugin(**{field: bad}))
            tool = dict(_valid_plugin()["tools"][0],
                        description=bad)
            with self.assertRaises(PluginError, msg=f"tool {bad!r}"):
                parse_plugin(_valid_plugin(tools=[tool]))

    def test_manifest_notes_generated_at_reject(self):
        for bad in self.BAD:
            with self.assertRaises(MarketplaceError, msg=repr(bad)):
                _manifest([{"kind": "plugin", "name": "text_tools",
                            "version": "1.0.0", "notes": bad}])
            with self.assertRaises(MarketplaceError, msg=repr(bad)):
                _manifest([], generated_at=bad)

    def test_plugin_usage_bad_names_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "plugin_usage.json").write_text(json.dumps({
                "days": {"2026-12-26": {
                    "text_tools": {"calls": 3, "failures": 0},
                    "bad\x1b[31mname": {"calls": 99},
                    "UPPER_CASE": {"calls": 99},
                    "x": {"calls": 99},
                }}}), encoding="utf-8")
            usage = collect_usage(data_dir=data_dir)
            self.assertEqual(list(usage["plugins"]), ["text_tools"])
            self.assertEqual(usage["dropped_plugin_names"], 3)

    def test_cli_escapes_external_strings(self):
        spec = importlib.util.spec_from_file_location(
            "marketplace_cli", ROOT / "tools" / "marketplace.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        escaped = module._safe_text("\x1b[31m\u202e\x85\x7f")
        self.assertNotIn("\x1b", escaped)
        self.assertNotIn("\u202e", escaped)
        self.assertIn("\\u001b", escaped)
        self.assertIn("\\u202e", escaped)
        # ESC 不能作 Windows 文件名，改用可作文件名的 bidi 控制符
        bad_char = "\u202e" if os.name == "nt" else "\x1b"
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            manifest = data_dir / f"bad{bad_char}name.json"
            manifest.write_text(json.dumps(
                {"manifest_version": 1, "packages": []}),
                encoding="utf-8")
            proc = _run_cli("check-updates", "--manifest",
                            str(manifest), data_dir=data_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn(bad_char, proc.stdout)
            self.assertIn(f"\\u{ord(bad_char):04x}", proc.stdout)


class M5DegradationTests(unittest.TestCase):
    def test_check_updates_carries_errors_unknown_new(self):
        result = check_updates(
            [_row("plugin", "text_tools")],
            _manifest([{"kind": "plugin", "name": "math_tools",
                        "version": "1.0.0"}]),
            inventory_errors=["skills: boom"],
            usage_errors=["plugins: bad"])
        self.assertEqual(result["inventory_errors"],
                         ["skills: boom"])
        self.assertEqual(result["usage_errors"], ["plugins: bad"])
        self.assertTrue(result["new_packages_unknown"])
        self.assertEqual(
            result["new_packages"][0]["installed_status"],
            "unknown_inventory_degraded")

    def test_matrix_resolve_recommend_carry_errors(self):
        inventory = [_row("plugin", "app_tool",
                          deps=[_dep("lib_tool", "1.0.0")])]
        matrix = compatibility_matrix(
            inventory, inventory_errors=["skills: boom"],
            usage_errors={"plugins": "bad"})
        self.assertEqual(matrix["dependency_cells"][0]["status"],
                         "unknown")
        self.assertEqual(matrix["unknown_count"], 1)
        self.assertFalse(matrix["compatible"])
        self.assertEqual(matrix["usage_errors"], ["plugins: bad"])
        plan = resolve_dependencies(
            [parse_requirement("plugin:ghost_tool")], {},
            inventory_errors=["skills: boom"],
            usage_errors=["skills: bad"])
        self.assertEqual(plan["inventory_errors"], ["skills: boom"])
        self.assertIn("降级", plan["conflicts"][0])
        rec = recommend(
            inventory,
            {"plugins": {}, "skills": {},
             "errors": {"plugins": "bad", "skills": None}},
            inventory_errors=["skills: boom"])
        self.assertEqual(rec["inventory_errors"], ["skills: boom"])
        self.assertEqual(rec["usage_errors"], ["plugins: bad"])

    def test_cli_prints_degradation_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "plugin_usage.json").write_text(
                "{bad", encoding="utf-8")
            skills_dir = data_dir / "skills"
            skills_dir.mkdir()
            (skills_dir / "broken.json").write_text(
                "{bad", encoding="utf-8")
            manifest = data_dir / "updates.json"
            manifest.write_text(json.dumps({
                "manifest_version": 1,
                "packages": [{"kind": "plugin",
                              "name": "brand_new_tool",
                              "version": "1.0.0"}]}),
                encoding="utf-8")
            proc = subprocess.run(
                [sys.executable,
                 str(ROOT / "tools" / "marketplace.py"),
                 "--data-dir", str(data_dir),
                 "--skills-dir", str(skills_dir),
                 "check-updates", "--manifest", str(manifest)],
                capture_output=True, text=True, encoding="utf-8",
                timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("数据源降级（已装清单）", proc.stdout)
            self.assertIn("数据源降级（使用统计）", proc.stdout)
            self.assertIn("未装状态未知", proc.stdout)


class M6BudgetTests(unittest.TestCase):
    def test_resolve_budget_degrades_not_raises(self):
        pool = {
            ("plugin", "aaa_tool"): [Candidate(
                "aaa_tool", "1.0.0",
                (DependencyRequirement("bbb_tool"),))],
            ("plugin", "bbb_tool"): [Candidate(
                "bbb_tool", "1.0.0",
                (DependencyRequirement("ccc_tool"),))],
            ("plugin", "ccc_tool"): [Candidate("ccc_tool", "1.0.0")],
        }
        plan = resolve_dependencies(
            [parse_requirement("plugin:aaa_tool")], pool,
            node_budget=1)
        self.assertEqual(plan["status"], "conflict")
        self.assertTrue(plan["budget_exceeded"])
        self.assertIn("预算", plan["conflicts"][0])

    def test_check_updates_global_budget_and_cache(self):
        inventory = [_row("plugin", "app_tool"),
                     _row("plugin", "lib_tool"),
                     _row("plugin", "solo_tool")]
        packages = _manifest([
            {"kind": "plugin", "name": "app_tool", "version": "1.1.0",
             "dependencies": [{"name": "lib_tool",
                               "min_version": "1.0.0"}]},
            {"kind": "plugin", "name": "lib_tool",
             "version": "1.1.0"},
        ])
        with mock.patch.object(marketplace,
                               "MAX_CHECK_UPDATES_NODES", 1):
            result = check_updates(inventory, packages,
                                   platform_version="0.7.0")
        # 预算耗尽只降级相关包，整表仍出结果。
        self.assertEqual(len(result["packages"]), 3)
        self.assertGreaterEqual(
            result["summary"]["budget_exceeded"], 1)
        solo = next(r for r in result["packages"]
                    if r["name"] == "solo_tool")
        self.assertEqual(solo["status"], "not_in_manifest")
        # 缓存：同池重复 check 不再消耗求解节点。
        marketplace._RESOLVE_CACHE.clear()
        first = check_updates(inventory, packages,
                              platform_version="0.7.0")
        second = check_updates(inventory, packages,
                               platform_version="0.7.0")
        self.assertGreater(first["resolve_nodes_used"], 0)
        self.assertEqual(second["resolve_nodes_used"], 0)
        self.assertEqual(
            [r["status"] for r in first["packages"]],
            [r["status"] for r in second["packages"]])


class M7JsonStrictTests(unittest.TestCase):
    def _load_raw(self, text: str):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "updates.json"
            path.write_text(text, encoding="utf-8")
            return load_manifest(path)

    def test_duplicate_keys_and_constants_rejected(self):
        for raw in (
                '{"manifest_version": 1, "manifest_version": 1,'
                ' "packages": []}',
                '{"manifest_version": 1, "packages": [{"kind":'
                ' "plugin", "kind": "plugin", "name": "text_tools",'
                ' "version": "1.0.0"}]}',
                '{"manifest_version": NaN, "packages": []}',
                '{"manifest_version": 1, "packages": [],'
                ' "generated_at": Infinity}',
                '{"manifest_version": 1, "packages": [],'
                ' "generated_at": -Infinity}'):
            with self.assertRaises(MarketplaceError, msg=raw):
                self._load_raw(raw)

    def test_huge_int_and_version_normalization(self):
        with self.assertRaises(MarketplaceError):
            self._load_raw(
                '{"manifest_version": 1' + "0" * 5000
                + ', "packages": []}')
        with self.assertRaises(MarketplaceError) as ctx:
            parse_version("9" * 5000 + ".0.0")
        self.assertIs(type(ctx.exception), MarketplaceError)
        self.assertEqual(update_kind("01.0.0", "1.0.0"), "none")
        with self.assertRaises(MarketplaceError):
            _manifest([
                {"kind": "plugin", "name": "text_tools",
                 "version": "1.0.0"},
                {"kind": "plugin", "name": "text_tools",
                 "version": "01.0.0"}])
        for bad_version in (True, 1.0, "1"):
            with self.assertRaises(MarketplaceError):
                parse_manifest({"manifest_version": bad_version,
                                "packages": []})

    def test_plugin_usage_strict_json_degrades(self):
        for raw in (
                '{"days": {}, "days": {}}',
                '{"days": {"2026-12-26": {"text_tools":'
                ' {"calls": 1' + "0" * 5000 + '}}}}',
                '{"days": {"2026-12-26": {"text_tools":'
                ' {"calls": NaN}}}}'):
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp)
                (data_dir / "plugin_usage.json").write_text(
                    raw, encoding="utf-8")
                usage = collect_usage(data_dir=data_dir)
                self.assertEqual(usage["plugins"], {})
                self.assertIsNotNone(usage["errors"]["plugins"])


class M8RecommendRiskTests(unittest.TestCase):
    def test_elevated_risk_label_and_no_disabled_bonus(self):
        inventory = [
            _row("skill", "risky_skill", enabled=False,
                 risk="elevated"),
            _row("plugin", "safe_plugin", enabled=False),
        ]
        result = recommend(inventory, {"plugins": {}, "skills": {}})
        by_name = {r["name"]: r
                   for r in result["recommendations"]}
        risky = by_name["risky_skill"]
        self.assertEqual(risky["risk_level"], "elevated")
        self.assertTrue(any("高风险" in reason
                            for reason in risky["reasons"]))
        self.assertIn("高风险", risky["action"])
        # 同评分同分类：elevated 未启用不加分且降权，分差 12。
        self.assertEqual(
            by_name["safe_plugin"]["score"] - risky["score"], 12.0)
        self.assertEqual(
            result["recommendations"][0]["name"], "safe_plugin")


class M9FallbackVersionTests(unittest.TestCase):
    def test_latest_incompatible_falls_back(self):
        inventory = [_row("plugin", "app_tool")]
        packages = _manifest([
            {"kind": "plugin", "name": "app_tool", "version": "2.0.0",
             "platform": {"min_version": "99.0.0"}},
            {"kind": "plugin", "name": "app_tool",
             "version": "1.5.0"},
        ])
        result = check_updates(inventory, packages,
                               platform_version="0.7.0")
        row = result["packages"][0]
        self.assertEqual(row["status"], "update_available")
        self.assertEqual(row["latest_version"], "2.0.0")
        self.assertEqual(row["target_version"], "1.5.0")
        self.assertEqual(row["fallback_from_latest"], "2.0.0")
        self.assertEqual(row["skipped_versions"][0]["reason"],
                         "incompatible_platform")
        matrix = compatibility_matrix(
            inventory, packages, platform_version="0.7.0")
        cell = matrix["platform_cells"][0]
        self.assertEqual(cell["effective_version"], "1.5.0")
        self.assertEqual(cell["fallback_from_latest"], "2.0.0")
        self.assertEqual(cell["status"], "ok")
        self.assertEqual(cell["latest_status"], "incompatible")

    def test_latest_conflict_falls_back_and_new_package(self):
        inventory = [_row("plugin", "app_tool"),
                     _row("plugin", "lib_tool")]
        packages = _manifest([
            {"kind": "plugin", "name": "app_tool", "version": "2.0.0",
             "dependencies": [{"name": "lib_tool",
                               "min_version": "9.0.0"}]},
            {"kind": "plugin", "name": "app_tool", "version": "1.5.0",
             "dependencies": [{"name": "lib_tool",
                               "min_version": "1.0.0"}]},
            {"kind": "plugin", "name": "new_tool", "version": "2.0.0",
             "platform": {"min_version": "99.0.0"}},
            {"kind": "plugin", "name": "new_tool",
             "version": "1.0.0"},
        ])
        result = check_updates(inventory, packages,
                               platform_version="0.7.0")
        app = next(r for r in result["packages"]
                   if r["name"] == "app_tool")
        self.assertEqual(app["target_version"], "1.5.0")
        self.assertEqual(app["skipped_versions"][0]["reason"],
                         "dependency_conflict")
        new = result["new_packages"][0]
        self.assertEqual(new["target_version"], "1.0.0")
        self.assertEqual(new["fallback_from_latest"], "2.0.0")
        self.assertTrue(new["platform_compatible"])

    def test_version_width_unified_with_skills_plugins(self):
        self.assertEqual(parse_version("1234567.0.0"),
                         (1234567, 0, 0))
        result = check_updates(
            [_row("plugin", "app_tool", "1234567.0.0")],
            _manifest([{"kind": "plugin", "name": "app_tool",
                        "version": "1234568.0.0"}]),
            platform_version="0.7.0")
        self.assertEqual(result["packages"][0]["status"],
                         "update_available")


class M10TrustNoticeTests(unittest.TestCase):
    def test_results_label_unverified_manifest(self):
        inventory = [_row("plugin", "text_tools")]
        packages = _manifest([])
        for result in (
                check_updates(inventory, packages),
                compatibility_matrix(inventory, packages),
                resolve_dependencies(
                    [parse_requirement("plugin:text_tools")],
                    {("plugin", "text_tools"): [
                        Candidate("text_tools", "1.0.0")]}),
                recommend(inventory, {"plugins": {}, "skills": {}})):
            self.assertEqual(result["manifest_trust"],
                             "unverified_offline_manifest")
            self.assertIn("未经签名验证", result["manifest_notice"])

    def test_cli_default_manifest_abnormal_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "marketplace_updates.json").mkdir()
            proc = _run_cli("check-updates", data_dir=data_dir)
            self.assertEqual(proc.returncode, 2, proc.stdout)
            self.assertIn("校验失败", proc.stdout)
        if hasattr(os, "mkfifo"):
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp)
                os.mkfifo(data_dir / "marketplace_updates.json")
                proc = _run_cli("check-updates", data_dir=data_dir)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertIn("校验失败", proc.stdout)

    def test_cli_trust_notice_and_sample_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            proc = _run_cli("check-updates", data_dir=data_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("已装同版本样本", proc.stdout)
            self.assertIn("非外部清单", proc.stdout)
            manifest = data_dir / "updates.json"
            manifest.write_text(json.dumps({
                "manifest_version": 1,
                "generated_at": "2026-12-26T00:00:00Z",
                "packages": []}), encoding="utf-8")
            proc = _run_cli("--json", "check-updates", "--manifest",
                            str(manifest), data_dir=data_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["manifest_trust"],
                             "unverified_offline_manifest")
            self.assertEqual(payload["manifest_generated_at"],
                             "2026-12-26T00:00:00Z")
            proc = _run_cli("check-updates", "--manifest",
                            str(manifest), data_dir=data_dir)
            self.assertIn("未经签名验证", proc.stdout)


if __name__ == "__main__":
    unittest.main()
