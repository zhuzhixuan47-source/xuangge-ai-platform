#!/usr/bin/env python3
"""平台性能基准 CLI（离线、零成本、隔离数据）。

    py tools\\benchmark.py            各模块耗时（记忆召回/知识检索/
                                     审计链/健康检查/任务执行）
    py tools\\benchmark.py --quick    小规模快速版
    py tools\\benchmark.py --save     结果保存 data/benchmark.json
                                     （仪表盘 BENCHMARK 区展示）
    py tools\\benchmark.py --json

基准在临时目录种子合成数据，不污染现网 data/；任务执行走只读
工具（ticket/审计门不变）。不启动 Listener/SCM，不发网络请求。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.benchmark import (  # noqa: E402
    format_benchmark, run_benchmarks, save_benchmark)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None,
                        help="--save 时的保存目录（默认 <repo>/data）")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--quick", action="store_true",
                        help="小规模快速版")
    parser.add_argument("--save", action="store_true",
                        help="保存结果到 data/benchmark.json")
    parser.add_argument("--no-task", action="store_true",
                        help="跳过对话任务执行测量")
    args = parser.parse_args(argv)

    if args.quick:
        result = run_benchmarks(
            root=ROOT, memory_items=50, knowledge_items=30,
            recall_iterations=20, search_iterations=20,
            task_iterations=1, include_task=not args.no_task)
    else:
        result = run_benchmarks(
            root=ROOT, include_task=not args.no_task)
    saved = None
    if args.save:
        data_dir = Path(args.data_dir) if args.data_dir \
            else ROOT / "data"
        saved = str(save_benchmark(data_dir, result))
    if args.json:
        payload = dict(result)
        if saved:
            payload["saved_to"] = saved
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_benchmark(result))
        if saved:
            print(f"已保存：{saved}（仪表盘 BENCHMARK 区可见）")
    return 0 if result["total_errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
