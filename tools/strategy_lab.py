#!/usr/bin/env python3
"""Strategy laboratory CLI (offline paper simulation only).

    py tools\\strategy_lab.py grid --sample --family ma_cross
    py tools\\strategy_lab.py grid --file data\\candles\\BTC-USDT-SWAP_1H.json
    py tools\\strategy_lab.py replay --sample --strategy ma_cross --save
    py tools\\strategy_lab.py risk --sample --strategy breakout
    py tools\\strategy_lab.py dashboard --sample --frame-every 25
    py tools\\strategy_lab.py robustness --sample
    py tools\\strategy_lab.py drill

Grid search uses a chronological in-sample/out-of-sample split.  Replay
advances existing local candles one by one in the paper account and can
persist position/equity points for the dashboard.  No command connects
to OKX, reads credentials or places a real order.  Historical simulation
is not investment advice and does not promise future returns.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.candle_data import (  # noqa: E402
    CandleDataError, load_candles)
from xg_platform.paper_trading import generate_sample_candles  # noqa: E402
from xg_platform.paper_lab import (  # noqa: E402
    build_replay_dashboard, run_circuit_breaker_drill,
    run_robustness_scan)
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


# Terminal-injection fence (same口径 as visualization/plugins):
# C0/C1 controls, bidi overrides/isolates, zero-width and soft-hyphen
# characters never reach the terminal raw.  Text rendering replaces
# them with a space (newlines kept); JSON output escapes them as
# \uXXXX so the parsed value is unchanged.
_TERMINAL_UNSAFE = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f"
    "\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")


def _clean_text(text: str) -> str:
    return _TERMINAL_UNSAFE.sub(" ", text)


def _json_text(payload: Any) -> str:
    # allow_nan=False: inf/nan raises ValueError -> rc2, never emits
    # invalid JSON.  Escaping unsafe chars preserves parsed values.
    rendered = json.dumps(payload, ensure_ascii=False, indent=2,
                          allow_nan=False)
    return _TERMINAL_UNSAFE.sub(
        lambda match: f"\\u{ord(match.group()):04x}", rendered)


def _emit(payload: Any, rendered: str | None, *, as_json: bool) -> None:
    print(_json_text(payload) if as_json else _clean_text(rendered or ""))


def _load(args) -> tuple[dict[str, Any], list, str, float]:
    if args.sample:
        # Validate before generating: a huge --candles must be
        # refused, not materialized first (R7 M2).
        if isinstance(args.candles, bool) \
                or not isinstance(args.candles, int) \
                or not 1 <= args.candles <= 100_000:
            raise StrategyLabError(
                "--candles must be an integer in 1..100000")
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
    except (ValueError, RecursionError):
        raise StrategyLabError(f"{label} must be a JSON object") from None
    if not isinstance(value, dict):
        raise StrategyLabError(f"{label} must be a JSON object")
    return value


def _fmt_signed(value: Any, suffix: str = "%") -> str:
    """None-safe signed percent (no valid neighbours -> None)."""
    return "None" if value is None else f"{float(value):+.2f}{suffix}"


def _fmt_plain(value: Any, suffix: str = "") -> str:
    return "None" if value is None else f"{float(value):.1f}{suffix}"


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


def _render_dashboard(result: dict[str, Any]) -> str:
    snap = result["final_snapshot"]
    lines = [
        "模拟盘回放仪表（离线数据逐根回放）",
        DISCLAIMER,
        result["note"],
        f"策略 {result['strategy']['name']} · {result['symbol']} · "
        f"{result['candles']} 根 K 线 · {result['frame_count']} 帧"
        f"（每 {result['frame_every']} 根一帧）",
        _score_line("评分卡", result["scorecard"]),
        f"权益 {snap['equity']:.2f}（{snap['return_pct']:+.2f}%）· "
        f"回撤 {snap['drawdown_pct']:.2f}% · 敞口时间 "
        f"{snap['exposure_pct']:.1f}% · 成交 {snap['fills']} · "
        f"风控拒绝 {snap['risk_rejections']}",
        f"权益曲线 {snap['equity_sparkline']}",
        f"价格曲线 {snap['price_sparkline']}",
        "",
        "帧快照（尾部 10 帧）:",
    ]
    for frame in result["frames"][-10:]:
        play = frame["playback"]
        alerts = ",".join(a["code"] for a in frame["alerts"]) or "-"
        marker = " [pre_final_close 未平仓]" \
            if frame.get("pre_final_close") else ""
        lines.append(
            f"  {play['index']:>5}/{play['total']} "
            f"({play['progress_pct']:.1f}%) 权益 {frame['equity']:.2f} "
            f"回撤 {frame['drawdown_pct']:.2f}% "
            f"{frame['position_side']} qty={frame['position_qty']} "
            f"日亏 {frame['daily_loss']:.2f} 告警 {alerts}{marker}")
    if result["alert_timeline"]:
        lines.append("")
        lines.append("告警时间线: " + "；".join(
            f"{row['code']} 出现 {row['frames']} 帧"
            f"（首现 index={row['first_index']}）"
            for row in result["alert_timeline"]))
    return "\n".join(lines)


def _render_robustness(result: dict[str, Any]) -> str:
    summary = result["summary"]
    base = result["base_metrics"]
    lines = [
        "策略参数稳健性扫描（邻域扰动 + 成本压力，模拟）",
        DISCLAIMER,
        result["note"],
        f"策略 {result['strategy']['name']} · {result['candles']} 根 K 线 · "
        f"扰动 {result['perturbations_pct']}% · "
        f"成本倍数 {result['cost_multipliers']}",
        f"基准: 评分 {base['score']:.2f} · 收益 "
        f"{base['total_return_pct']:+.2f}% · 回撤 "
        f"{base['max_drawdown_pct']:.2f}% · 交易 {base['trades']}",
        f"邻域判定: {summary['verdict']} · 有效邻居 "
        f"{summary['valid_neighbours']}（跳过 "
        f"{summary['skipped_neighbours']} / 无效 "
        f"{summary['invalid_neighbours']}）",
        f"邻域收益中位数 {summary['median_return_pct']:+.2f}% · "
        f"IQR {summary['return_iqr_pct_points']:.2f}pp · 最差 "
        f"{_fmt_signed(summary['worst_return_pct'])} · 盈利占比 "
        f"{summary['profitable_pct']:.1f}% · 评分中位数 "
        f"{summary['median_score']:.2f} · 最差回撤 "
        f"{summary['worst_drawdown_pct']:.2f}%",
        f"最敏感参数: {summary['most_sensitive_param']}",
    ]
    for flag in summary["flags"]:
        lines.append(f"  ⚠ {flag}")
    lines += ["", "逐参数敏感度:"]
    for row in result["per_param"]:
        lines.append(
            f"  {row['param']}={row['base_value']} · 有效 "
            f"{row['valid_neighbours']} · 收益极差 "
            f"{row['return_range_pct_points']}pp · 中位数 "
            f"{_fmt_signed(row['median_return_pct'])} · 盈利占比 "
            f"{_fmt_plain(row['profitable_pct'], '%')}")
    lines += ["", "邻居明细:"]
    for row in result["neighbours"]:
        label = (f"{row['param']} {row['perturbation_pct']:+.0f}%"
                 f" -> {row['value']}" if row["dimension"] == "parameter"
                 else f"成本 x{row['value']}")
        if row["status"] == "ok":
            m = row["metrics"]
            lines.append(
                f"  {label:<24} 收益 {m['total_return_pct']:+7.2f}% · "
                f"评分 {m['score']:>6.2f} · 回撤 "
                f"{m['max_drawdown_pct']:.2f}% · 交易 {m['trades']}")
        else:
            lines.append(f"  {label:<24} {row['status']}: {row['reason']}")
    return "\n".join(lines)


def _render_drill(result: dict[str, Any]) -> str:
    params = result["parameters"]
    lines = [
        "风控熔断演练（合成价格路径，纸面账户）",
        DISCLAIMER,
        result["note"],
        f"权益 {params['initial_cash']:.2f} · 日亏熔断 "
        f"{params['max_daily_loss']:.2f} · 入场 {params['entry_price']} · "
        f"qty {params['qty']} · 杠杆 {params['leverage']}x",
        f"结论: {result['verdict']}（{result['passed']}/"
        f"{result['total']} 场景通过）",
        f"演练 caps 放宽披露: 单笔/总名义上限 "
        f"{params['drill_risk_limits']['max_order_notional']:.2f} · "
        f"杠杆上限 {params['drill_risk_limits']['max_leverage']}x；"
        f"{params['isolation']}",
        "",
    ]
    for scenario in result["scenarios"]:
        mark = "✅" if scenario["verdict"] == "PASS" else "❌"
        checks = "；".join(
            f"{name}={'✓' if ok else '✗'}"
            for name, ok in scenario["checks"].items())
        lines.append(f"{mark} {scenario['title']}")
        lines.append(f"   {checks}")
        lines.append(f"   证据: {scenario['evidence']}")
    return "\n".join(lines)


def _parse_percent_list(raw: str | None) -> list[float] | None:
    if raw is None:
        return None
    try:
        return [float(part) / 100 for part in raw.split(",") if part.strip()]
    except ValueError:
        raise StrategyLabError(
            "--perturbations must be comma-separated percents") from None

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

    for name in ("replay", "risk", "dashboard", "robustness"):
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
        if name == "dashboard":
            command.add_argument("--frame-every", type=int, default=25)
            command.add_argument("--drawdown-warn-pct", type=float,
                                 default=5.0)
        if name == "robustness":
            command.add_argument(
                "--perturbations", default=None,
                help='comma-separated percents, e.g. "-20,-10,10,20"')
            command.add_argument(
                "--cost-multipliers", default=None,
                help='comma-separated fee/slippage multipliers, e.g. "2,3"')

    drill = sub.add_parser(
        "drill", help="circuit-breaker drill on synthetic price paths")
    drill.add_argument("--initial-cash", type=float, default=10_000.0)
    drill.add_argument("--max-daily-loss", type=float, default=500.0)
    drill.add_argument("--entry-price", type=float, default=100.0)
    drill.add_argument("--qty", type=float, default=50.0)
    drill.add_argument("--leverage", type=float, default=2.0)
    drill.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "drill":
            result = run_circuit_breaker_drill(
                initial_cash=args.initial_cash,
                max_daily_loss=args.max_daily_loss,
                entry_price=args.entry_price, qty=args.qty,
                leverage=args.leverage)
            _emit(result, None if args.json else _render_drill(result),
                  as_json=args.json)
            return 0 if result["verdict"] == "PASS" else 1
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
            _emit(payload, None if args.json else _render_grid(result),
                  as_json=args.json)
            return 0

        spec = StrategySpec(
            family=args.strategy,
            params=_parse_json_object(args.params_json, "--params-json"),
            direction=args.direction, qty=args.qty,
            leverage=args.leverage, symbol=symbol)
        if args.command == "dashboard":
            result = build_replay_dashboard(
                spec, candles, initial_cash=args.initial_cash,
                periods_per_year=periods, frame_every=args.frame_every,
                drawdown_warn_pct=args.drawdown_warn_pct)
            payload = {"meta": meta, **result}
            _emit(payload,
                  None if args.json else _render_dashboard(result),
                  as_json=args.json)
            return 0
        if args.command == "robustness":
            perturbations = _parse_percent_list(args.perturbations)
            multipliers = None
            if args.cost_multipliers is not None:
                try:
                    multipliers = [float(part) for part in
                                   args.cost_multipliers.split(",")
                                   if part.strip()]
                except ValueError:
                    raise StrategyLabError(
                        "--cost-multipliers must be comma-separated "
                        "numbers") from None
            kwargs: dict[str, Any] = {}
            if perturbations is not None:
                kwargs["perturbations"] = perturbations
            if multipliers is not None:
                kwargs["cost_multipliers"] = multipliers
            result = run_robustness_scan(
                spec, candles, initial_cash=args.initial_cash,
                periods_per_year=periods, **kwargs)
            payload = {"meta": meta, **result}
            _emit(payload,
                  None if args.json else _render_robustness(result),
                  as_json=args.json)
            return 0
        result = replay_strategy(
            spec, candles, initial_cash=args.initial_cash,
            periods_per_year=periods)
        run_id = None
        if args.command == "replay" and args.save:
            run_id = save_replay_result(
                result, data_dir=args.data_dir, run_id=args.run_id)
        if args.json:
            payload = {"meta": meta, "run_id": run_id, **result}
            _emit(payload, None, as_json=True)
        elif args.command == "replay":
            _emit(result, _render_replay(result, run_id), as_json=False)
        else:
            _emit(result, _render_risk(result), as_json=False)
        return 0
    except (StrategyLabError, CandleDataError, ValueError, OSError,
            OverflowError, RecursionError) as exc:
        print(_clean_text(f"策略实验室拒绝执行: {exc}"),
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
