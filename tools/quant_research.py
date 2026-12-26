#!/usr/bin/env python3
"""Quant research CLI (local simulation only, never live trading).

    py tools\\quant_research.py resample --sample --from-bar 1H --to 4H,1D
    py tools\\quant_research.py portfolio --sample --weighting risk_parity
    py tools\\quant_research.py portfolio --files data\\candles\\BTC-USDT-SWAP_1H.json,data\\candles\\ETH-USDT-SWAP_1H.json --breaker 15
    py tools\\quant_research.py sizing --target-vol 0.2 --realized-vol 0.6 --win-rate 0.45 --avg-win 2 --avg-loss 1

Everything runs on local synthetic or previously downloaded public
candles.  No command connects to OKX, reads credentials or places a
real order.  Results are simulated, not investment advice.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.candle_data import load_candles  # noqa: E402
from xg_platform.paper_trading import generate_sample_candles  # noqa: E402
from xg_platform.quant_research import (  # noqa: E402
    DISCLAIMER, QuantResearchError, kelly_fraction, multi_timeframe,
    run_portfolio_backtest, volatility_target_weight)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _sample_series(candles: int, seed: int) -> dict[str, list]:
    return {
        "BTC-USDT-SWAP": generate_sample_candles(
            count=candles, seed=seed, start_price=50_000.0),
        "ETH-USDT-SWAP": generate_sample_candles(
            count=candles, seed=seed + 7, start_price=3_000.0),
    }


def _render_resample(result: dict[str, Any]) -> str:
    lines = ["多周期重采样（本地模拟数据）", DISCLAIMER,
             f"源周期 {result['source_bar']} · 源K线 {result['source_count']}"]
    for bar, rows in result["timeframes"].items():
        if rows:
            lines.append(
                f"{bar}: {len(rows)} 根 · 首根 close={rows[0]['close']:.2f}"
                f" · 末根 close={rows[-1]['close']:.2f}")
        else:
            lines.append(f"{bar}: 0 根（完整桶不足）")
    return "\n".join(lines)


def _render_portfolio(result: dict[str, Any]) -> str:
    lines = [
        "多品种组合回测（模拟）",
        DISCLAIMER,
        f"品种 {'/'.join(result['symbols'])} · 权重 {result['weighting']}"
        f" · {result['bars']} 根对齐K线",
        f"收益 {result['total_return_pct']:+.2f}% · 期末权益 "
        f"{result['final_equity']:.2f} · 最大回撤 "
        f"{result['max_drawdown_pct']:.2f}% · 夏普 {result['sharpe']:.2f}",
        f"调仓 {result['rebalances']} 次 · 手续费+滑点 "
        f"{result['fees_paid']:.2f} · 熔断触发 "
        f"{len(result['breaker_events'])} 次",
        "各品种买入持有参考: " + " · ".join(
            f"{name} {value:+.2f}%"
            for name, value in result["asset_buy_hold_pct"].items()),
        "",
        "月度收益:",
    ]
    for row in result["monthly_returns"]:
        lines.append(f"  {row['month']}: {row['return_pct']:+.2f}%")
    lines.append("")
    lines.append("相关性矩阵（对数收益）:")
    symbols = result["symbols"]
    lines.append("  " + " ".join(f"{name:>14}" for name in symbols))
    for name in symbols:
        cells = []
        for other in symbols:
            value = result["correlation"][name][other]
            cells.append(f"{value:>14.2f}" if value is not None
                         else f"{'n/a':>14}")
        lines.append(f"  {name:<14}" + " ".join(cells))
    rolling = [v for v in result["rolling_sharpe"] if v is not None]
    if rolling:
        lines.append(f"滚动夏普（最新）: {rolling[-1]:.2f}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    resample = sub.add_parser("resample", help="multi-timeframe resample")
    group = resample.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="local candle JSON")
    group.add_argument("--sample", action="store_true")
    resample.add_argument("--from-bar", default="1H")
    resample.add_argument("--to", default="4H,1D")
    resample.add_argument("--candles", type=int, default=720)
    resample.add_argument("--seed", type=int, default=42)
    resample.add_argument("--json", action="store_true")

    portfolio = sub.add_parser("portfolio", help="portfolio backtest")
    group = portfolio.add_mutually_exclusive_group(required=True)
    group.add_argument("--files", help="comma-separated candle JSON files")
    group.add_argument("--sample", action="store_true",
                       help="synthetic BTC+ETH")
    portfolio.add_argument("--weighting", default="equal",
                           choices=("equal", "risk_parity"))
    portfolio.add_argument("--rebalance-every", type=int, default=24)
    portfolio.add_argument("--target-vol", type=float, default=None)
    portfolio.add_argument("--kelly-cap", type=float, default=None)
    portfolio.add_argument("--breaker", type=float, default=None,
                           help="drawdown circuit breaker pct")
    portfolio.add_argument("--initial-cash", type=float, default=10_000.0)
    portfolio.add_argument("--candles", type=int, default=720)
    portfolio.add_argument("--seed", type=int, default=42)
    portfolio.add_argument("--json", action="store_true")

    sizing = sub.add_parser("sizing", help="position sizing formulas")
    sizing.add_argument("--target-vol", type=float, required=True)
    sizing.add_argument("--realized-vol", type=float, required=True)
    sizing.add_argument("--win-rate", type=float, required=True)
    sizing.add_argument("--avg-win", type=float, required=True)
    sizing.add_argument("--avg-loss", type=float, required=True)
    sizing.add_argument("--kelly-fraction", type=float, default=0.5)
    sizing.add_argument("--kelly-cap", type=float, default=0.25)
    sizing.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "resample":
            if args.sample:
                candles = generate_sample_candles(
                    count=args.candles, seed=args.seed)
            else:
                _meta, candles = load_candles(args.file)
            targets = [part.strip() for part in args.to.split(",")
                       if part.strip()]
            frames = multi_timeframe(candles, args.from_bar, targets)
            payload = {
                "simulated": True, "disclaimer": DISCLAIMER,
                "source_bar": args.from_bar,
                "source_count": len(candles),
                "timeframes": {
                    bar: [{"ts": c.ts, "open": c.open, "high": c.high,
                           "low": c.low, "close": c.close}
                          for c in rows]
                    for bar, rows in frames.items()},
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2)
                  if args.json else _render_resample(payload))
            return 0

        if args.command == "portfolio":
            if args.sample:
                series = _sample_series(args.candles, args.seed)
            else:
                series = {}
                for raw in args.files.split(","):
                    meta, candles = load_candles(raw.strip())
                    symbol = str(meta.get("inst_id") or Path(raw).stem)
                    series[symbol] = candles
            result = run_portfolio_backtest(
                series, weighting=args.weighting,
                rebalance_every=args.rebalance_every,
                target_vol=args.target_vol, kelly_cap=args.kelly_cap,
                drawdown_breaker_pct=args.breaker,
                initial_cash=args.initial_cash)
            if args.json:
                payload = {key: value for key, value in result.items()
                           if key != "points"}
                payload["points_tail"] = result["points"][-5:]
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(_render_portfolio(result))
            return 0

        vol_weight = volatility_target_weight(
            args.target_vol, args.realized_vol)
        kelly = kelly_fraction(
            args.win_rate, args.avg_win, args.avg_loss,
            fraction=args.kelly_fraction, cap=args.kelly_cap)
        payload = {
            "simulated": True, "disclaimer": DISCLAIMER,
            "volatility_target_weight": round(vol_weight, 4),
            "kelly_fraction_capped": round(kelly, 4),
            "suggested_weight_cap": round(min(vol_weight, kelly), 4),
            "note": "仓位公式仅供模拟研究，只降不升、不构成投资建议。",
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("仓位管理公式（模拟）")
            print(DISCLAIMER)
            print(f"波动率目标仓位: {payload['volatility_target_weight']:.2%}")
            print(f"凯利上限（分数凯利封顶）: "
                  f"{payload['kelly_fraction_capped']:.2%}")
            print(f"建议仓位上限（取小）: "
                  f"{payload['suggested_weight_cap']:.2%}")
            print(payload["note"])
        return 0
    except (QuantResearchError, ValueError, OSError) as exc:
        print(f"量化研究拒绝执行: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
