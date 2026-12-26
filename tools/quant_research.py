#!/usr/bin/env python3
"""Quant research CLI (local simulation only, never live trading).

    py tools\\quant_research.py resample --sample --from-bar 1H --to 4H,1D
    py tools\\quant_research.py portfolio --sample --weighting risk_parity
    py tools\\quant_research.py portfolio --files data\\candles\\BTC-USDT-SWAP_1H.json,data\\candles\\ETH-USDT-SWAP_1H.json --breaker 15
    py tools\\quant_research.py sizing --target-vol 0.2 --realized-vol 0.6 --win-rate 0.45 --avg-win 2 --avg-loss 1
    py tools\\quant_research.py combo --sample --trend-weight 0.6 --mr-weight 0.4
    py tools\\quant_research.py risk-budget --equity 10000 --allocations trend:0.6:0.5,meanrev:0.4:0.3 --target-vol 0.2
    py tools\\quant_research.py decay --sample --window 168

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
    DISCLAIMER, QuantResearchError, detect_strategy_decay,
    kelly_fraction, multi_timeframe, risk_budget_report,
    run_portfolio_backtest, run_strategy_combo_backtest,
    volatility_target_weight)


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


def _render_combo(result: dict[str, Any]) -> str:
    weights = result["weights"]
    contrib = result["sleeve_contribution_pct_points"]
    lines = [
        "多周期策略组合回测（趋势+均值回归，模拟）",
        DISCLAIMER,
        f"周期 趋势{result['trend_bar']}/均值回归{result['source_bar']}"
        f" · {result['bars']} 根K线 · 权重 趋势{weights['trend']:.0%}"
        f"/均值回归{weights['mean_reversion']:.0%}"
        f"/现金{weights['cash']:.0%}",
        f"收益 {result['total_return_pct']:+.2f}%（买入持有参考 "
        f"{result['buy_hold_pct']:+.2f}%）· 期末权益 "
        f"{result['final_equity']:.2f} · 最大回撤 "
        f"{result['max_drawdown_pct']:.2f}% · 夏普 {result['sharpe']:.2f}",
        f"袖套贡献（百分点，毛）: 趋势 {contrib['trend']:+.2f} · "
        f"均值回归 {contrib['mean_reversion']:+.2f}",
        f"平均总敞口 {result['avg_gross_exposure']:.2%} · 敞口调整 "
        f"{result['exposure_changes']} 次 · 手续费+滑点 "
        f"{result['fees_paid']:.2f}",
        f"失效检测: {result['decay']['status']}（告警 "
        f"{len(result['decay']['alerts'])} 条，仅供人工复核）",
    ]
    return "\n".join(lines)


def _render_risk_budget(result: dict[str, Any]) -> str:
    lines = [
        "风险预算与仓位建议（模拟，只降不升）",
        DISCLAIMER,
        f"权益 {result['equity']:.2f} · 总敞口 "
        f"{result['gross_exposure']:.2%} · 净敞口 "
        f"{result['net_exposure']:+.2%} · 组合波动近似 "
        f"{result['portfolio_vol_approx']:.2%}",
        f"日亏预算 {result['daily_loss_budget']:.2f}"
        f"（{result['daily_loss_limit_pct']:.2f}%）· 回撤预算 "
        f"{result['drawdown_loss_budget']:.2f}"
        f"（{result['drawdown_limit_pct']:.2f}%）",
        f"状态 {result['status']} · 建议缩放 "
        f"{result['suggested_scale']:.2%} → 总敞口 "
        f"{result['suggested_gross_exposure']:.2%}",
    ]
    if result["warnings"]:
        lines.append("告警: " + ", ".join(result["warnings"]))
    for sleeve in result["sleeves"]:
        lines.append(
            f"  {sleeve['name']}: 权重 {sleeve['weight']:+.2%} → 建议 "
            f"{sleeve['suggested_weight']:+.2%} · 风险贡献 "
            f"{sleeve['risk_contribution_pct']:.1f}% · 日亏预算 "
            f"{sleeve['daily_loss_budget']:.2f}")
    lines.append(result["note"])
    return "\n".join(lines)


def _render_decay(result: dict[str, Any]) -> str:
    lines = [
        "策略失效检测（滚动表现衰减，模拟监控）",
        DISCLAIMER,
        f"状态 {result['status']} · 窗口 {result['window']} · 建议 "
        f"{result['recommendation']}",
    ]
    if result["status"] != "insufficient_data":
        base, recent = result["baseline"], result["recent"]
        lines.append(
            f"基线收益 {base['return_pct']:+.2f}%/夏普 {base['sharpe']:.2f}"
            f" → 近期收益 {recent['return_pct']:+.2f}%/夏普 "
            f"{recent['sharpe']:.2f} · 近期最大回撤 "
            f"{recent['max_drawdown_pct']:.2f}%")
    for item in result["alerts"]:
        lines.append(f"  [{item['severity']}] {item['code']}: "
                     f"{item['detail']}")
    lines.append(result["note"])
    return "\n".join(lines)


def _parse_allocations(raw: str) -> list[dict[str, Any]]:
    allocations = []
    for part in raw.split(","):
        fields = part.strip().split(":")
        if len(fields) != 3:
            raise QuantResearchError(
                "allocations format: name:weight:volatility,...")
        try:
            weight, vol = float(fields[1]), float(fields[2])
        except ValueError:
            raise QuantResearchError(
                "allocation weight/volatility must be numbers") from None
        allocations.append({"name": fields[0], "weight": weight,
                            "volatility": vol})
    return allocations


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

    combo = sub.add_parser("combo", help="trend+mean-reversion combo")
    group = combo.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="local candle JSON")
    group.add_argument("--sample", action="store_true")
    combo.add_argument("--from-bar", default="1H")
    combo.add_argument("--trend-bar", default="4H")
    combo.add_argument("--trend-weight", type=float, default=0.6)
    combo.add_argument("--mr-weight", type=float, default=0.4)
    combo.add_argument("--initial-cash", type=float, default=10_000.0)
    combo.add_argument("--candles", type=int, default=720)
    combo.add_argument("--seed", type=int, default=42)
    combo.add_argument("--json", action="store_true")

    budget = sub.add_parser("risk-budget", help="risk budget report")
    budget.add_argument("--equity", type=float, required=True)
    budget.add_argument("--allocations", required=True,
                        help="name:weight:volatility,...")
    budget.add_argument("--target-vol", type=float, default=None)
    budget.add_argument("--max-gross", type=float, default=1.0)
    budget.add_argument("--max-single-weight", type=float, default=0.5)
    budget.add_argument("--daily-loss-limit-pct", type=float, default=2.0)
    budget.add_argument("--drawdown-limit-pct", type=float, default=10.0)
    budget.add_argument("--json", action="store_true")

    decay = sub.add_parser("decay", help="strategy decay detection")
    group = decay.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="local candle JSON (combo equity)")
    group.add_argument("--sample", action="store_true")
    group.add_argument("--equities", help="comma-separated equity values")
    decay.add_argument("--window", type=int, default=168)
    decay.add_argument("--max-drawdown-pct", type=float, default=15.0)
    decay.add_argument("--candles", type=int, default=720)
    decay.add_argument("--seed", type=int, default=42)
    decay.add_argument("--json", action="store_true")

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

        if args.command == "combo" or (
                args.command == "decay" and not args.equities):
            if args.sample:
                candles = generate_sample_candles(
                    count=args.candles, seed=args.seed)
            else:
                _meta, candles = load_candles(args.file)
            if args.command == "combo":
                result = run_strategy_combo_backtest(
                    candles, source_bar=args.from_bar,
                    trend_bar=args.trend_bar,
                    trend_weight=args.trend_weight,
                    mean_reversion_weight=args.mr_weight,
                    initial_cash=args.initial_cash)
                if args.json:
                    payload = {key: value for key, value
                               in result.items() if key != "points"}
                    payload["points_tail"] = result["points"][-5:]
                    print(json.dumps(payload, ensure_ascii=False,
                                     indent=2))
                else:
                    print(_render_combo(result))
                return 0
            combo_result = run_strategy_combo_backtest(candles)
            equities = [point["equity"]
                        for point in combo_result["points"]]
            result = detect_strategy_decay(
                equities, window=args.window,
                max_drawdown_pct=args.max_drawdown_pct)
            print(json.dumps(result, ensure_ascii=False, indent=2)
                  if args.json else _render_decay(result))
            return 0

        if args.command == "decay":
            try:
                equities = [float(part) for part
                            in args.equities.split(",") if part.strip()]
            except ValueError:
                raise QuantResearchError(
                    "equities must be comma-separated numbers") from None
            result = detect_strategy_decay(
                equities, window=args.window,
                max_drawdown_pct=args.max_drawdown_pct)
            print(json.dumps(result, ensure_ascii=False, indent=2)
                  if args.json else _render_decay(result))
            return 0

        if args.command == "risk-budget":
            result = risk_budget_report(
                args.equity, _parse_allocations(args.allocations),
                target_vol=args.target_vol, max_gross=args.max_gross,
                max_single_weight=args.max_single_weight,
                daily_loss_limit_pct=args.daily_loss_limit_pct,
                drawdown_limit_pct=args.drawdown_limit_pct)
            print(json.dumps(result, ensure_ascii=False, indent=2)
                  if args.json else _render_risk_budget(result))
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
