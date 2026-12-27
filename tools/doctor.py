#!/usr/bin/env python3
"""一键自检：环境/配置/数据/安全门全检 + 修复建议（严格只读）。

    py tools\\doctor.py            全检报告
    py tools\\doctor.py --json     机器可读输出
    py tools\\doctor.py --strict   警告也算失败（退出码 1）
    py tools\\doctor.py --production-readiness  上线前检查聚合（只读）

不创建文件、不写数据库、不启动 Listener/SCM、不发网络请求、
不读凭据值（只报环境变量存在与否）。退出码：有 fail=1，否则 0
（--strict 时有 warn 也=1）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.doctor import collect_doctor, format_doctor  # noqa: E402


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
    parser.add_argument("--strict", action="store_true",
                        help="警告也返回退出码 1")
    parser.add_argument("--production-readiness", action="store_true",
                        help="上线前检查聚合（只读，不启动生产）")
    args = parser.parse_args(argv)
    if args.production_readiness:
        from xg_platform.production_readiness import (
            collect_production_readiness, format_production_readiness)
        readiness = collect_production_readiness(
            Path(args.root) if args.root else None,
            Path(args.data_dir) if args.data_dir else None)
        if args.json:
            print(json.dumps(readiness, ensure_ascii=False, indent=2))
        else:
            print(format_production_readiness(readiness))
        return 1 if readiness["hard_blockers"] else 0
    report = collect_doctor(
        Path(args.root) if args.root else None,
        Path(args.data_dir) if args.data_dir else None)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_doctor(report))
    if report["verdict"] == "fail":
        return 1
    if args.strict and report["verdict"] == "warn":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
