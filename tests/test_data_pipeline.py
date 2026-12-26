"""数据管道与 ETL 测试：清洗/质量评分/质量门/端到端/定时模板。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.automation_rules import RuleEngine  # noqa: E402
from xg_platform.data_pipeline import (  # noqa: E402
    PipelineError, clean_dataset, data_pipeline_templates,
    install_data_pipeline_templates, parse_dataset_text, run_pipeline,
    transform_dataset,
)
from xg_platform.knowledge_base import KnowledgeBase  # noqa: E402

GOOD_CSV = """id,name,amount,active,day
1, 甲 ,100.5,true,2026-12-01
2,乙,200,false,2026-12-02
3,丙,300.25,yes,2026-12-03
4,丁,400,no,2026-12-04
"""

DIRTY_CSV = """id,name,amount
1,甲,100
1,甲,100
2,,N/A
3,丙,abc
,,
4,丁,999999
5,戊,101
6,己,102
7,庚,103
8,辛,104
"""


class ParseCleanTests(unittest.TestCase):
    def test_csv_parse_and_clean_types(self):
        parsed = parse_dataset_text("x.csv", GOOD_CSV)
        cleaned = clean_dataset(parsed["columns"], parsed["records"])
        self.assertEqual(cleaned["column_types"]["id"], "int")
        self.assertEqual(cleaned["column_types"]["amount"], "float")
        self.assertEqual(cleaned["column_types"]["active"], "bool")
        self.assertEqual(cleaned["column_types"]["day"], "date")
        self.assertEqual(cleaned["records"][0]["name"], "甲")
        self.assertEqual(cleaned["records"][0]["amount"], 100.5)
        self.assertIs(cleaned["records"][2]["active"], True)
        self.assertGreaterEqual(cleaned["quality"]["score"], 90)

    def test_json_records_wrapper_and_nested(self):
        parsed = parse_dataset_text(
            "x.json", json.dumps({"records": [
                {"a": 1, "b": {"x": 1}}, {"a": 2, "c": "hi"}]}))
        self.assertEqual(parsed["columns"], ["a", "b", "c"])
        cleaned = clean_dataset(parsed["columns"], parsed["records"])
        self.assertEqual(cleaned["records"][0]["b"], '{"x": 1}')
        self.assertIsNone(cleaned["records"][0]["c"])

    def test_dirty_cleaning_counts(self):
        parsed = parse_dataset_text("x.csv", DIRTY_CSV)
        cleaned = clean_dataset(parsed["columns"], parsed["records"])
        stats = cleaned["stats"]
        self.assertEqual(stats["duplicates_removed"], 1)
        self.assertGreaterEqual(stats["null_cells"], 2)
        self.assertGreaterEqual(stats["type_errors"], 1)
        self.assertGreaterEqual(stats["anomalies"], 1)
        self.assertLess(cleaned["quality"]["score"], 90)
        self.assertLess(cleaned["quality"]["completeness"], 1.0)
        self.assertLess(cleaned["quality"]["consistency"], 1.0)
        self.assertGreater(cleaned["quality"]["anomaly_rate"], 0)

    def test_schema_required_and_coerce(self):
        parsed = parse_dataset_text(
            "x.csv", "id,amount\n1,10\n,20\n3,bad\n")
        cleaned = clean_dataset(
            parsed["columns"], parsed["records"],
            schema={"id": {"type": "int", "required": True},
                    "amount": {"type": "float", "required": True}})
        self.assertEqual(cleaned["stats"]["output_rows"], 1)
        self.assertEqual(cleaned["stats"]["dropped_required_rows"], 2)
        with self.assertRaises(PipelineError):
            clean_dataset(parsed["columns"], parsed["records"],
                          schema={"nope": "int"})
        with self.assertRaises(PipelineError):
            clean_dataset(parsed["columns"], parsed["records"],
                          schema={"id": {"type": "uuid"}})

    def test_dedupe_by_keys(self):
        parsed = parse_dataset_text(
            "x.csv", "id,v\n1,a\n1,b\n2,c\n")
        cleaned = clean_dataset(parsed["columns"], parsed["records"],
                                dedupe_keys=["id"])
        self.assertEqual(
            [r["v"] for r in cleaned["records"]], ["a", "c"])
        with self.assertRaises(PipelineError):
            clean_dataset(parsed["columns"], parsed["records"],
                          dedupe_keys=["nope"])

    def test_parse_rejects_bad_input(self):
        for name, text in (("x.txt", "a"), ("x.json", "{bad"),
                           ("x.json", "[]"), ("x.csv", "")):
            with self.assertRaises(PipelineError, msg=name):
                parse_dataset_text(name, text)

    def test_transform_select_rename_sort_limit(self):
        parsed = parse_dataset_text("x.csv", GOOD_CSV)
        cleaned = clean_dataset(parsed["columns"], parsed["records"])
        out = transform_dataset(
            cleaned["columns"], cleaned["records"],
            select=["id", "amount"], rename={"amount": "金额"},
            sort_by="金额", descending=True, limit=2)
        self.assertEqual(out["columns"], ["id", "金额"])
        self.assertEqual([r["id"] for r in out["records"]], [4, 3])
        with self.assertRaises(PipelineError):
            transform_dataset(cleaned["columns"], cleaned["records"],
                              select=["nope"])
        with self.assertRaises(PipelineError):
            transform_dataset(cleaned["columns"], cleaned["records"],
                              rename={"id": "name"})


class PipelineEndToEndTests(unittest.TestCase):
    def _project(self, tmp: str, csv_text: str = GOOD_CSV):
        root = Path(tmp)
        (root / "data" / "imports").mkdir(parents=True)
        (root / "config").mkdir()
        (root / "config" / "write_policy.json").write_text(
            json.dumps({"auto_approve": {
                "enabled": True, "max_bytes": 65536,
                "rate_limit": 20, "rate_window_seconds": 3600,
                "denied_prefixes": ["config/"]}}),
            encoding="utf-8")
        (root / "data" / "imports" / "input.csv").write_text(
            csv_text, encoding="utf-8")
        return root

    def test_run_loads_knowledge_and_report_via_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp)
            result = run_pipeline(
                input_path="data/imports/input.csv", root=root,
                load_knowledge=True,
                report_path="data/reports/input_pipeline.md")
            self.assertEqual(result["status"], "completed")
            self.assertIsNotNone(result["knowledge_doc_id"])
            kb = KnowledgeBase(root / "data" / "knowledge.sqlite3")
            self.assertEqual(kb.count(), 1)
            self.assertTrue(kb.search("数据管道"))
            self.assertEqual(result["report"]["status"], "executed")
            report = (root / "data" / "reports"
                      / "input_pipeline.md").read_text(encoding="utf-8")
            self.assertIn("数据质量", report)
            self.assertIn("质量门", report)

    def test_quality_gate_rejects_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp, DIRTY_CSV)
            result = run_pipeline(
                input_path="data/imports/input.csv", root=root,
                min_quality=99, load_knowledge=True,
                report_path="data/reports/input_pipeline.md")
            self.assertEqual(result["status"], "rejected_quality")
            self.assertIsNone(result["knowledge_doc_id"])
            self.assertIsNone(result["report"])
            self.assertFalse(
                (root / "data" / "knowledge.sqlite3").exists())
            self.assertFalse(
                (root / "data" / "reports").exists())

    def test_run_rejects_escape_and_bad_report_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp)
            with self.assertRaises(PipelineError):
                run_pipeline(input_path="../outside.csv", root=root)
            with self.assertRaises(PipelineError):
                run_pipeline(
                    input_path="data/imports/input.csv", root=root,
                    report_path="src/evil.md")
            with self.assertRaises(PipelineError):
                run_pipeline(
                    input_path="data/imports/input.csv", root=root,
                    min_quality=101)


class TemplateTests(unittest.TestCase):
    def test_templates_readonly_and_install_idempotent(self):
        specs = data_pipeline_templates("data/imports/input.csv")
        self.assertEqual(len(specs), 2)
        self.assertEqual(specs[0]["action_type"], "enqueue_task")
        self.assertIn("解析", specs[0]["params"]["payload"])
        with tempfile.TemporaryDirectory() as tmp:
            engine = RuleEngine(Path(tmp) / "agent_state.sqlite3",
                                root=Path(tmp), data_dir=Path(tmp))
            first = install_data_pipeline_templates(engine)
            self.assertEqual(len(first["added"]), 2)
            second = install_data_pipeline_templates(engine)
            self.assertEqual(len(second["added"]), 0)
            self.assertEqual(len(second["skipped"]), 2)
            self.assertEqual(len(engine.list_rules()), 2)
        with self.assertRaises(PipelineError):
            data_pipeline_templates("../evil.csv")
        with self.assertRaises(PipelineError):
            data_pipeline_templates("x.csv", daily_at="25:99")


class CliTests(unittest.TestCase):
    def _run_cli(self, root: Path, *args: str):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "data_pipeline.py"),
             "--root", str(root), *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)

    def test_cli_quality_run_templates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "imports").mkdir(parents=True)
            (root / "config").mkdir()
            (root / "config" / "write_policy.json").write_text(
                json.dumps({"auto_approve": {"enabled": True}}), encoding="utf-8")
            (root / "data" / "imports" / "input.csv").write_text(
                GOOD_CSV, encoding="utf-8")
            quality = self._run_cli(
                root, "quality", "data/imports/input.csv")
            self.assertEqual(quality.returncode, 0, quality.stderr)
            self.assertIn("质量分", quality.stdout)
            run = self._run_cli(
                root, "run", "data/imports/input.csv",
                "--load-knowledge", "--report", "--json")
            self.assertEqual(run.returncode, 0, run.stderr)
            payload = json.loads(run.stdout)
            self.assertEqual(payload["status"], "completed")
            self.assertIsNotNone(payload["knowledge_doc_id"])
            (root / "data" / "imports" / "dirty.csv").write_text(
                DIRTY_CSV, encoding="utf-8")
            rejected = self._run_cli(
                root, "run", "data/imports/dirty.csv",
                "--min-quality", "95")
            self.assertEqual(rejected.returncode, 2)
            templates = self._run_cli(root, "templates", "--install")
            self.assertEqual(templates.returncode, 0, templates.stderr)
            self.assertIn("新增 2", templates.stdout)
            again = self._run_cli(root, "templates", "--install")
            self.assertIn("跳过 2", again.stdout)


if __name__ == "__main__":
    unittest.main()
