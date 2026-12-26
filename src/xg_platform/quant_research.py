"""Quant research deepening (local simulation only, zero real funds).

Multi-timeframe candle resampling/alignment, multi-asset portfolio
backtests (equal weight / risk parity), position-sizing formulas
(volatility targeting, capped fractional Kelly), a portfolio drawdown
circuit breaker, and report analytics (monthly returns, rolling
Sharpe, correlation matrix).

Isolation guarantees: pure local computation over caller-supplied
candles.  No network code, no credential handling, no OKX import and
no real-order path.  Weights are computed only from trailing data
(no lookahead).  Every result is labelled simulated; historical
simulation is not investment advice and no strategy here is validated
for live trading.
"""
from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from xg_platform.paper_trading import Candle

DISCLAIMER = "模拟结果，非实盘、非投资建议；历史模拟不代表未来收益。"
MAX_CANDLES = 100_000
MAX_ASSETS = 16
BAR_MINUTES = {
    "1m": 1, "5m": 5, "15m": 15, "30m": 30,
    "1H": 60, "4H": 240, "1D": 1440,
}
# Synthetic candles carry small hourly indices instead of ms epochs;
# they are mapped onto this base only for calendar grouping.
_SYNTHETIC_BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


class QuantResearchError(ValueError):
    """Invalid quant-research input."""


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise QuantResearchError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise QuantResearchError(
            f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise QuantResearchError(f"{name} must be a finite number")
    return number


def _validate_candles(candles: Sequence[Candle], *,
                      minimum: int = 2) -> list[Candle]:
    rows = list(candles)
    if len(rows) < minimum:
        raise QuantResearchError(f"at least {minimum} candles required")
    if len(rows) > MAX_CANDLES:
        raise QuantResearchError(f"candle count exceeds {MAX_CANDLES}")
    previous: int | None = None
    for candle in rows:
        values = (candle.open, candle.high, candle.low, candle.close)
        if any(isinstance(v, bool) or not math.isfinite(float(v))
               or float(v) <= 0 for v in values):
            raise QuantResearchError("candle prices must be positive/finite")
        if candle.high < max(candle.open, candle.close) \
                or candle.low > min(candle.open, candle.close) \
                or candle.high < candle.low:
            raise QuantResearchError("candle OHLC values are inconsistent")
        if previous is not None and candle.ts <= previous:
            raise QuantResearchError(
                "candles must be strictly ascending by timestamp")
        previous = candle.ts
    return rows


def _is_ms_ts(ts: int) -> bool:
    return ts > 10 ** 11


def _ts_datetime(ts: int) -> datetime:
    if _is_ms_ts(ts):
        return datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
    return _SYNTHETIC_BASE + timedelta(hours=ts)


# ------------------------------------------------------- resample / align
def resample_candles(candles: Sequence[Candle], source_bar: str,
                     target_bar: str, *,
                     drop_incomplete: bool = True) -> list[Candle]:
    """Aggregate candles into a coarser timeframe (e.g. 1H -> 4H/1D).

    Buckets are aligned to epoch boundaries (UTC days for 1D).
    Incomplete buckets (fewer source candles than the ratio, e.g. the
    still-forming tail or a data gap) are dropped by default so
    backtests never repaint on a partial bar.
    """
    if source_bar not in BAR_MINUTES or target_bar not in BAR_MINUTES:
        raise QuantResearchError(
            f"bar must be one of {sorted(BAR_MINUTES)}")
    source_min = BAR_MINUTES[source_bar]
    target_min = BAR_MINUTES[target_bar]
    if target_min <= source_min or target_min % source_min:
        raise QuantResearchError(
            "target bar must be an integer multiple of source bar")
    ratio = target_min // source_min
    rows = _validate_candles(candles, minimum=1)
    bucket_ms = target_min * 60_000
    buckets: dict[int, list[Candle]] = {}
    for candle in rows:
        if _is_ms_ts(candle.ts):
            start = candle.ts - candle.ts % bucket_ms
        else:  # synthetic hourly index
            step_hours = target_min / 60.0
            if step_hours < 1 or step_hours != int(step_hours):
                raise QuantResearchError(
                    "synthetic hourly candles only resample to 4H/1D")
            start = int(candle.ts // step_hours * step_hours)
        buckets.setdefault(start, []).append(candle)
    out: list[Candle] = []
    for start in sorted(buckets):
        group = buckets[start]
        if drop_incomplete and len(group) < ratio:
            continue
        out.append(Candle(
            ts=start,
            open=group[0].open,
            high=max(c.high for c in group),
            low=min(c.low for c in group),
            close=group[-1].close))
    return out


def multi_timeframe(candles: Sequence[Candle], source_bar: str,
                    targets: Sequence[str]) -> dict[str, list[Candle]]:
    """Resample one series into several timeframes at once."""
    result: dict[str, list[Candle]] = {}
    for target in targets:
        result[target] = resample_candles(candles, source_bar, target)
    return result


def align_candles(series: Mapping[str, Sequence[Candle]]
                  ) -> dict[str, list[Candle]]:
    """Inner-join several series on common timestamps.

    Assets with gaps lose the unmatched bars on every series, so a
    portfolio step always prices all assets at the same instant.
    """
    if not series:
        raise QuantResearchError("at least one series is required")
    if len(series) > MAX_ASSETS:
        raise QuantResearchError(f"asset count exceeds {MAX_ASSETS}")
    validated = {name: _validate_candles(rows)
                 for name, rows in series.items()}
    common: set[int] | None = None
    for rows in validated.values():
        stamps = {c.ts for c in rows}
        common = stamps if common is None else common & stamps
    if not common or len(common) < 2:
        raise QuantResearchError(
            "series share fewer than 2 common timestamps")
    return {name: [c for c in rows if c.ts in common]
            for name, rows in validated.items()}


# ---------------------------------------------------------- position sizing
def log_returns(closes: Sequence[float]) -> list[float]:
    values = [_finite(v, "close") for v in closes]
    if any(v <= 0 for v in values):
        raise QuantResearchError("closes must be positive")
    return [math.log(values[i] / values[i - 1])
            for i in range(1, len(values))]


def realized_volatility(closes: Sequence[float], *,
                        periods_per_year: float = 8760.0) -> float:
    """Annualized stdev of log returns over the supplied window."""
    periods = _finite(periods_per_year, "periods_per_year")
    if periods <= 0:
        raise QuantResearchError("periods_per_year must be positive")
    returns = log_returns(closes)
    if len(returns) < 2:
        raise QuantResearchError("at least 3 closes are required")
    return statistics.stdev(returns) * math.sqrt(periods)


def volatility_target_weight(target_vol: float, realized_vol: float, *,
                             max_weight: float = 1.0) -> float:
    """Exposure weight so portfolio vol tracks ``target_vol``.

    ``weight = clamp(target / realized, 0, max_weight)``; never
    leverages past ``max_weight`` when realized vol is tiny.
    """
    target = _finite(target_vol, "target_vol")
    realized = _finite(realized_vol, "realized_vol")
    cap = _finite(max_weight, "max_weight")
    if target <= 0 or cap <= 0:
        raise QuantResearchError("target_vol/max_weight must be positive")
    if realized <= 0:
        raise QuantResearchError("realized_vol must be positive")
    return min(cap, target / realized)


def kelly_fraction(win_rate: float, avg_win: float, avg_loss: float, *,
                   fraction: float = 0.5, cap: float = 0.25) -> float:
    """Capped fractional Kelly: f = p - (1-p)/b, b = avg_win/avg_loss.

    Negative-edge inputs size to zero; the result never exceeds
    ``cap`` regardless of how good the inputs look.
    """
    p = _finite(win_rate, "win_rate")
    win = _finite(avg_win, "avg_win")
    loss = _finite(avg_loss, "avg_loss")
    frac = _finite(fraction, "fraction")
    limit = _finite(cap, "cap")
    if not 0.0 <= p <= 1.0:
        raise QuantResearchError("win_rate must be within 0..1")
    if win <= 0 or loss <= 0:
        raise QuantResearchError("avg_win/avg_loss must be positive")
    if not 0 < frac <= 1 or not 0 < limit <= 1:
        raise QuantResearchError("fraction/cap must be within (0, 1]")
    full = p - (1.0 - p) / (win / loss)
    if full <= 0:
        return 0.0
    return min(limit, full * frac)


def equal_weights(symbols: Sequence[str]) -> dict[str, float]:
    names = list(symbols)
    if not names:
        raise QuantResearchError("at least one symbol is required")
    return {name: 1.0 / len(names) for name in names}


def risk_parity_weights(volatilities: Mapping[str, float]
                        ) -> dict[str, float]:
    """Inverse-volatility weights (equal risk contribution approx.)."""
    if not volatilities:
        raise QuantResearchError("at least one asset is required")
    inverse: dict[str, float] = {}
    for name, vol in volatilities.items():
        value = _finite(vol, f"volatility[{name}]")
        if value <= 0:
            raise QuantResearchError("volatilities must be positive")
        inverse[name] = 1.0 / value
    total = sum(inverse.values())
    return {name: value / total for name, value in inverse.items()}


# ------------------------------------------------------------ report pieces
def monthly_returns(points: Sequence[Mapping[str, Any]]
                    ) -> list[dict[str, Any]]:
    """Calendar-month returns from equity points (ts + equity)."""
    rows = list(points)
    if len(rows) < 2:
        return []
    by_month: dict[str, dict[str, Any]] = {}
    previous_equity: float | None = None
    for point in rows:
        equity = _finite(point["equity"], "equity")
        if equity <= 0:
            raise QuantResearchError("equity must be positive")
        moment = _ts_datetime(int(point["ts"]))
        key = f"{moment.year:04d}-{moment.month:02d}"
        entry = by_month.get(key)
        if entry is None:
            entry = by_month[key] = {
                "month": key,
                "start_equity": previous_equity
                if previous_equity is not None else equity,
                "end_equity": equity,
                "points": 0,
            }
        entry["end_equity"] = equity
        entry["points"] += 1
        previous_equity = equity
    out = []
    for key in sorted(by_month):
        entry = by_month[key]
        start, end = entry["start_equity"], entry["end_equity"]
        out.append({
            "month": key,
            "return_pct": round((end / start - 1) * 100, 4),
            "start_equity": round(start, 4),
            "end_equity": round(end, 4),
            "points": entry["points"],
        })
    return out


def rolling_sharpe(equities: Sequence[float], *, window: int = 168,
                   periods_per_year: float = 8760.0) -> list[float | None]:
    """Annualized Sharpe over each trailing ``window`` of returns."""
    if window < 2:
        raise QuantResearchError("window must be >= 2")
    periods = _finite(periods_per_year, "periods_per_year")
    if periods <= 0:
        raise QuantResearchError("periods_per_year must be positive")
    values = [_finite(v, "equity") for v in equities]
    if any(v <= 0 for v in values):
        raise QuantResearchError("equities must be positive")
    returns = [math.log(values[i] / values[i - 1])
               for i in range(1, len(values))]
    out: list[float | None] = [None] * len(values)
    for end in range(window, len(returns) + 1):
        sample = returns[end - window:end]
        deviation = statistics.stdev(sample)
        if deviation == 0:
            out[end] = 0.0
        else:
            out[end] = round(
                statistics.fmean(sample) / deviation
                * math.sqrt(periods), 4)
    return out


def correlation_matrix(series: Mapping[str, Sequence[float]]
                       ) -> dict[str, dict[str, float | None]]:
    """Pearson correlation of log returns between aligned close series."""
    if not series:
        raise QuantResearchError("at least one series is required")
    returns = {name: log_returns(closes)
               for name, closes in series.items()}
    lengths = {len(values) for values in returns.values()}
    if len(lengths) != 1 or lengths.pop() < 2:
        raise QuantResearchError(
            "series must share the same length (>= 3 closes)")
    matrix: dict[str, dict[str, float | None]] = {}
    for left, left_returns in returns.items():
        row: dict[str, float | None] = {}
        for right, right_returns in returns.items():
            if left == right:
                row[right] = 1.0
                continue
            left_dev = statistics.stdev(left_returns)
            right_dev = statistics.stdev(right_returns)
            if left_dev == 0 or right_dev == 0:
                row[right] = None
                continue
            covariance = statistics.covariance(
                left_returns, right_returns)
            row[right] = round(
                max(-1.0, min(1.0, covariance / (left_dev * right_dev))),
                4)
        matrix[left] = row
    return matrix


# --------------------------------------------------------- portfolio engine
def run_portfolio_backtest(
        series: Mapping[str, Sequence[Candle]], *,
        weighting: str = "equal",
        rebalance_every: int = 24,
        vol_lookback: int = 48,
        target_vol: float | None = None,
        kelly_cap: float | None = None,
        drawdown_breaker_pct: float | None = None,
        initial_cash: float = 10_000.0,
        fee_rate: float = 0.0005,
        slippage_bps: float = 2.0,
        periods_per_year: float = 8760.0) -> dict[str, Any]:
    """Long-only multi-asset weight portfolio, simulated locally.

    Weights are set at each rebalance from trailing data only:
    equal weight, or inverse-volatility risk parity over
    ``vol_lookback`` closes.  ``target_vol`` scales gross exposure
    (remainder stays in cash, never levered), ``kelly_cap`` caps any
    single asset weight, and ``drawdown_breaker_pct`` liquidates to
    cash and halts permanently once peak-to-trough drawdown reaches
    the threshold.  Turnover pays fee + slippage.
    """
    if weighting not in ("equal", "risk_parity"):
        raise QuantResearchError(
            "weighting must be 'equal' or 'risk_parity'")
    if rebalance_every < 1 or vol_lookback < 3:
        raise QuantResearchError(
            "rebalance_every >= 1 and vol_lookback >= 3 required")
    cash0 = _finite(initial_cash, "initial_cash")
    if cash0 <= 0:
        raise QuantResearchError("initial_cash must be positive")
    fee = _finite(fee_rate, "fee_rate")
    slippage = _finite(slippage_bps, "slippage_bps") / 10_000.0
    if fee < 0 or slippage < 0 or fee + slippage >= 1:
        raise QuantResearchError("fee/slippage out of range")
    if target_vol is not None and _finite(target_vol, "target_vol") <= 0:
        raise QuantResearchError("target_vol must be positive")
    if kelly_cap is not None \
            and not 0 < _finite(kelly_cap, "kelly_cap") <= 1:
        raise QuantResearchError("kelly_cap must be within (0, 1]")
    if drawdown_breaker_pct is not None and not 0 < _finite(
            drawdown_breaker_pct, "drawdown_breaker_pct") < 100:
        raise QuantResearchError(
            "drawdown_breaker_pct must be within (0, 100)")

    aligned = align_candles(series)
    symbols = sorted(aligned)
    closes = {name: [c.close for c in aligned[name]] for name in symbols}
    stamps = [c.ts for c in aligned[symbols[0]]]
    bars = len(stamps)

    def target_weights(index: int) -> dict[str, float]:
        # Trailing window ending at the previous bar: no lookahead.
        if weighting == "equal" or index < vol_lookback:
            weights = equal_weights(symbols)
        else:
            vols = {}
            for name in symbols:
                window = closes[name][index - vol_lookback:index]
                try:
                    vols[name] = realized_volatility(
                        window, periods_per_year=periods_per_year)
                except QuantResearchError:
                    vols[name] = 0.0
            if any(vol <= 0 for vol in vols.values()):
                weights = equal_weights(symbols)
            else:
                weights = risk_parity_weights(vols)
        if kelly_cap is not None:
            weights = {name: min(weight, kelly_cap)
                       for name, weight in weights.items()}
        if target_vol is not None and index >= vol_lookback:
            # Portfolio vol approximated by the weight-averaged asset
            # vol (conservative: ignores diversification benefit).
            asset_vols = []
            for name in symbols:
                window = closes[name][index - vol_lookback:index]
                try:
                    asset_vols.append(realized_volatility(
                        window, periods_per_year=periods_per_year))
                except QuantResearchError:
                    asset_vols.append(0.0)
            gross = sum(weights.values())
            if gross > 0 and any(vol > 0 for vol in asset_vols):
                portfolio_vol = sum(
                    weights[name] * vol
                    for name, vol in zip(symbols, asset_vols)) / gross
                if portfolio_vol > 0:
                    scale = volatility_target_weight(
                        target_vol, portfolio_vol, max_weight=1.0)
                    weights = {name: weight * scale
                               for name, weight in weights.items()}
        return weights

    equity = cash0
    weights = {name: 0.0 for name in symbols}
    peak = equity
    max_drawdown = 0.0
    fees_paid = 0.0
    rebalances = 0
    halted = False
    breaker_events: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []

    for index in range(bars):
        if index > 0 and not halted:
            bar_return = sum(
                weights[name]
                * (closes[name][index] / closes[name][index - 1] - 1)
                for name in symbols)
            equity *= 1 + bar_return
        peak = max(peak, equity)
        drawdown = (peak - equity) / peak if peak > 0 else 0.0
        max_drawdown = max(max_drawdown, drawdown)

        if not halted and drawdown_breaker_pct is not None \
                and drawdown * 100 >= drawdown_breaker_pct:
            turnover = sum(weights.values())
            cost = equity * turnover * (fee + slippage)
            equity -= cost
            fees_paid += cost
            weights = {name: 0.0 for name in symbols}
            halted = True
            breaker_events.append({
                "index": index, "ts": stamps[index],
                "drawdown_pct": round(drawdown * 100, 4),
                "equity": round(equity, 4),
                "action": "liquidated_to_cash_and_halted",
            })
        elif not halted and index % rebalance_every == 0 \
                and index < bars - 1:
            desired = target_weights(index)
            turnover = sum(abs(desired[name] - weights[name])
                           for name in symbols)
            if turnover > 1e-12:
                cost = equity * turnover * (fee + slippage)
                equity -= cost
                fees_paid += cost
                rebalances += 1
            weights = desired

        points.append({
            "index": index,
            "ts": stamps[index],
            "equity": round(equity, 4),
            "drawdown_pct": round(drawdown * 100, 4),
            "gross_exposure": round(sum(weights.values()), 4),
            "weights": {name: round(weights[name], 4)
                        for name in symbols},
            "halted": halted,
        })

    equities = [point["equity"] for point in points]
    returns = log_returns(equities) if len(equities) >= 2 else []
    sharpe = 0.0
    if len(returns) >= 2 and statistics.stdev(returns) > 0:
        sharpe = round(statistics.fmean(returns)
                       / statistics.stdev(returns)
                       * math.sqrt(periods_per_year), 4)
    rolling = rolling_sharpe(
        equities, window=min(168, max(2, len(equities) // 4)),
        periods_per_year=periods_per_year) if len(equities) >= 8 else []
    return {
        "simulated": True,
        "disclaimer": DISCLAIMER,
        "symbols": symbols,
        "weighting": weighting,
        "bars": bars,
        "initial_cash": cash0,
        "final_equity": round(equity, 4),
        "total_return_pct": round((equity / cash0 - 1) * 100, 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
        "sharpe": sharpe,
        "fees_paid": round(fees_paid, 4),
        "rebalances": rebalances,
        "halted": halted,
        "breaker_events": breaker_events,
        "target_vol": target_vol,
        "kelly_cap": kelly_cap,
        "drawdown_breaker_pct": drawdown_breaker_pct,
        "asset_buy_hold_pct": {
            name: round((closes[name][-1] / closes[name][0] - 1) * 100, 4)
            for name in symbols},
        "monthly_returns": monthly_returns(points),
        "rolling_sharpe": rolling,
        "correlation": correlation_matrix(closes),
        "points": points,
    }


# ------------------------------------------- strategy combo (multi-TF)
def _int_param(value: Any, name: str, *, minimum: int,
               maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not minimum <= value <= maximum:
        raise QuantResearchError(
            f"{name} must be an integer within "
            f"{minimum}..{maximum}")
    return value


def _trend_exposures(rows: list[Candle], source_bar: str,
                     trend_bar: str, fast: int,
                     slow: int) -> list[float]:
    """Higher-timeframe MA trend sign, known only after a bucket closes.

    A resampled bucket contributes its signal from the first base bar
    at/after the bucket's close time, so a still-forming higher-TF bar
    never repaints into earlier base bars (no lookahead).
    """
    if trend_bar == source_bar:
        closes = [c.close for c in rows]
        out: list[float] = []
        for index in range(len(rows)):
            if index + 1 < slow:
                out.append(0.0)
                continue
            fast_ma = statistics.fmean(closes[index + 1 - fast:index + 1])
            slow_ma = statistics.fmean(closes[index + 1 - slow:index + 1])
            out.append(1.0 if fast_ma > slow_ma
                       else -1.0 if fast_ma < slow_ma else 0.0)
        return out
    buckets = resample_candles(rows, source_bar, trend_bar)
    ratio = BAR_MINUTES[trend_bar] // BAR_MINUTES[source_bar]
    bucket_ms = BAR_MINUTES[trend_bar] * 60_000
    signals: list[tuple[int, float]] = []  # (known_from_ts, exposure)
    closes = [c.close for c in buckets]
    for index, bucket in enumerate(buckets):
        if index + 1 < slow:
            exposure = 0.0
        else:
            fast_ma = statistics.fmean(closes[index + 1 - fast:index + 1])
            slow_ma = statistics.fmean(closes[index + 1 - slow:index + 1])
            exposure = (1.0 if fast_ma > slow_ma
                        else -1.0 if fast_ma < slow_ma else 0.0)
        known_from = bucket.ts + (bucket_ms if _is_ms_ts(bucket.ts)
                                  else ratio)
        signals.append((known_from, exposure))
    out = []
    cursor = 0
    current = 0.0
    for candle in rows:
        while cursor < len(signals) and signals[cursor][0] <= candle.ts:
            current = signals[cursor][1]
            cursor += 1
        out.append(current)
    return out


def _mean_reversion_exposures(closes: list[float], window: int,
                              entry_z: float) -> list[float]:
    """Fade z-score extremes: exposure = clamp(-z/entry_z, -1, 1).

    Uses only closes up to and including the current bar; a deadband
    (|z| < 0.5) keeps the sleeve flat near the mean to limit churn.
    """
    out: list[float] = []
    for index in range(len(closes)):
        if index + 1 < window:
            out.append(0.0)
            continue
        sample = closes[index + 1 - window:index + 1]
        deviation = statistics.pstdev(sample)
        if deviation == 0:
            out.append(0.0)
            continue
        z_score = (closes[index] - statistics.fmean(sample)) / deviation
        if abs(z_score) < 0.5:
            out.append(0.0)
        else:
            # Quantize to 0.1 steps so tiny z wiggles do not churn
            # fees every bar.
            raw = max(-1.0, min(1.0, -z_score / entry_z))
            out.append(round(raw * 10) / 10)
    return out


def run_strategy_combo_backtest(
        candles: Sequence[Candle], *,
        source_bar: str = "1H", trend_bar: str = "4H",
        trend_weight: float = 0.6, mean_reversion_weight: float = 0.4,
        trend_fast: int = 3, trend_slow: int = 8,
        mean_reversion_window: int = 20, mean_reversion_entry_z: float = 2.0,
        initial_cash: float = 10_000.0, fee_rate: float = 0.0005,
        slippage_bps: float = 2.0,
        periods_per_year: float = 8760.0) -> dict[str, Any]:
    """Trend + mean-reversion sleeve combination, simulated locally.

    The trend sleeve follows a moving-average sign on a coarser
    timeframe (complete buckets only); the mean-reversion sleeve fades
    z-score extremes on the base timeframe.  Sleeve weights are fixed
    capital allocations summing to at most 1 (remainder is cash, never
    levered).  Exposure decided at bar *i* earns the *i -> i+1* return;
    exposure changes pay fee + slippage.  Pure simulation: no network,
    no credentials, no real-order path.
    """
    if source_bar not in BAR_MINUTES or trend_bar not in BAR_MINUTES:
        raise QuantResearchError(
            f"bar must be one of {sorted(BAR_MINUTES)}")
    if BAR_MINUTES[trend_bar] < BAR_MINUTES[source_bar] \
            or BAR_MINUTES[trend_bar] % BAR_MINUTES[source_bar]:
        raise QuantResearchError(
            "trend bar must be the source bar or an integer multiple")
    trend_w = _finite(trend_weight, "trend_weight")
    mr_w = _finite(mean_reversion_weight, "mean_reversion_weight")
    if trend_w < 0 or mr_w < 0 or trend_w + mr_w <= 0 \
            or trend_w + mr_w > 1.0 + 1e-9:
        raise QuantResearchError(
            "sleeve weights must be >= 0 and sum to within (0, 1]")
    fast = _int_param(trend_fast, "trend_fast", minimum=1, maximum=500)
    slow = _int_param(trend_slow, "trend_slow", minimum=2, maximum=1000)
    if fast >= slow:
        raise QuantResearchError("trend_fast must be < trend_slow")
    mr_window = _int_param(mean_reversion_window,
                           "mean_reversion_window",
                           minimum=5, maximum=1000)
    entry_z = _finite(mean_reversion_entry_z, "mean_reversion_entry_z")
    if not 0.5 <= entry_z <= 10:
        raise QuantResearchError(
            "mean_reversion_entry_z must be within 0.5..10")
    cash0 = _finite(initial_cash, "initial_cash")
    if cash0 <= 0:
        raise QuantResearchError("initial_cash must be positive")
    fee = _finite(fee_rate, "fee_rate")
    slippage = _finite(slippage_bps, "slippage_bps") / 10_000.0
    if fee < 0 or slippage < 0 or fee + slippage >= 1:
        raise QuantResearchError("fee/slippage out of range")
    periods = _finite(periods_per_year, "periods_per_year")
    if periods <= 0:
        raise QuantResearchError("periods_per_year must be positive")

    rows = _validate_candles(candles, minimum=30)
    closes = [c.close for c in rows]
    trend = _trend_exposures(rows, source_bar, trend_bar, fast, slow)
    mean_rev = _mean_reversion_exposures(closes, mr_window, entry_z)

    equity = cash0
    peak = equity
    max_drawdown = 0.0
    fees_paid = 0.0
    turnover_total = 0.0
    exposure_changes = 0
    previous_exposure = 0.0
    trend_contribution = 0.0
    mr_contribution = 0.0
    trend_returns: list[float] = []
    mr_returns: list[float] = []
    points: list[dict[str, Any]] = []

    for index, candle in enumerate(rows):
        exposure = trend_w * trend[index] + mr_w * mean_rev[index]
        exposure = max(-1.0, min(1.0, exposure))
        turnover = abs(exposure - previous_exposure)
        if turnover > 1e-12:
            cost = equity * turnover * (fee + slippage)
            equity -= cost
            fees_paid += cost
            turnover_total += turnover
            exposure_changes += 1
        previous_exposure = exposure
        peak = max(peak, equity)
        drawdown = (peak - equity) / peak if peak > 0 else 0.0
        max_drawdown = max(max_drawdown, drawdown)
        points.append({
            "index": index, "ts": candle.ts,
            "equity": round(equity, 4),
            "drawdown_pct": round(drawdown * 100, 4),
            "exposure": round(exposure, 4),
            "trend_exposure": round(trend_w * trend[index], 4),
            "mean_reversion_exposure": round(mr_w * mean_rev[index], 4),
        })
        if index + 1 < len(rows):
            asset_return = closes[index + 1] / closes[index] - 1
            trend_leg = trend_w * trend[index] * asset_return
            mr_leg = mr_w * mean_rev[index] * asset_return
            trend_contribution += trend_leg
            mr_contribution += mr_leg
            trend_returns.append(trend_leg)
            mr_returns.append(mr_leg)
            equity *= 1 + trend_leg + mr_leg
            if equity <= 0:  # unreachable at gross <= 1, fail closed
                raise QuantResearchError("simulated equity exhausted")

    equities = [point["equity"] for point in points]
    returns = log_returns(equities)
    sharpe = 0.0
    if len(returns) >= 2 and statistics.stdev(returns) > 0:
        sharpe = round(statistics.fmean(returns)
                       / statistics.stdev(returns)
                       * math.sqrt(periods), 4)
    sleeve_correlation: float | None = None
    if len(trend_returns) >= 3 \
            and statistics.pstdev(trend_returns) > 0 \
            and statistics.pstdev(mr_returns) > 0:
        sleeve_correlation = round(max(-1.0, min(1.0,
            statistics.covariance(trend_returns, mr_returns)
            / (statistics.stdev(trend_returns)
               * statistics.stdev(mr_returns)))), 4)
    gross = [abs(point["exposure"]) for point in points]
    decay_window = min(168, max(10, len(equities) // 4))
    return {
        "simulated": True,
        "disclaimer": DISCLAIMER,
        "source_bar": source_bar,
        "trend_bar": trend_bar,
        "bars": len(rows),
        "weights": {"trend": round(trend_w, 4),
                    "mean_reversion": round(mr_w, 4),
                    "cash": round(max(0.0, 1.0 - trend_w - mr_w), 4)},
        "initial_cash": cash0,
        "final_equity": round(equity, 4),
        "total_return_pct": round((equity / cash0 - 1) * 100, 4),
        "buy_hold_pct": round((closes[-1] / closes[0] - 1) * 100, 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
        "sharpe": sharpe,
        "fees_paid": round(fees_paid, 4),
        "turnover": round(turnover_total, 4),
        "exposure_changes": exposure_changes,
        "avg_gross_exposure": round(statistics.fmean(gross), 4),
        "max_gross_exposure": round(max(gross), 4),
        "sleeve_contribution_pct_points": {
            "trend": round(trend_contribution * 100, 4),
            "mean_reversion": round(mr_contribution * 100, 4),
        },
        "sleeve_return_correlation": sleeve_correlation,
        "monthly_returns": monthly_returns(points),
        "decay": detect_strategy_decay(equities, window=decay_window,
                                       periods_per_year=periods),
        "points": points,
    }


# ------------------------------------------------------------ risk budget
def risk_budget_report(
        equity: float, allocations: Sequence[Mapping[str, Any]], *,
        target_vol: float | None = None, max_gross: float = 1.0,
        max_single_weight: float = 0.5,
        daily_loss_limit_pct: float = 2.0,
        drawdown_limit_pct: float = 10.0) -> dict[str, Any]:
    """Risk-budget and position-sizing advice (simulation only).

    Each allocation is ``{name, weight, volatility}`` with a signed
    weight (long/short) and annualized volatility.  Portfolio vol is
    approximated conservatively as the gross-weighted sum of sleeve
    vols (perfect-correlation assumption, labelled as such).  The
    suggested scale only ever reduces exposure (never increases it)
    to satisfy target vol / gross / single-name caps, and per-sleeve
    loss budgets are split by risk contribution.  Advice only: this
    never places or authorizes a real order.
    """
    capital = _finite(equity, "equity")
    if capital <= 0:
        raise QuantResearchError("equity must be positive")
    gross_cap = _finite(max_gross, "max_gross")
    single_cap = _finite(max_single_weight, "max_single_weight")
    if not 0 < gross_cap <= 4 or not 0 < single_cap <= 1:
        raise QuantResearchError("max_gross/max_single_weight out of range")
    daily_pct = _finite(daily_loss_limit_pct, "daily_loss_limit_pct")
    drawdown_pct = _finite(drawdown_limit_pct, "drawdown_limit_pct")
    if not 0 < daily_pct < 100 or not 0 < drawdown_pct < 100:
        raise QuantResearchError("loss limits must be within (0, 100)")
    vol_target: float | None = None
    if target_vol is not None:
        vol_target = _finite(target_vol, "target_vol")
        if vol_target <= 0:
            raise QuantResearchError("target_vol must be positive")
    rows = list(allocations)
    if not rows or len(rows) > MAX_ASSETS:
        raise QuantResearchError(
            f"allocations must contain 1..{MAX_ASSETS} entries")
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in rows:
        if not isinstance(entry, Mapping):
            raise QuantResearchError("each allocation must be a mapping")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip() \
                or len(name) > 64 \
                or any(ord(ch) < 32 for ch in name):
            raise QuantResearchError("allocation name is invalid")
        name = name.strip()
        if name in seen:
            raise QuantResearchError(f"duplicate allocation: {name}")
        seen.add(name)
        weight = _finite(entry.get("weight"), f"weight[{name}]")
        if not -1.0 <= weight <= 1.0:
            raise QuantResearchError("weights must be within [-1, 1]")
        vol = _finite(entry.get("volatility"), f"volatility[{name}]")
        if vol <= 0:
            raise QuantResearchError("volatilities must be positive")
        parsed.append({"name": name, "weight": weight,
                       "volatility": vol})

    gross = sum(abs(row["weight"]) for row in parsed)
    net = sum(row["weight"] for row in parsed)
    portfolio_vol = sum(abs(row["weight"]) * row["volatility"]
                        for row in parsed)
    warnings: list[str] = []
    if gross > gross_cap:
        warnings.append("gross_exposure_above_cap")
    if any(abs(row["weight"]) > single_cap for row in parsed):
        warnings.append("single_weight_above_cap")
    if vol_target is not None and portfolio_vol > vol_target:
        warnings.append("portfolio_vol_above_target")
    if gross == 0:
        warnings.append("no_exposure")

    scale = 1.0
    if gross > 0:
        scale = min(scale, gross_cap / gross)
    largest = max(abs(row["weight"]) for row in parsed)
    if largest > 0:
        scale = min(scale, single_cap / largest)
    if vol_target is not None and portfolio_vol > 0:
        scale = min(scale, vol_target / portfolio_vol)
    scale = max(0.0, min(1.0, scale))  # advice only ever reduces

    daily_budget = capital * daily_pct / 100.0
    drawdown_budget = capital * drawdown_pct / 100.0
    sleeves = []
    for row in parsed:
        risk = abs(row["weight"]) * row["volatility"]
        contribution = risk / portfolio_vol if portfolio_vol > 0 else 0.0
        suggested = row["weight"] * scale
        sleeves.append({
            "name": row["name"],
            "weight": round(row["weight"], 4),
            "volatility": round(row["volatility"], 4),
            "notional": round(capital * row["weight"], 4),
            "risk_contribution_pct": round(contribution * 100, 4),
            "suggested_weight": round(suggested, 4),
            "suggested_notional": round(capital * suggested, 4),
            "daily_loss_budget": round(daily_budget * contribution, 4),
            "drawdown_loss_budget": round(
                drawdown_budget * contribution, 4),
        })
    return {
        "simulated": True,
        "disclaimer": DISCLAIMER,
        "equity": capital,
        "gross_exposure": round(gross, 4),
        "net_exposure": round(net, 4),
        "cash_weight": round(max(0.0, 1.0 - gross), 4),
        "portfolio_vol_approx": round(portfolio_vol, 4),
        "portfolio_vol_note": "gross-weighted sleeve vols "
                              "(perfect-correlation approximation)",
        "target_vol": vol_target,
        "max_gross": gross_cap,
        "max_single_weight": single_cap,
        "daily_loss_limit_pct": daily_pct,
        "daily_loss_budget": round(daily_budget, 4),
        "drawdown_limit_pct": drawdown_pct,
        "drawdown_loss_budget": round(drawdown_budget, 4),
        "suggested_scale": round(scale, 4),
        "suggested_gross_exposure": round(gross * scale, 4),
        "status": ("reduce_recommended" if scale < 1.0
                   else "within_budget"),
        "warnings": warnings,
        "sleeves": sleeves,
        "note": "仓位建议仅供模拟研究，只降不升、不构成投资建议，"
                "不构成下单授权。",
    }


# ------------------------------------------------------- decay detection
def _segment_metrics(returns: list[float],
                     periods: float) -> dict[str, Any]:
    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0
    for value in returns:
        equity *= math.exp(value)
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)
    deviation = statistics.stdev(returns) if len(returns) >= 2 else 0.0
    sharpe = (statistics.fmean(returns) / deviation * math.sqrt(periods)
              if deviation > 0 else 0.0)
    sharpe = max(-100.0, min(100.0, sharpe))  # bound degenerate curves
    wins = sum(1 for value in returns if value > 0)
    return {
        "bars": len(returns),
        "return_pct": round((equity - 1) * 100, 4),
        "mean_log_return": round(statistics.fmean(returns), 8),
        "sharpe": round(sharpe, 4),
        "win_rate_pct": round(wins / len(returns) * 100, 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
    }


def detect_strategy_decay(
        equities: Sequence[float], *, window: int = 168,
        baseline_window: int | None = None, min_sharpe: float = 0.0,
        max_drawdown_pct: float = 15.0, decay_ratio: float = 0.5,
        periods_per_year: float = 8760.0) -> dict[str, Any]:
    """Rolling-performance decay detection over an equity curve.

    Compares the most recent ``window`` returns with the opening
    baseline window (mean return decay, Sharpe below floor, negative
    recent return, drawdown breach) and scans rolling Sharpe/drawdown
    for first crossings.  Output is an alert report for human review
    only — it never pauses, resizes or trades anything by itself.
    """
    recent_window = _int_param(window, "window", minimum=5,
                               maximum=10_000)
    base_window = recent_window if baseline_window is None else _int_param(
        baseline_window, "baseline_window", minimum=5, maximum=10_000)
    sharpe_floor = _finite(min_sharpe, "min_sharpe")
    drawdown_limit = _finite(max_drawdown_pct, "max_drawdown_pct")
    if not 0 < drawdown_limit < 100:
        raise QuantResearchError("max_drawdown_pct must be within (0, 100)")
    ratio = _finite(decay_ratio, "decay_ratio")
    if not 0 <= ratio <= 1:
        raise QuantResearchError("decay_ratio must be within [0, 1]")
    periods = _finite(periods_per_year, "periods_per_year")
    if periods <= 0:
        raise QuantResearchError("periods_per_year must be positive")
    values = [_finite(v, "equity") for v in equities]
    if len(values) > MAX_CANDLES:
        raise QuantResearchError(f"equity count exceeds {MAX_CANDLES}")
    if any(v <= 0 for v in values):
        raise QuantResearchError("equities must be positive")
    returns = [math.log(values[i] / values[i - 1])
               for i in range(1, len(values))]
    if len(returns) < base_window + recent_window:
        return {
            "simulated": True, "disclaimer": DISCLAIMER,
            "status": "insufficient_data",
            "window": recent_window, "baseline_window": base_window,
            "returns_available": len(returns),
            "alerts": [],
            "recommendation": "collect_more_simulated_data",
            "note": "样本不足，不下失效结论；仅模拟监控，不自动动作。",
        }

    baseline = _segment_metrics(returns[:base_window], periods)
    recent = _segment_metrics(returns[-recent_window:], periods)
    alerts: list[dict[str, Any]] = []

    def alert(code: str, severity: str, detail: str,
              index: int | None = None) -> None:
        entry: dict[str, Any] = {"code": code, "severity": severity,
                                 "detail": detail}
        if index is not None:
            entry["index"] = index
        alerts.append(entry)

    if recent["sharpe"] < sharpe_floor:
        alert("recent_sharpe_below_floor", "warning",
              f"recent Sharpe {recent['sharpe']} < floor {sharpe_floor}")
    if baseline["mean_log_return"] > 0 and recent["mean_log_return"] \
            < baseline["mean_log_return"] * ratio:
        alert("mean_return_decay", "warning",
              "recent mean return below "
              f"{ratio:.0%} of baseline mean return")
    if recent["return_pct"] < 0:
        alert("recent_negative_return", "warning",
              f"recent window return {recent['return_pct']}%")
    if recent["max_drawdown_pct"] >= drawdown_limit:
        alert("recent_drawdown_breach", "critical",
              f"recent max drawdown {recent['max_drawdown_pct']}% "
              f">= limit {drawdown_limit}%")
    if recent["win_rate_pct"] + 15 < baseline["win_rate_pct"]:
        alert("win_rate_drop", "info",
              f"win rate {baseline['win_rate_pct']}% -> "
              f"{recent['win_rate_pct']}%")

    rolling = rolling_sharpe(values, window=recent_window,
                             periods_per_year=periods)
    was_above = False
    for index, value in enumerate(rolling):
        if value is None:
            continue
        if value >= sharpe_floor:
            was_above = True
        elif was_above:
            alert("rolling_sharpe_crossed_below_floor", "warning",
                  f"rolling Sharpe crossed below {sharpe_floor}",
                  index=index)
            break
    peak = values[0]
    for index, value in enumerate(values):
        peak = max(peak, value)
        if peak > 0 and (peak - value) / peak * 100 >= drawdown_limit:
            alert("drawdown_limit_first_breach", "critical",
                  f"equity drawdown reached {drawdown_limit}% limit",
                  index=index)
            break

    codes = {entry["code"] for entry in alerts}
    if "recent_drawdown_breach" in codes or (
            "recent_sharpe_below_floor" in codes
            and codes & {"mean_return_decay", "recent_negative_return"}):
        status = "decayed"
        recommendation = "pause_and_review_simulated_strategy"
    elif alerts:
        status = "watch"
        recommendation = "reduce_and_review_simulated_strategy"
    else:
        status = "healthy"
        recommendation = "continue_monitoring"
    return {
        "simulated": True,
        "disclaimer": DISCLAIMER,
        "status": status,
        "window": recent_window,
        "baseline_window": base_window,
        "returns_available": len(returns),
        "baseline": baseline,
        "recent": recent,
        "alerts": alerts,
        "recommendation": recommendation,
        "note": "失效检测仅告警供人工复核，不自动暂停/调仓/下单；"
                "模拟结果非实盘验证。",
    }
