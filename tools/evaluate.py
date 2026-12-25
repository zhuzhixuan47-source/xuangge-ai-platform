"""智能体能力评估 CLI（自我改进循环，零成本、全离线）。

用法：
  py tools/evaluate.py            # 文本评估报告
  py tools/evaluate.py --json     # 机读 JSON
  py tools/evaluate.py --reviews  # 最近复盘记录
聚合 data/ 下任务历史/目标/复盘/记忆：任务成功率、审计通过率、
平均步数、技能表现（低成功率标记待优化）、记忆利用率。
只读统计，不执行任务、不联网、不启动 Listener/SCM。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_improvement import (  # noqa: E402
    ImprovementStore, collect_evaluation, format_evaluation)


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
    parser.add_argument("--reviews", action="store_true",
                        help="只看最近复盘记录")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
    if args.reviews:
        store = ImprovementStore(data_dir / "agent_state.sqlite3")
        records = store.recent(max(1, min(args.limit, 100)))
        if args.json:
            print(json.dumps([r.to_dict() for r in records],
                             ensure_ascii=False))
        elif not records:
            print("暂无复盘记录（复合任务/目标/技能完成后自动生成）。")
        else:
            for record in records:
                print(f"[{record.kind}/{record.category}] "
                      f"{record.status}"
                      + (f" 审计 {record.verdict}"
                         if record.verdict else ""))
                print(f"  {record.summary[:200]}")
                if record.success_factors:
                    print("  成功因素：" + "；".join(
                        record.success_factors))
                if record.failure_reasons:
                    print("  失败原因：" + "；".join(
                        record.failure_reasons))
                print("  改进建议：" + "；".join(record.suggestions))
        return 0
    report = collect_evaluation(data_dir)
    # 历史指标快照（趋势图数据源；节流落表，失败不影响评估）
    from xg_platform.metrics_history import safe_record_metric_snapshot
    safe_record_metric_snapshot(data_dir, source="evaluate",
                                evaluation=report, root=ROOT)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(format_evaluation(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
