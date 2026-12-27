#!/usr/bin/env python3
"""全平台整合验收（v0.2 收官）：模拟 Cameron 一天使用，逐项 PASS/FAIL。

    py tools\\acceptance.py            隔离沙箱验收（默认，不污染真实 data/）
    py tools\\acceptance.py --json     机器可读输出
    py tools\\acceptance.py --in-place 在真实根运行（留下任务历史/报告/备份痕迹）

覆盖巡检/对话/安全门/技能/目标/队列/规则/报告/备份/健康/控制台聚合/
doctor/文档一致性。全离线零成本，不启动 Listener/SCM，不发网络请求，
不读凭据值。退出码：全部 PASS=0，有 FAIL=1。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.acceptance import format_acceptance, run_acceptance  # noqa: E402


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--in-place", action="store_true",
                        help="在真实根运行（默认隔离沙箱）")
    args = parser.parse_args(argv)
    report = run_acceptance(
        Path(args.root) if args.root else None,
        Path(args.data_dir) if args.data_dir else None,
        isolated=not args.in_place)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_acceptance(report))
    return 0 if report["verdict"] in ("PASS", "PASS_WITH_WARNINGS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
