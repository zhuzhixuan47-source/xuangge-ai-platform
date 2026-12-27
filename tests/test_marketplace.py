"""v0.8 市场深化：版本/更新检查、依赖求解与矩阵、使用统计与推荐。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.marketplace import (  # noqa: E402
    Candidate, DependencyRequirement, MarketplaceError,
    VersionConstraint, check_updates, collect_inventory, collect_usage,
    compatibility_matrix, load_manifest, parse_manifest,
    parse_requirement, recommend, resolve_dependencies, update_kind)


def _inventory():
    return [
        {"kind": "skill", "name": "weekly_report", "title": "周报生成",
         "version": "1.0.0", "category": "文档处理", "rating": 4.6,
         "enabled": False, "risk_level": "elevated",
         "dependencies": [], "description": "生成周报要点"},
        {"kind": "skill", "name": "document_summary",
         "title": "文档摘要", "version": "1.0.0",
         "category": "文档处理", "rating": 4.5, "enabled": True,
         "risk_level": "elevated", "dependencies": [],
         "description": "文档摘要"},
        {"kind": "plugin", "name": "text_tools", "title": "文本处理",
         "version": "1.0.0", "category": "文本处理", "rating": 4.6,
         "enabled": True, "risk_level": "standard",
         "dependencies": [], "description": "字数统计"},
        {"kind": "plugin", "name": "text_analysis",
         "title": "文本分析增强", "version": "1.0.0",
         "category": "文本分析", "rating": 4.4, "enabled": False,
         "risk_level": "standard",
         "dependencies": [{"name": "text_tools",
                           "min_version": "1.0.0",
                           "max_version_exclusive": ""}],
         "description": "情感分析"},
    ]


def _manifest(packages):
    return parse_manifest({"manifest_version": 1, "packages": packages})


class VersionTests(unittest.TestCase):
    def test_update_kind_classification(self):
        self.assertEqual(update_kind("1.0.0", "1.0.0"), "none")
        self.assertEqual(update_kind("1.0.0", "1.0.1"), "patch")
        self.assertEqual(update_kind("1.0.0", "1.1.0"), "minor")
        self.assertEqual(update_kind("1.9.9", "2.0.0"), "major")
        self.assertEqual(update_kind("2.0.0", "1.9.9"), "downgrade")
        with self.assertRaises(MarketplaceError):
            update_kind("1.0", "1.0.1")

    def test_constraint_and_requirement_parsing(self):
        constraint = VersionConstraint("1.0.0", "2.0.0")
        self.assertTrue(constraint.satisfied_by("1.9.9"))
        self.assertFalse(constraint.satisfied_by("2.0.0"))
        self.assertFalse(constraint.satisfied_by("0.9.9"))
        req = parse_requirement("text_tools>=1.0.0,<2.0.0")
        self.assertEqual(req.name, "text_tools")
        self.assertEqual(req.constraint.max_version_exclusive, "2.0.0")
        for bad in ("text_tools==1.0.0", "Text>=1.0.0",
                    "text_tools>=2.0.0,<1.0.0", "text_tools>=1.0",
                    "text_tools>=1.0.0,>=1.1.0", ""):
            with self.assertRaises(MarketplaceError, msg=bad):
                parse_requirement(bad)
        with self.assertRaises(MarketplaceError):
            VersionConstraint("2.0.0", "2.0.0")

    def test_manifest_strict_validation(self):
        good = _manifest([{"kind": "plugin", "name": "text_tools",
                           "version": "1.1.0"}])
        self.assertEqual(good[0].version, "1.1.0")
        bad_manifests = [
            {"manifest_version": 2, "packages": []},
            {"manifest_version": 1, "packages": [], "extra": 1},
            {"manifest_version": 1, "packages": [
                {"kind": "plugin", "name": "text_tools",
                 "version": "1.1.0", "url": "https://example.invalid"}]},
            {"manifest_version": 1, "packages": [
                {"kind": "plugin", "name": "text_tools",
                 "version": "1.1.0"},
                {"kind": "plugin", "name": "text_tools",
                 "version": "1.1.0"}]},
            {"manifest_version": 1, "packages": [
                {"kind": "plugin", "name": "text_tools",
                 "version": "1.1.0",
                 "dependencies": [{"name": "text_tools"}]}]},
            {"manifest_version": 1, "packages": [
                {"kind": "other", "name": "text_tools",
                 "version": "1.1.0"}]},
        ]
        for data in bad_manifests:
            with self.assertRaises(MarketplaceError, msg=str(data)):
                parse_manifest(data)

    def test_load_manifest_rejects_bad_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "updates.json"
            path.write_text("{bad", encoding="utf-8")
            with self.assertRaises(MarketplaceError):
                load_manifest(path)
            with self.assertRaises(MarketplaceError):
                load_manifest(Path(tmp) / "missing.json")


class UpdateCheckTests(unittest.TestCase):
    def test_check_updates_statuses(self):
        packages = _manifest([
            {"kind": "skill", "name": "weekly_report",
             "version": "2.0.0", "notes": "大版本"},
            {"kind": "plugin", "name": "text_tools",
             "version": "1.1.0"},
            {"kind": "plugin", "name": "text_analysis",
             "version": "1.1.0",
             "dependencies": [{"name": "text_tools",
                               "min_version": "1.1.0",
                               "max_version_exclusive": "2.0.0"}]},
            {"kind": "plugin", "name": "math_tools",
             "version": "1.0.0",
             "platform": {"min_version": "99.0.0"}},
        ])
        result = check_updates(_inventory(), packages,
                               platform_version="0.7.0")
        by_name = {row["name"]: row for row in result["packages"]}
        self.assertEqual(by_name["weekly_report"]["status"],
                         "update_available")
        self.assertTrue(by_name["weekly_report"]["breaking"])
        self.assertEqual(by_name["text_analysis"]["status"],
                         "update_available")
        self.assertEqual(
            by_name["text_analysis"]["dependency_plan"]["text_tools"],
            "1.1.0")
        self.assertEqual(by_name["document_summary"]["status"],
                         "not_in_manifest")
        self.assertFalse(result["auto_update"])
        self.assertEqual(result["new_packages"][0]["name"],
                         "math_tools")
        self.assertFalse(
            result["new_packages"][0]["platform_compatible"])

    def test_check_updates_conflict_and_platform(self):
        packages = _manifest([
            {"kind": "plugin", "name": "text_analysis",
             "version": "1.1.0",
             "dependencies": [{"name": "text_tools",
                               "min_version": "3.0.0"}]},
            {"kind": "skill", "name": "weekly_report",
             "version": "1.1.0",
             "platform": {"min_version": "99.0.0"}},
        ])
        result = check_updates(_inventory(), packages,
                               platform_version="0.7.0")
        by_name = {row["name"]: row for row in result["packages"]}
        self.assertEqual(by_name["text_analysis"]["status"],
                         "dependency_conflict")
        self.assertTrue(by_name["text_analysis"]["conflicts"])
        self.assertEqual(by_name["weekly_report"]["status"],
                         "incompatible_platform")
        self.assertEqual(result["summary"]["conflict"], 1)
        self.assertEqual(result["summary"]["incompatible"], 1)


class ResolveTests(unittest.TestCase):
    def test_resolve_picks_highest_feasible_with_backtracking(self):
        # app 2.0.0 要求 lib>=2，但顶层约束 lib<2 -> 回溯选 app 1.0.0。
        available = {
            "app_tool": [
                Candidate("app_tool", "2.0.0", (DependencyRequirement(
                    "lib_tool", VersionConstraint("2.0.0")),)),
                Candidate("app_tool", "1.0.0", (DependencyRequirement(
                    "lib_tool", VersionConstraint("1.0.0", "2.0.0")),)),
            ],
            "lib_tool": [Candidate("lib_tool", "2.0.0"),
                         Candidate("lib_tool", "1.5.0")],
        }
        result = resolve_dependencies(
            [parse_requirement("app_tool"),
             parse_requirement("lib_tool<2.0.0")], available)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["selected"],
                         {"app_tool": "1.0.0", "lib_tool": "1.5.0"})
        self.assertEqual(result["install_order"],
                         ["lib_tool", "app_tool"])

    def test_resolve_conflicts_missing_and_cycle(self):
        conflict = resolve_dependencies(
            [parse_requirement("lib_tool>=2.0.0"),
             parse_requirement("lib_tool<2.0.0")],
            {"lib_tool": [Candidate("lib_tool", "1.0.0"),
                          Candidate("lib_tool", "2.0.0")]})
        self.assertEqual(conflict["status"], "conflict")
        self.assertTrue(conflict["conflicts"])
        missing = resolve_dependencies(
            [parse_requirement("ghost_tool")], {})
        self.assertEqual(missing["status"], "conflict")
        cycle = resolve_dependencies(
            [parse_requirement("aaa_tool")],
            {"aaa_tool": [Candidate("aaa_tool", "1.0.0", (
                DependencyRequirement("bbb_tool"),))],
             "bbb_tool": [Candidate("bbb_tool", "1.0.0", (
                 DependencyRequirement("aaa_tool"),))]})
        self.assertEqual(cycle["status"], "conflict")

    def test_compatibility_matrix_cells(self):
        inventory = _inventory()
        inventory[3]["dependencies"] = [{
            "name": "text_tools", "min_version": "2.0.0",
            "max_version_exclusive": ""}]
        result = compatibility_matrix(
            inventory, _manifest([
                {"kind": "plugin", "name": "text_tools",
                 "version": "1.1.0",
                 "platform": {"min_version": "99.0.0"}}]),
            platform_version="0.7.0")
        self.assertFalse(result["compatible"])
        self.assertEqual(result["dependency_cells"][0]["status"],
                         "too_old")
        self.assertEqual(result["platform_cells"][0]["status"],
                         "incompatible")
        self.assertEqual(result["incompatible_count"], 2)
        ok = compatibility_matrix(_inventory())
        self.assertTrue(ok["compatible"])


class UsageRecommendTests(unittest.TestCase):
    def _seed_usage(self, data_dir: Path):
        (data_dir / "plugin_usage.json").write_text(json.dumps({
            "days": {
                "2026-12-25": {"text_tools": {
                    "calls": 10, "output_chars": 100, "failures": 1,
                    "tools": {"text.word_count": 10}}},
                "2026-12-26": {"text_tools": {
                    "calls": 5, "output_chars": 50, "failures": 0,
                    "tools": {}}},
            }}), encoding="utf-8")
        with closing(sqlite3.connect(
                data_dir / "agent_state.sqlite3")) as conn:
            conn.execute(
                "CREATE TABLE agent_tasks "
                "(tool_id TEXT, status TEXT)")
            conn.executemany(
                "INSERT INTO agent_tasks VALUES (?, ?)",
                [("skill:document_summary", "failed"),
                 ("skill:document_summary", "failed"),
                 ("skill:document_summary", "completed"),
                 ("project.list_directory", "completed")])
            conn.commit()

    def test_collect_usage_aggregates(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._seed_usage(data_dir)
            usage = collect_usage(data_dir=data_dir)
            self.assertEqual(usage["plugins"]["text_tools"]["calls"],
                             15)
            self.assertEqual(
                usage["plugins"]["text_tools"]["active_days"], 2)
            skill = usage["skills"]["document_summary"]
            self.assertEqual(skill["runs"], 3)
            self.assertTrue(skill["needs_optimization"])
            self.assertEqual(usage["errors"],
                             {"plugins": None, "skills": None})

    def test_collect_usage_degrades_on_corrupt_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "plugin_usage.json").write_text(
                "{bad", encoding="utf-8")
            (data_dir / "agent_state.sqlite3").write_bytes(b"not a db")
            usage = collect_usage(data_dir=data_dir)
            self.assertEqual(usage["plugins"], {})
            self.assertEqual(usage["skills"], {})
            self.assertIsNotNone(usage["errors"]["plugins"])
            self.assertIsNotNone(usage["errors"]["skills"])

    def test_recommend_scoring_and_reasons(self):
        usage = {
            "plugins": {"text_tools": {"calls": 15}},
            "skills": {"document_summary": {
                "runs": 3, "needs_optimization": True}},
        }
        updates = {"packages": [{
            "kind": "skill", "name": "weekly_report",
            "status": "update_available"}]}
        result = recommend(_inventory(), usage, updates=updates)
        names = [row["name"] for row in result["recommendations"]]
        # weekly_report：同类替代+未启用+有更新，应排第一。
        self.assertEqual(names[0], "weekly_report")
        top = result["recommendations"][0]
        self.assertIn("同类技能成功率偏低，可作替代", top["reasons"])
        self.assertFalse(result["auto_enable"])
        queried = recommend(_inventory(), usage, query="情感")
        self.assertEqual(
            [row["name"] for row in queried["recommendations"]],
            ["text_analysis"])
        with self.assertRaises(MarketplaceError):
            recommend(_inventory(), usage, limit=0)

    def test_real_inventory_twelve_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = collect_inventory(data_dir=Path(tmp))
            self.assertEqual(len(result["packages"]), 12)
            self.assertEqual(result["errors"], [])


class CliTests(unittest.TestCase):
    def _run(self, *args, data_dir):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "marketplace.py"),
             "--data-dir", str(data_dir), *args],
            capture_output=True, text=True, encoding="utf-8",
            timeout=60)

    def test_cli_flows(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            manifest = data_dir / "updates.json"
            manifest.write_text(json.dumps({
                "manifest_version": 1,
                "packages": [{"kind": "plugin", "name": "text_tools",
                              "version": "1.1.0"}]}),
                encoding="utf-8")
            proc = self._run("inventory", data_dir=data_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("已装包 12 个", proc.stdout)
            proc = self._run("check-updates", "--manifest",
                             str(manifest), data_dir=data_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("update_available", proc.stdout)
            proc = self._run("--json", "resolve",
                             "text_analysis>=1.0.0,<2.0.0",
                             data_dir=data_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "resolved")
            proc = self._run("resolve", "text_tools>=9.0.0",
                             data_dir=data_dir)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("依赖冲突", proc.stdout)
            proc = self._run("recommend", "--query", "周报",
                             data_dir=data_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("weekly_report", proc.stdout)
            bad = data_dir / "bad.json"
            bad.write_text(json.dumps({
                "manifest_version": 1,
                "packages": [{"kind": "plugin", "name": "text_tools",
                              "version": "1.1.0",
                              "url": "https://example.invalid"}]}),
                encoding="utf-8")
            proc = self._run("check-updates", "--manifest", str(bad),
                             data_dir=data_dir)
            self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
