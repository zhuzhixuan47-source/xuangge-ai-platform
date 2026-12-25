"""Seeded fuzz: malformed inputs must fail with domain errors, never crash.

Crash = AttributeError/TypeError/KeyError/IndexError/RecursionError/
OverflowError/ZeroDivisionError/re.error escaping a public entry point.
Domain errors (ValueError subclasses incl. SkillError/PluginError/
RuleError/ReadOnlyHandlerError) and graceful degradation are acceptable.
"""
from __future__ import annotations

import json
import random
import string
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import route_task  # noqa: E402
from xg_platform.automation_rules import validate_action, validate_condition  # noqa: E402
from xg_platform.conversation import (  # noqa: E402
    ConversationContext, resolve_references)
from xg_platform.document_tools import parse_document_text  # noqa: E402
from xg_platform.plugins import load_plugins  # noqa: E402
from xg_platform.skills import load_skills  # noqa: E402

CRASH = (AttributeError, TypeError, KeyError, IndexError, RecursionError,
         OverflowError, ZeroDivisionError, MemoryError)
SEED = 20261225
ALPHABET = (string.printable + "中文路径文件报告删除抓取运行代码生成"
            "/\\.:;{}[]()<>\"'`$|&*?~#@!%\n\t\x00\x1b")


def rand_text(rng: random.Random, max_len: int = 300) -> str:
    n = rng.randrange(0, max_len)
    return "".join(rng.choice(ALPHABET) for _ in range(n))


def rand_json_value(rng: random.Random, depth: int = 0):
    choices = ["str", "int", "float", "bool", "none"]
    if depth < 4:
        choices += ["list", "dict"]
    kind = rng.choice(choices)
    if kind == "str":
        return rand_text(rng, 60)
    if kind == "int":
        return rng.choice([0, -1, 1, 10**30, rng.randrange(-10**6, 10**6)])
    if kind == "float":
        return rng.choice([0.0, -1.5, 1e308, float("nan"), float("inf")])
    if kind == "bool":
        return rng.choice([True, False])
    if kind == "none":
        return None
    if kind == "list":
        return [rand_json_value(rng, depth + 1)
                for _ in range(rng.randrange(0, 5))]
    return {rand_text(rng, 12) or "k": rand_json_value(rng, depth + 1)
            for _ in range(rng.randrange(0, 5))}


class FuzzInputsTests(unittest.TestCase):
    def test_route_task_random_text_never_crashes(self):
        rng = random.Random(SEED)
        for _ in range(600):
            text = rand_text(rng)
            try:
                routed = route_task(text)
            except ValueError:
                continue
            self.assertIsNotNone(routed)
        # pathological path-like input (ReDoS shape) stays bounded
        route_task("a/" * 1999 + "!")
        with self.assertRaises(ValueError):
            route_task("查看 " + "x" * 100000)

    def test_route_task_non_str_is_value_error(self):
        for bad in (None, 123, 1.5, ["x"], {"a": 1}, b"bytes", True):
            with self.assertRaises(ValueError):
                route_task(bad)  # type: ignore[arg-type]

    def test_manifest_loaders_random_files_never_crash(self):
        rng = random.Random(SEED + 1)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for i in range(120):
                payload = rng.choice([
                    rand_text(rng, 500),
                    json.dumps(rand_json_value(rng), ensure_ascii=False,
                               default=str),
                    "[" * rng.randrange(1, 20000),
                    "{" * rng.randrange(1, 20000),
                    json.dumps({"name": rand_text(rng, 30),
                                "steps": rand_json_value(rng)}),
                ])
                for sub, loader in (("skills", load_skills),
                                    ("plugins", load_plugins)):
                    d = base / sub
                    d.mkdir(exist_ok=True)
                    for old in d.glob("*.json"):
                        old.unlink()
                    (d / f"f{i}.json").write_text(payload, encoding="utf-8")
                    try:
                        loader(d)
                    except ValueError:
                        pass  # SkillError/PluginError are ValueErrors

    def test_rule_validation_random_params_never_crash(self):
        rng = random.Random(SEED + 2)
        events = ["task_failed", "alert_raised", "daily_at", "bogus", "",
                  None, 123]
        actions = ["enqueue_task", "generate_report", "create_backup",
                   "notify_alert", "bogus", "", None, 123]
        for _ in range(400):
            for fn, kinds in ((validate_condition, events),
                              (validate_action, actions)):
                try:
                    fn(rng.choice(kinds), rand_json_value(rng))
                except ValueError:
                    pass

    def test_conversation_from_state_random_never_crash(self):
        rng = random.Random(SEED + 3)
        keys = ["last_path", "last_goal", "last_tool", "turn_count",
                "pending_clarification", "remaining_segments", "history"]
        for _ in range(300):
            state = {k: rand_json_value(rng) for k in keys
                     if rng.random() < 0.8}
            ctx = ConversationContext.from_state("sess-1", state)
            # resolving references with hostile stored state must not crash
            try:
                resolve_references(rand_text(rng, 80), ctx)
            except ValueError:
                pass

    def test_document_parse_random_text_never_crashes(self):
        rng = random.Random(SEED + 4)
        names = ["a.md", "a.csv", "a.json", "a.log", "a.txt"]
        for _ in range(300):
            name = rng.choice(names)
            text = rng.choice([
                rand_text(rng, 2000),
                ",".join(str(rng.choice([1e308, -1e308, 0, "x"]))
                         for _ in range(20)),
                "[" * rng.randrange(1, 8000) + "]" * rng.randrange(1, 8000),
                "\n".join(rand_text(rng, 50) for _ in range(30)),
            ])
            try:
                parse_document_text(name, text)
            except ValueError:
                pass


if __name__ == "__main__":
    unittest.main()
