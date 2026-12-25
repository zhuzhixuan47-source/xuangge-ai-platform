"""文档解析 / 数据分析 / 报告生成 CLI（只读解析 + 审批门写入）。

用法：
  py tools/documents.py parse docs/AGENT_RUNTIME.md
  py tools/documents.py analyze data/example.csv [--column price]
  py tools/documents.py report [--output data/reports/platform_report.md]
parse/analyze 限定项目目录只读；report 汇总任务/评估/回测生成
Markdown，写入经写审批门（始终允许范围内自动执行，范围外等人工
批准）。不联网、不启动 Listener/SCM。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.document_tools import (  # noqa: E402
    analyze_csv_text, parse_document_text, submit_report,
    _read_document,
)
from xg_platform.project_readonly_handlers import (  # noqa: E402
    ReadOnlyHandlerError,
)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    parse = sub.add_parser("parse")
    parse.add_argument("path")
    analyze = sub.add_parser("analyze")
    analyze.add_argument("path")
    analyze.add_argument("--column", default="")
    report = sub.add_parser("report")
    report.add_argument(
        "--output", default="data/reports/platform_report.md")
    report.add_argument("--title", default="轩哥AI智能体平台运行报告")
    args = parser.parse_args(argv)
    try:
        if args.command == "parse":
            _path, text = _read_document(args.path)
            result = parse_document_text(args.path, text)
        elif args.command == "analyze":
            _path, text = _read_document(args.path, suffixes={".csv"})
            result = {"path": args.path,
                      **analyze_csv_text(text, args.column.strip())}
        else:
            data_dir = Path(args.data_dir) if args.data_dir \
                else ROOT / "data"
            result = submit_report(
                root=ROOT, data_dir=data_dir,
                output_path=args.output, title=args.title)
    except (ReadOnlyHandlerError, PermissionError, ValueError) as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2
    if args.json or args.command == "report":
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
