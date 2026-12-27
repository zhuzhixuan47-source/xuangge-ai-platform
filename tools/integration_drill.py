#!/usr/bin/env python3
"""v1.0 准备：全平台整合演练（隔离沙箱离线，零成本）。

    py tools\\integration_drill.py e2e        端到端场景演练
    py tools\\integration_drill.py fault      故障恢复演练
    py tools\\integration_drill.py checklist  v1.0 上线清单草案校验
    py tools\\integration_drill.py all        全部（默认）
    py tools\\integration_drill.py all --json 机器可读输出

全部在临时隔离沙箱运行，不污染真实 data/，不启动 Listener/SCM，
不发网络请求，不连真实模型，不接真实交易。清单为草案，
不构成上线批准。退出码：PASS/PASS_WITH_WARNINGS=0，
FAIL（含 setup 失败兜底，不抛堆栈）=1，参数非法=2。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.integration_drill import (  # noqa: E402
    _clean, build_v1_launch_checklist, check_v1_checklist_doc,
    format_drill, render_v1_launch_checklist_markdown,
    run_end_to_end_drill, run_fault_recovery_drill,
    run_integration_drill)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", nargs="?", default="all",
        choices=("e2e", "fault", "checklist", "all"))
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--markdown", action="store_true",
                        help="checklist 模式输出 Markdown 草案")
    args = parser.parse_args(argv)
    if args.markdown and args.mode != "checklist":
        parser.error("--markdown 仅用于 checklist 模式")
    try:
        return _dispatch(args)
    except Exception as exc:
        # R8 M1: CLI 兜底——退出码 1、脱敏 detail、不抛堆栈、
        # 不泄漏沙箱/源根路径。
        detail = _clean(f"{type(exc).__name__}: {exc}",
                        roots=[(ROOT, "<source>")])
        if args.json:
            print(json.dumps(
                {"verdict": "FAIL", "mode": args.mode,
                 "error": detail}, ensure_ascii=False, indent=2))
        else:
            print(f"❌ 整合演练失败（{args.mode}）：{detail}",
                  file=sys.stderr)
        return 1


def _dispatch(args) -> int:
    if args.mode == "checklist":
        checklist = build_v1_launch_checklist()
        doc = check_v1_checklist_doc(ROOT)
        ok = bool(checklist["validation"]["ok"] and doc["ok"])
        if args.markdown:
            print(render_v1_launch_checklist_markdown(checklist))
        elif args.json:
            print(json.dumps(
                {"checklist": checklist, "doc": doc, "ok": ok},
                ensure_ascii=False, indent=2))
        else:
            print(f"v1.0 上线清单草案：{len(checklist['items'])} 项，"
                  f"状态 {checklist['status']}，"
                  f"结构校验{'通过' if checklist['validation']['ok'] else '失败'}，"
                  f"文档校验{'通过' if doc['ok'] else '失败'}"
                  "（草案，不构成上线批准）")
            for problem in (checklist["validation"]["problems"]
                            + doc["problems"]):
                print(f"  - {problem}")
        return 0 if ok else 1
    if args.mode == "e2e":
        report = run_end_to_end_drill(ROOT)
    elif args.mode == "fault":
        report = run_fault_recovery_drill(ROOT)
    else:
        report = run_integration_drill(ROOT)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_drill(report))
    return 0 if report["verdict"] in (
        "PASS", "PASS_WITH_WARNINGS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
