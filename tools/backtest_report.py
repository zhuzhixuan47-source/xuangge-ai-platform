#!/usr/bin/env python3
"""Multi-strategy backtest comparison report (simulated, offline).

    py tools\\backtest_report.py --file data\\candles\\BTC-USDT-SWAP_1H.json
    py tools\\backtest_report.py --sample          (synthetic candles)
    py tools\\backtest_report.py --file ... --json

Runs MA-cross / RSI-reversion / breakout plus a buy-and-hold reference
on one dataset, then a small parameter-sensitivity table. Past
simulation is not a promise of future returns.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.candle_data import load_candles  # noqa: E402
from xg_platform.paper_trading import generate_sample_candles  # noqa: E402
from xg_platform.strategies import (  # noqa: E402
    compare_strategies, parameter_sensitivity)


def _fmt(value, suffix=""):
    return "-" if value is None else f"{value}{suffix}"


def render(meta: dict, rows: list[dict], sensitivity: list[dict]) -> str:
    lines = [
        "回测对比 (模拟, 非实盘; 历史模拟不代表未来收益)",
        f"数据: {meta.get('inst_id') or 'synthetic'} "
        f"{meta.get('bar') or ''} candles={meta.get('count')} "
        f"source={meta.get('source')} fetched_at={meta.get('fetched_at')}",
        "",
        f"{'strategy':<26}{'return%':>10}{'maxDD%':>9}{'trades':>8}"
        f"{'win%':>8}{'fees':>9}{'rejected':>10}",
    ]
    for row in rows:
        lines.append(
            f"{row['strategy']:<26}{_fmt(row['total_return_pct']):>10}"
            f"{_fmt(row['max_drawdown_pct']):>9}{row['trades']:>8}"
            f"{_fmt(row['win_rate_pct']):>8}{row['fees_paid']:>9}"
            f"{row['risk_rejections']:>10}")
    lines += ["", "参数敏感性:",
              f"{'variant':<22}{'return%':>10}{'maxDD%':>9}"
              f"{'trades':>8}{'win%':>8}{'fees':>9}"]
    for row in sensitivity:
        lines.append(
            f"{row['variant']:<22}{row['total_return_pct']:>10}"
            f"{row['max_drawdown_pct']:>9}{row['trades']:>8}"
            f"{row['win_rate_pct']:>8}{row['fees_paid']:>9}")
    return "\n".join(lines)


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="candle JSON from fetch_candles.py")
    group.add_argument("--sample", action="store_true",
                       help="deterministic synthetic candles")
    parser.add_argument("--qty", type=float, default=0.1)
    parser.add_argument("--leverage", type=float, default=1.0)
    parser.add_argument("--initial-cash", type=float, default=10_000.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.sample:
        candles = generate_sample_candles(count=500, seed=42)
        meta = {"inst_id": "BTC-USDT-SWAP", "bar": "synthetic",
                "count": len(candles), "source": "local synthetic",
                "fetched_at": None}
        symbol = "BTC-USDT-SWAP"
    else:
        meta, candles = load_candles(args.file)
        symbol = meta.get("inst_id") or "BTC-USDT-SWAP"
    if len(candles) < 30:
        print(f"only {len(candles)} candles; fetch more pages first",
              file=sys.stderr)
        return 1
    rows = compare_strategies(candles, symbol=symbol, qty=args.qty,
                              leverage=args.leverage,
                              initial_cash=args.initial_cash)
    sensitivity = parameter_sensitivity(
        candles, symbol=symbol, qty=args.qty, leverage=args.leverage,
        initial_cash=args.initial_cash)
    if args.json:
        print(json.dumps({"meta": meta, "comparison": rows,
                          "sensitivity": sensitivity},
                         ensure_ascii=False, indent=2))
    else:
        print(render(meta, rows, sensitivity))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
