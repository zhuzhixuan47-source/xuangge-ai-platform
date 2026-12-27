#!/usr/bin/env python3
"""仪表盘报告导出（HTML/PDF，离线、只读聚合、零成本）。

    py tools\\report_export.py both            # HTML+PDF 到 data\\reports\\
    py tools\\report_export.py html --days 30
    py tools\\report_export.py pdf --json

HTML 自包含可打印；PDF 为 ASCII 指标摘要骨架，中文明细见 HTML。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("format", choices=("html", "pdf", "both"),
                        nargs="?", default="both")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= 90:
        print("拒绝：--days 须在 1..90", file=sys.stderr)
        return 2
    from xg_platform.report_export import export_dashboard_report
    try:
        result = export_dashboard_report(
            Path(args.data_dir) if args.data_dir else ROOT / "data",
            fmt=args.format, days=args.days)
    except (ValueError, OSError) as exc:
        # symlink 导出目录/路径越界/落盘失败：干净拒绝，不抛栈。
        print(f"拒绝：报告导出失败（{type(exc).__name__}: {exc}）",
              file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"仪表盘报告已导出（近 {result['days']} 天，"
              f"趋势异常 {result['anomalies']} 处）：")
        for path in result["files"]:
            print(f"  {path}")
        degraded = [
            f"{name}={entry.get('status')}"
            + (f"({entry.get('error')})" if entry.get("error")
               else "")
            for name, entry in
            (result.get("source_health") or {}).items()
            if isinstance(entry, dict)
            and entry.get("status") != "ok"]
        if degraded:
            print("数据源降级标注：" + "，".join(degraded))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
