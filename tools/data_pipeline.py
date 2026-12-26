#!/usr/bin/env python3
"""本地数据管道与 ETL CLI（零成本，不联网）。

    py tools\\data_pipeline.py quality data\\imports\\input.csv
    py tools\\data_pipeline.py run data\\imports\\input.csv --load-knowledge
    py tools\\data_pipeline.py run data\\imports\\input.csv --report
    py tools\\data_pipeline.py templates --install

校验→清洗（空值/类型/去重）→转换→质量评分；低于质量门阈值
整批拒绝（退出码 2），不落知识库、不写报告。报告写入走写审批门。
templates 只装只读定时检查规则，自动加载仍需人工运行 run。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.data_pipeline import (  # noqa: E402
    DEFAULT_MIN_QUALITY, PipelineError, data_pipeline_templates,
    install_data_pipeline_templates, run_pipeline,
)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _csv_list(value: str | None) -> list[str] | None:
    if not value:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def _rename(value: str | None) -> dict | None:
    if not value:
        return None
    result = {}
    for pair in value.split(","):
        if "=" not in pair:
            raise PipelineError("--rename 须为 旧列=新列[,旧列=新列]")
        old, new = pair.split("=", 1)
        result[old.strip()] = new.strip()
    return result


def _schema(value: str | None) -> dict | None:
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except ValueError:
        raise PipelineError("--schema-json 须为 JSON 对象") from None
    if not isinstance(parsed, dict):
        raise PipelineError("--schema-json 须为 JSON 对象")
    return parsed


def _print_result(result: dict) -> None:
    quality, stats = result["quality"], result["stats"]
    print(f"数据管道 {result['input_path']}：{result['status']}")
    print(f"行数 输入 {stats['input_rows']} → 输出 "
          f"{stats['output_rows']}（去重 {stats['duplicates_removed']}、"
          f"必填剔除 {stats['dropped_required_rows']}、"
          f"空行 {stats['dropped_empty_rows']}）")
    print(f"质量分 {quality['score']}/100（{quality['grade']}，"
          f"门槛 {result['min_quality']}）：完整性 "
          f"{quality['completeness']:.2%}、一致性 "
          f"{quality['consistency']:.2%}、异常率 "
          f"{quality['anomaly_rate']:.2%}")
    print("列：" + "、".join(
        f"{c}({result['column_types'].get(c, '-')})"
        for c in result["columns"]))
    if result.get("knowledge_doc_id") is not None:
        print(f"已落知识库 doc {result['knowledge_doc_id']}")
    if result.get("report"):
        report = result["report"]
        print(f"报告 {report['path']}：{report['status']}"
              f"（{report['bytes']} 字节，审批 "
              f"{report['request_id']}）")
    if result["status"] == "rejected_quality":
        print("质量门未通过：整批拒绝，未落知识库、未写报告。"
              "清洗源数据或显式调低 --min-quality 后重试。")


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None)
    parser.add_argument("--data-dir", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(cmd):
        cmd.add_argument("input_path")
        cmd.add_argument("--min-quality", type=float,
                         default=DEFAULT_MIN_QUALITY)
        cmd.add_argument("--schema-json", default=None,
                         help='如 {"金额":{"type":"float","required":true}}')
        cmd.add_argument("--dedupe-keys", default=None,
                         help="逗号分隔列名（默认整行去重）")
        cmd.add_argument("--select", default=None)
        cmd.add_argument("--rename", default=None,
                         help="旧列=新列[,旧列=新列]")
        cmd.add_argument("--sort-by", default=None)
        cmd.add_argument("--descending", action="store_true")
        cmd.add_argument("--limit", type=int, default=None)
        cmd.add_argument("--json", action="store_true")

    quality = sub.add_parser("quality", help="只清洗评分，不写入")
    add_common(quality)
    run = sub.add_parser("run", help="跑管道（可选落知识库/报告）")
    add_common(run)
    run.add_argument("--load-knowledge", action="store_true")
    run.add_argument("--report", nargs="?", const="", default=None,
                     help="报告路径 data/reports/<名称>.md"
                          "（省略值用默认名）")
    run.add_argument("--title", default=None)
    templates = sub.add_parser(
        "templates", help="定时数据任务模板（只读检查）")
    templates.add_argument("--input", default="data/imports/input.csv")
    templates.add_argument("--daily-at", default="02:30")
    templates.add_argument("--install", action="store_true",
                           help="显式安装为自动化规则（幂等）")
    templates.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    root = Path(args.root) if args.root else ROOT
    data_dir = Path(args.data_dir) if args.data_dir else root / "data"
    try:
        if args.command == "templates":
            specs = data_pipeline_templates(
                args.input, daily_at=args.daily_at)
            if args.install:
                from xg_platform.automation_rules import RuleEngine
                engine = RuleEngine(
                    data_dir / "agent_state.sqlite3",
                    root=root, data_dir=data_dir)
                outcome = install_data_pipeline_templates(
                    engine, input_path=args.input,
                    daily_at=args.daily_at)
                if args.json:
                    print(json.dumps(outcome, ensure_ascii=False))
                else:
                    print(f"定时模板安装：新增 {len(outcome['added'])}、"
                          f"跳过 {len(outcome['skipped'])}、"
                          f"同名异义 {len(outcome['mismatched'])}"
                          "（只读检查，不自动加载）")
                return 0
            if args.json:
                print(json.dumps(list(specs), ensure_ascii=False))
            else:
                for spec in specs:
                    print(f"- {spec['name']}：{spec['event_type']} → "
                          f"{spec['action_type']} {spec['params']}")
                print("加 --install 显式安装为自动化规则。")
            return 0

        report_path = None
        if args.command == "run" and args.report is not None:
            report_path = args.report or (
                "data/reports/"
                f"{Path(args.input_path).stem}_pipeline.md")
        result = run_pipeline(
            input_path=args.input_path, root=root, data_dir=data_dir,
            schema=_schema(args.schema_json),
            dedupe_keys=_csv_list(args.dedupe_keys),
            select=_csv_list(args.select),
            rename=_rename(args.rename), sort_by=args.sort_by,
            descending=args.descending, limit=args.limit,
            min_quality=args.min_quality,
            load_knowledge=bool(
                args.command == "run" and args.load_knowledge),
            report_path=report_path,
            title=getattr(args, "title", None))
    except PipelineError as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2
    if args.json:
        payload = {k: v for k, v in result.items()
                   if k != "report_content"}
        print(json.dumps(payload, ensure_ascii=False, default=str))
    else:
        _print_result(result)
    return 0 if result["status"] == "completed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
