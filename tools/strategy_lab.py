#!/usr/bin/env python3
"""Strategy laboratory CLI (offline paper simulation only).

    py tools\\strategy_lab.py grid --sample --family ma_cross
    py tools\\strategy_lab.py grid --file data\\candles\\BTC-USDT-SWAP_1H.json
    py tools\\strategy_lab.py replay --sample --strategy ma_cross --save
    py tools\\strategy_lab.py risk --sample --strategy breakout

Grid search uses a chronological in-sample/out-of-sample split.  Replay
advances existing local candles one by one in the paper account and can
persist position/equity points for the dashboard.  No command connects
to OKX, reads credentials or places a real order.  Historical simulation
is not investment advice and does not promise future returns.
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
from xg_platform.strategy_lab import (  # noqa: E402
    DISCLAIMER, StrategyLabError, StrategySpec, replay_strategy,
    run_grid_search, save_replay_result)

_PERIODS_PER_YEAR = {
    "1m": 525_600, "5m": 105_120, "15m": 35_040, "30m": 17_520,
    "1H": 8_760, "4H": 2_190, "1D": 365, "synthetic": 8_760,
}


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _load(args) -> tuple[dict[str, Any], list, str, float]:
    if args.sample:
        candles = generate_sample_candles(
            count=args.candles, seed=args.seed)
        meta = {"inst_id": "BTC-USDT-SWAP", "bar": "synthetic",
                "count": len(candles), "source": "local synthetic",
                "fetched_at": None}
        return meta, candles, "BTC-USDT-SWAP", 8760.0
    meta, candles = load_candles(args.file)
    symbol = str(meta.get("inst_id") or "BTC-USDT-SWAP")
    periods = _PERIODS_PER_YEAR.get(str(meta.get("bar") or ""), 8760.0)
    return meta, candles, symbol, periods


def _parse_json_object(raw: str | None, label: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        raise StrategyLabError(f"{label} must be a JSON object") from None
    if not isinstance(value, dict):
        raise StrategyLabError(f"{label} must be a JSON object")
    return value


def _score_line(label: str, card: dict[str, Any]) -> str:
    return (
        f"{label}: 评分 {card['score']:.2f} ({card['grade']}) · "
        f"收益 {card['total_return_pct']:+.2f}% · "
        f"最大回撤 {card['max_drawdown_pct']:.2f}% · "
        f"夏普 {card['sharpe']:.2f} · 胜率 {card['win_rate_pct']:.1f}% · "
        f"交易 {card['trades']} · 换手 {card['turnover_ratio']:.2f}x · "
        f"手续费 {card['fees_paid']:.2f}")


def _render_grid(result: dict[str, Any]) -> str:
    best = result["best_in_sample"]
    exploratory = result["best_out_of_sample_exploratory"]
    summary = result["overfit_summary"]
    lines = [
        "策略实验室 · 参数网格 + 样本外验证（模拟）",
        DISCLAIMER,
        f"候选 {result['candidate_count']} · K线 {result['candles']} · "
        f"样本内 {result['split']['train_candles']} / "
        f"样本外 {result['split']['test_candles']}",
        "",
        f"样本内最优: {best['strategy']['name']}",
        _score_line("  样本内", best["in_sample"]),
        _score_line("  样本外", best["out_of_sample"]),
        f"  过拟合风险: {best['overfit']['level']} · "
        f"{'；'.join(best['overfit']['flags']) or '未触发衰减标记'}",
        f"  样本外排名: {best['out_of_sample_rank']}/"
        f"{result['candidate_count']}",
        "",
        f"样本外最高（仅探索，禁止据此选参）: "
        f"{exploratory['strategy']['name']}",
        _score_line("  样本外", exploratory["out_of_sample"]),
        "",
        f"样本外盈利候选 {summary['profitable_out_of_sample']}/"
        f"{result['candidate_count']} "
        f"({summary['profitable_out_of_sample_pct']:.1f}%) · "
        f"样本外收益中位数 "
        f"{summary['median_out_of_sample_return_pct']:+.2f}% · "
        f"高过拟合候选 {summary['high_overfit_candidates']}",
        summary["warning"],
        "",
        "候选排行（按样本内评分）:",
    ]
    for row in result["candidates"][:10]:
        lines.append(
            f"{row['in_sample_rank']:>2}. {row['strategy']['name']:<34} "
            f"IS {row['in_sample']['score']:>6.2f}/"
            f"{row['in_sample']['total_return_pct']:+7.2f}% · "
            f"OOS {row['out_of_sample']['score']:>6.2f}/"
            f"{row['out_of_sample']['total_return_pct']:+7.2f}% · "
            f"过拟合 {row['overfit']['level']}")
    return "\n".join(lines)


def _render_replay(result: dict[str, Any], run_id: str | None) -> str:
    card = result["scorecard"]
    risk = result["risk_report"]
    suggestion = risk["position_suggestion"]
    lines = [
        "模拟盘逐根 K 线回放（本地纸面账户）",
        DISCLAIMER,
        f"策略 {result['strategy']['name']} · {result['symbol']} · "
        f"{result['candles']} 根 K 线",
        _score_line("评分卡", card),
        f"期末权益 {card['final_equity']:.2f} · "
        f"敞口时间 {card['exposure_pct']:.1f}% · "
        f"风控拒绝 {card['risk_rejections']}",
    ]
    if run_id:
        lines.append(
            f"已落表: data/paper_replay.sqlite3 · run_id={run_id} · "
            f"{len(result['points'])} 个持仓/权益点")
    lines += [
        "",
        "风控摘要:",
        f"最大回撤 {risk['max_drawdown']['drawdown_pct']:.2f}% · "
        f"最长连亏 {risk['losing_streak']['max_consecutive_losses']} 笔 "
        f"({risk['losing_streak']['max_losing_streak_pnl']:.2f})",
        f"模拟仓位建议: qty {suggestion['current_qty']} -> "
        f"{suggestion['suggested_qty']}（只降不升；"
        f"{'；'.join(suggestion['reasons'])}）",
        suggestion["scope"],
    ]
    return "\n".join(lines)


def _render_risk(result: dict[str, Any]) -> str:
    risk = result["risk_report"]
    dd = risk["max_drawdown"]
    streak = risk["losing_streak"]
    suggestion = risk["position_suggestion"]
    return "\n".join([
        "模拟盘风控报告",
        DISCLAIMER,
        f"策略 {result['strategy']['name']} · {result['symbol']}",
        _score_line("评分卡", result["scorecard"]),
        "",
        "最大回撤归因:",
        f"峰值 index={dd['peak_index']} ts={dd['peak_ts']} "
        f"equity={dd['peak_equity']}",
        f"谷底 index={dd['trough_index']} ts={dd['trough_ts']} "
        f"equity={dd['trough_equity']} · "
        f"回撤 {dd['drawdown_amount']} ({dd['drawdown_pct']:.2f}%)",
        f"恢复 index={dd['recovery_index']} ts={dd['recovery_ts']} · "
        f"持续 {dd['duration_candles']} 根 · recovered={dd['recovered']}",
        f"谷底持仓 {dd.get('trough_position_side')} "
        f"qty={dd.get('trough_position_qty')} · "
        f"未实现 {dd.get('trough_unrealized_pnl')} · "
        f"已实现 {dd.get('trough_realized_pnl')} · "
        f"累计手续费 {dd.get('fees_paid_by_trough')}",
        dd["attribution"],
        "",
        "连亏分析:",
        f"最长连亏 {streak['max_consecutive_losses']} 笔 · "
        f"该段盈亏 {streak['max_losing_streak_pnl']:.2f} · "
        f"当前连亏 {streak['current_consecutive_losses']} 笔",
        f"最大单笔亏损 {risk['largest_loss']:.2f} · "
        f"最大单笔盈利 {risk['largest_win']:.2f}",
        "",
        "仓位建议（仅模拟）:",
        f"qty {suggestion['current_qty']} -> "
        f"{suggestion['suggested_qty']} · scale={suggestion['scale']} · "
        f"建议杠杆上限 {suggestion['suggested_max_leverage']}x · "
        f"名义约 {suggestion['suggested_notional']}",
        "；".join(suggestion["reasons"]),
        suggestion["scope"],
    ])


def _add_data_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="local candle JSON")
    group.add_argument("--sample", action="store_true",
                       help="deterministic synthetic candles")
    parser.add_argument("--candles", type=int, default=500,
                        help="synthetic candle count")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--qty", type=float, default=0.1)
    parser.add_argument("--leverage", type=float, default=1.0)
    parser.add_argument("--initial-cash", type=float, default=10_000.0)
    parser.add_argument("--direction", choices=("long", "both"),
                        default="long")
    parser.add_argument("--json", action="store_true")


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    grid = sub.add_parser("grid", help="parameter grid + OOS validation")
    _add_data_args(grid)
    grid.add_argument("--family", default="ma_cross",
                      choices=("ma_cross", "rsi_reversion", "breakout"))
    grid.add_argument("--grid-json", default=None,
                      help='e.g. {"fast":[3,5],"slow":[20,30]}')
    grid.add_argument("--train-ratio", type=float, default=0.7)

    for name in ("replay", "risk"):
        command = sub.add_parser(name)
        _add_data_args(command)
        command.add_argument("--strategy", default="ma_cross",
                             choices=("ma_cross", "rsi_reversion",
                                      "breakout"))
        command.add_argument("--params-json", default=None)
        if name == "replay":
            command.add_argument("--save", action="store_true",
                                 help="persist points for dashboard")
            command.add_argument("--data-dir", default=None)
            command.add_argument("--run-id", default=None)

    args = parser.parse_args(argv)
    try:
        meta, candles, symbol, periods = _load(args)
        if args.command == "grid":
            result = run_grid_search(
                candles, family=args.family,
                grid=_parse_json_object(args.grid_json, "--grid-json")
                or None,
                direction=args.direction, train_ratio=args.train_ratio,
                symbol=symbol, qty=args.qty, leverage=args.leverage,
                initial_cash=args.initial_cash,
                periods_per_year=periods)
            payload = {"meta": meta, **result}
            print(json.dumps(payload, ensure_ascii=False, indent=2)
                  if args.json else _render_grid(result))
            return 0

        spec = StrategySpec(
            family=args.strategy,
            params=_parse_json_object(args.params_json, "--params-json"),
            direction=args.direction, qty=args.qty,
            leverage=args.leverage, symbol=symbol)
        result = replay_strategy(
            spec, candles, initial_cash=args.initial_cash,
            periods_per_year=periods)
        run_id = None
        if args.command == "replay" and args.save:
            run_id = save_replay_result(
                result, data_dir=args.data_dir, run_id=args.run_id)
        if args.json:
            payload = {"meta": meta, "run_id": run_id, **result}
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif args.command == "replay":
            print(_render_replay(result, run_id))
        else:
            print(_render_risk(result))
        return 0
    except (StrategyLabError, ValueError, OSError) as exc:
        print(f"策略实验室拒绝执行: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
