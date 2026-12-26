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

R4 安全审计修复：滚动夏普/趋势/均值回归改 O(n) 前缀和滑动
窗口（运算预算有界）；重采样桶内时间戳间距严格校验（稀疏/
间隙桶丢弃）、趋势信号最大存活期、均值回归窗口时间连续性；
极端输入派生量有限性校验/封顶，candle ts 须 int 拒 bool，
价格有限且有界；risk-budget 名称归一去重、杠杆>1 默认拒绝、
建议值向下舍入、拒未知字段/字符串数字。
"""
from __future__ import annotations

import math
import statistics
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from xg_platform.paper_trading import Candle

DISCLAIMER = "模拟结果，非实盘、非投资建议；历史模拟不代表未来收益。"
MAX_CANDLES = 100_000
MAX_ASSETS = 16
MAX_TOTAL_CANDLES = 400_000     # 多资产合计根数上限
MAX_PRICE = 1e15
MIN_PRICE = 1e-12
MAX_EQUITY = 1e15
MAX_INITIAL_CASH = 1e12
MAX_VOLATILITY = 100.0
MAX_OPERATION_BUDGET = 20_000_000  # n*window 类运算预算
MAX_TS_MS = 4_102_444_800_000   # 2100-01-01 UTC ms
_BIDI_CHARS = frozenset(
    "‪‫‬‭‮⁦⁧⁨⁩‎‏؜﻿")


def _has_forbidden_text(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch in _BIDI_CHARS
               for ch in value)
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
    # 字符串数字/bool 一律拒绝：数值参数须为真数值类型。
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QuantResearchError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise QuantResearchError(
            f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise QuantResearchError(f"{name} must be a finite number")
    return number


def _derived(value: float, name: str, *,
             cap: float = 1e18) -> float:
    """派生量有限性校验/封顶：溢出拒绝，超大封顶。"""
    if not math.isfinite(value):
        raise QuantResearchError(f"{name} overflowed finite range")
    return max(-cap, min(cap, value))


def _validate_name(value: Any, name: str = "name") -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value) > 64 or _has_forbidden_text(value):
        raise QuantResearchError(f"{name} is invalid")
    return value.strip()


def _name_key(value: str) -> str:
    """名称归一键：NFKC+casefold+空白折叠（去重用）。"""
    return " ".join(
        unicodedata.normalize("NFKC", value).casefold().split())


def _validate_candles(candles: Sequence[Candle], *,
                      minimum: int = 2) -> list[Candle]:
    rows = list(candles)
    if len(rows) < minimum:
        raise QuantResearchError(f"at least {minimum} candles required")
    if len(rows) > MAX_CANDLES:
        raise QuantResearchError(f"candle count exceeds {MAX_CANDLES}")
    previous: int | None = None
    ms_mode: bool | None = None
    for candle in rows:
        # ts 须 int（拒 bool/float/str），合成索引与 ms epoch
        # 不得混排，中间歧义区间与未来超界一律拒绝。
        if type(candle.ts) is not int or candle.ts < 0 \
                or candle.ts > MAX_TS_MS \
                or 10 ** 9 < candle.ts <= 10 ** 11:
            raise QuantResearchError("candle timestamp is invalid")
        is_ms = candle.ts > 10 ** 11
        if ms_mode is None:
            ms_mode = is_ms
        elif ms_mode != is_ms:
            raise QuantResearchError(
                "candle timestamps mix synthetic and ms epochs")
        values = (candle.open, candle.high, candle.low, candle.close)
        if any(isinstance(v, bool)
               or not isinstance(v, (int, float))
               or not math.isfinite(float(v))
               or not MIN_PRICE <= float(v) <= MAX_PRICE
               for v in values):
            raise QuantResearchError(
                "candle prices must be positive/finite/bounded")
        if candle.high < max(candle.open, candle.close) \
                or candle.low > min(candle.open, candle.close) \
                or candle.high < candle.low:
            raise QuantResearchError("candle OHLC values are inconsistent")
        if previous is not None and candle.ts <= previous:
            raise QuantResearchError(
                "candles must be strictly ascending by timestamp")
        previous = candle.ts
    return rows


def _bar_step(rows: list[Candle], bar: str) -> float:
    """相邻 K 线期望时间步长（ms 或合成小时索引单位）。"""
    minutes = BAR_MINUTES[bar]
    if rows and _is_ms_ts(rows[0].ts):
        return float(minutes * 60_000)
    if minutes < 60 or minutes % 60:
        raise QuantResearchError(
            "synthetic hourly candles only support 1H/4H/1D bars")
    return minutes / 60.0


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
    source_step = _bar_step(rows, source_bar)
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
        # 桶内间距校验：时间戳须为 start + k*source_step 的
        # 连续序列。稀疏/间隙桶（根数够但时间不连续）一律
        # 丢弃，防把跨数日数据伪装成一根完整高周期 K 线；
        # drop_incomplete=False 只放行从桶首开始的连续尾桶。
        contiguous = all(
            candle.ts == start + offset * source_step
            for offset, candle in enumerate(group))
        if not contiguous or len(group) > ratio:
            continue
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
    target_list = list(targets)
    if not target_list or len(target_list) > len(BAR_MINUTES) \
            or len(set(target_list)) != len(target_list):
        raise QuantResearchError("targets must be unique bars")
    result: dict[str, list[Candle]] = {}
    for target in target_list:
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
    names = [_validate_name(name, "asset name") for name in series]
    if len({_name_key(name) for name in names}) != len(names):
        raise QuantResearchError("duplicate asset name after "
                                 "normalization")
    if sum(len(rows) for rows in series.values()) > MAX_TOTAL_CANDLES:
        raise QuantResearchError(
            f"total candle count exceeds {MAX_TOTAL_CANDLES}")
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
    if len(closes) > MAX_CANDLES:
        raise QuantResearchError(f"close count exceeds {MAX_CANDLES}")
    values = [_finite(v, "close") for v in closes]
    if any(not MIN_PRICE <= v <= MAX_PRICE for v in values):
        raise QuantResearchError("closes must be positive/bounded")
    return [_derived(math.log(values[i] / values[i - 1]),
                      "log return", cap=100.0)
            for i in range(1, len(values))]


def realized_volatility(closes: Sequence[float], *,
                        periods_per_year: float = 8760.0) -> float:
    """Annualized stdev of log returns over the supplied window."""
    periods = _finite(periods_per_year, "periods_per_year")
    if not 0 < periods <= 1_000_000:
        raise QuantResearchError("periods_per_year out of range")
    returns = log_returns(closes)
    if len(returns) < 2:
        raise QuantResearchError("at least 3 closes are required")
    return _derived(statistics.stdev(returns) * math.sqrt(periods),
                    "realized volatility", cap=MAX_VOLATILITY * 10)


def volatility_target_weight(target_vol: float, realized_vol: float, *,
                             max_weight: float = 1.0) -> float:
    """Exposure weight so portfolio vol tracks ``target_vol``.

    ``weight = clamp(target / realized, 0, max_weight)``; never
    leverages past ``max_weight`` when realized vol is tiny.
    """
    target = _finite(target_vol, "target_vol")
    realized = _finite(realized_vol, "realized_vol")
    cap = _finite(max_weight, "max_weight")
    if not 0 < target <= MAX_VOLATILITY \
            or not 0 < realized <= MAX_VOLATILITY * 10:
        raise QuantResearchError("volatility inputs out of range")
    if not 0 < cap <= 1.0:
        raise QuantResearchError(
            "max_weight must be within (0, 1] (no leverage)")
    return min(cap, _derived(target / realized, "vol weight"))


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
    if not 0 < win <= 1e12 or not 0 < loss <= 1e12:
        raise QuantResearchError("avg_win/avg_loss out of range")
    if not 0 < frac <= 1 or not 0 < limit <= 1:
        raise QuantResearchError("fraction/cap must be within (0, 1]")
    ratio = _derived(win / loss, "kelly payoff ratio", cap=1e15)
    if ratio <= 0:
        raise QuantResearchError("kelly payoff ratio out of range")
    full = p - (1.0 - p) / ratio
    if full <= 0:
        return 0.0
    return min(limit, full * frac)


def equal_weights(symbols: Sequence[str]) -> dict[str, float]:
    names = [_validate_name(name, "symbol") for name in symbols]
    if not names or len(names) > MAX_ASSETS:
        raise QuantResearchError(
            f"symbol count must be within 1..{MAX_ASSETS}")
    if len({_name_key(name) for name in names}) != len(names):
        raise QuantResearchError("duplicate symbol after normalization")
    return {name: 1.0 / len(names) for name in names}


def risk_parity_weights(volatilities: Mapping[str, float]
                        ) -> dict[str, float]:
    """Inverse-volatility weights (equal risk contribution approx.)."""
    if not volatilities or len(volatilities) > MAX_ASSETS:
        raise QuantResearchError(
            f"asset count must be within 1..{MAX_ASSETS}")
    inverse: dict[str, float] = {}
    seen: set[str] = set()
    for raw_name, vol in volatilities.items():
        name = _validate_name(raw_name, "asset name")
        if _name_key(name) in seen:
            raise QuantResearchError(
                "duplicate asset after normalization")
        seen.add(_name_key(name))
        value = _finite(vol, f"volatility[{name}]")
        if not 0 < value <= MAX_VOLATILITY * 10:
            raise QuantResearchError("volatilities out of range")
        inverse[name] = _derived(1.0 / value, "inverse volatility")
    total = sum(inverse.values())
    if not math.isfinite(total) or total <= 0:
        raise QuantResearchError("inverse volatility overflow")
    return {name: value / total for name, value in inverse.items()}


# ------------------------------------------------------------ report pieces
def monthly_returns(points: Sequence[Mapping[str, Any]]
                    ) -> list[dict[str, Any]]:
    """Calendar-month returns from equity points (ts + equity)."""
    rows = list(points)
    if len(rows) > MAX_CANDLES:
        raise QuantResearchError(f"point count exceeds {MAX_CANDLES}")
    if len(rows) < 2:
        return []
    by_month: dict[str, dict[str, Any]] = {}
    previous_equity: float | None = None
    for point in rows:
        if not isinstance(point, Mapping) \
                or type(point.get("ts")) is not int \
                or not 0 <= point["ts"] <= MAX_TS_MS:
            raise QuantResearchError("equity point ts must be int")
        equity = _finite(point["equity"], "equity")
        if not MIN_PRICE <= equity <= MAX_EQUITY:
            raise QuantResearchError("equity must be positive/bounded")
        moment = _ts_datetime(point["ts"])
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
            "return_pct": round(_derived(
                (end / start - 1) * 100, "monthly return",
                cap=1e12), 4),
            "start_equity": round(start, 4),
            "end_equity": round(end, 4),
            "points": entry["points"],
        })
    return out


def rolling_sharpe(equities: Sequence[float], *, window: int = 168,
                   periods_per_year: float = 8760.0) -> list[float | None]:
    """Annualized Sharpe over each trailing ``window`` of returns.

    O(n) 前缀和（收益与平方和），不再每窗重算 stdev。
    """
    if type(window) is not int or not 2 <= window <= MAX_CANDLES:
        raise QuantResearchError("window out of range")
    periods = _finite(periods_per_year, "periods_per_year")
    if not 0 < periods <= 1_000_000:
        raise QuantResearchError("periods_per_year out of range")
    if len(equities) > MAX_CANDLES:
        raise QuantResearchError(f"equity count exceeds {MAX_CANDLES}")
    values = [_finite(v, "equity") for v in equities]
    if any(not MIN_PRICE <= v <= MAX_EQUITY for v in values):
        raise QuantResearchError("equities must be positive/bounded")
    returns = [_derived(math.log(values[i] / values[i - 1]),
                         "log return", cap=100.0)
               for i in range(1, len(values))]
    prefix = [0.0]
    prefix_sq = [0.0]
    for value in returns:
        prefix.append(prefix[-1] + value)
        prefix_sq.append(prefix_sq[-1] + value * value)
    out: list[float | None] = [None] * len(values)
    scale = math.sqrt(periods)
    for end in range(window, len(returns) + 1):
        total = prefix[end] - prefix[end - window]
        total_sq = prefix_sq[end] - prefix_sq[end - window]
        variance = (total_sq - total * total / window) / (window - 1)
        if variance <= 0:
            out[end] = 0.0
        else:
            sharpe = (total / window) / math.sqrt(variance) * scale
            out[end] = round(_derived(sharpe, "rolling sharpe",
                                      cap=1000.0), 4)
    return out


def correlation_matrix(series: Mapping[str, Sequence[float]]
                       ) -> dict[str, dict[str, float | None]]:
    """Pearson correlation of log returns between aligned close series."""
    if not series or len(series) > MAX_ASSETS:
        raise QuantResearchError(
            f"series count must be within 1..{MAX_ASSETS}")
    returns = {_validate_name(name, "series name"): log_returns(closes)
               for name, closes in series.items()}
    lengths = {len(values) for values in returns.values()}
    if len(lengths) != 1:
        raise QuantResearchError(
            "series must share the same length (>= 3 closes)")
    length = lengths.pop()
    if length < 2:
        raise QuantResearchError(
            "series must share the same length (>= 3 closes)")
    if len(returns) ** 2 * length > MAX_OPERATION_BUDGET:
        raise QuantResearchError("correlation operation budget exceeded")
    stats = {name: (statistics.fmean(values),
                    statistics.stdev(values))
             for name, values in returns.items()}
    matrix: dict[str, dict[str, float | None]] = {}
    for left, left_returns in returns.items():
        row: dict[str, float | None] = {}
        left_mean, left_dev = stats[left]
        for right, right_returns in returns.items():
            if left == right:
                row[right] = 1.0
                continue
            right_mean, right_dev = stats[right]
            if left_dev == 0 or right_dev == 0:
                row[right] = None
                continue
            covariance = sum(
                (a - left_mean) * (b - right_mean)
                for a, b in zip(left_returns, right_returns)
            ) / (length - 1)
            row[right] = round(
                max(-1.0, min(1.0, _derived(
                    covariance / (left_dev * right_dev),
                    "correlation", cap=10.0))),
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
    if type(rebalance_every) is not int \
            or not 1 <= rebalance_every <= 10_000 \
            or type(vol_lookback) is not int \
            or not 3 <= vol_lookback <= 1000:
        raise QuantResearchError(
            "rebalance_every/vol_lookback out of range")
    cash0 = _finite(initial_cash, "initial_cash")
    if not 0 < cash0 <= MAX_INITIAL_CASH:
        raise QuantResearchError("initial_cash out of range")
    fee = _finite(fee_rate, "fee_rate")
    slippage_bps_value = _finite(slippage_bps, "slippage_bps")
    if not 0 <= fee < 1 or not 0 <= slippage_bps_value <= 10_000:
        raise QuantResearchError("fee/slippage out of range")
    slippage = slippage_bps_value / 10_000.0
    if fee + slippage >= 1:
        raise QuantResearchError("fee/slippage out of range")
    periods = _finite(periods_per_year, "periods_per_year")
    if not 0 < periods <= 1_000_000:
        raise QuantResearchError("periods_per_year out of range")
    if target_vol is not None and not 0 < _finite(
            target_vol, "target_vol") <= MAX_VOLATILITY:
        raise QuantResearchError("target_vol out of range")
    if kelly_cap is not None \
            and not 0 < _finite(kelly_cap, "kelly_cap") <= 1:
        raise QuantResearchError("kelly_cap must be within (0, 1]")
    if drawdown_breaker_pct is not None and not 0 < _finite(
            drawdown_breaker_pct, "drawdown_breaker_pct") < 100:
        raise QuantResearchError(
            "drawdown_breaker_pct must be within (0, 100)")

    aligned = align_candles(series)
    symbols = sorted(aligned)
    closes = {name: [float(c.close) for c in aligned[name]]
              for name in symbols}
    stamps = [c.ts for c in aligned[symbols[0]]]
    bars = len(stamps)
    if bars * len(symbols) > MAX_OPERATION_BUDGET:
        raise QuantResearchError("portfolio operation budget exceeded")
    # 滚动波动 O(n) 前缀和：每资产对数收益前缀/平方前缀，
    # 调仓时 O(1) 取窗，不再每窗重算 realized_volatility。
    vol_prefix: dict[str, tuple[list[float], list[float]]] = {}
    for name in symbols:
        prefix, prefix_sq = [0.0], [0.0]
        for value in log_returns(closes[name]):
            prefix.append(prefix[-1] + value)
            prefix_sq.append(prefix_sq[-1] + value * value)
        vol_prefix[name] = (prefix, prefix_sq)

    def trailing_vol(name: str, index: int) -> float:
        # closes[index-lookback:index] 的对数收益共 lookback-1 个，
        # 在收益前缀中对应 [index-lookback, index-1)。
        prefix, prefix_sq = vol_prefix[name]
        count = vol_lookback - 1
        if count < 2:
            return 0.0
        total = prefix[index - 1] - prefix[index - vol_lookback]
        total_sq = prefix_sq[index - 1] \
            - prefix_sq[index - vol_lookback]
        variance = (total_sq - total * total / count) / (count - 1)
        if variance <= 0:
            return 0.0
        return _derived(math.sqrt(variance) * math.sqrt(periods),
                        "trailing volatility",
                        cap=MAX_VOLATILITY * 10)

    def target_weights(index: int) -> dict[str, float]:
        # Trailing window ending at the previous bar: no lookahead.
        if weighting == "equal" or index < vol_lookback:
            weights = equal_weights(symbols)
        else:
            vols = {name: trailing_vol(name, index)
                    for name in symbols}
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
            asset_vols = [trailing_vol(name, index)
                          for name in symbols]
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
            equity *= 1 + _derived(bar_return, "bar return",
                                   cap=1e12)
            if not math.isfinite(equity) or equity < 0 \
                    or equity > MAX_EQUITY:
                raise QuantResearchError(
                    "simulated equity overflowed finite range")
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

    equities = [max(point["equity"], MIN_PRICE) for point in points]
    returns = log_returns(equities) if len(equities) >= 2 else []
    sharpe = 0.0
    if len(returns) >= 2 and statistics.stdev(returns) > 0:
        sharpe = round(_derived(
            statistics.fmean(returns) / statistics.stdev(returns)
            * math.sqrt(periods), "sharpe", cap=1000.0), 4)
    rolling = rolling_sharpe(
        equities, window=min(168, max(2, len(equities) // 4)),
        periods_per_year=periods) if len(equities) >= 8 else []
    return {
        "simulated": True,
        "disclaimer": DISCLAIMER,
        "symbols": symbols,
        "weighting": weighting,
        "bars": bars,
        "initial_cash": cash0,
        "final_equity": round(equity, 4),
        "total_return_pct": round(_derived(
            (equity / cash0 - 1) * 100, "total return",
            cap=1e12), 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
        "sharpe": sharpe,
        "fees_paid": round(_derived(fees_paid, "fees"), 4),
        "rebalances": rebalances,
        "halted": halted,
        "breaker_events": breaker_events,
        "target_vol": target_vol,
        "kelly_cap": kelly_cap,
        "drawdown_breaker_pct": drawdown_breaker_pct,
        "asset_buy_hold_pct": {
            name: round(_derived(
                (closes[name][-1] / closes[name][0] - 1) * 100,
                "buy hold return", cap=1e12), 4)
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


def _prefix_sums(values: list[float]) -> list[float]:
    prefix = [0.0]
    for value in values:
        prefix.append(prefix[-1] + value)
    return prefix


def _trend_exposures(rows: list[Candle], source_bar: str,
                     trend_bar: str, fast: int,
                     slow: int) -> list[float]:
    """Higher-timeframe MA trend sign, known only after a bucket closes.

    A resampled bucket contributes its signal from the first base bar
    at/after the bucket's close time, so a still-forming higher-TF bar
    never repaints into earlier base bars (no lookahead).  MA 用
    O(n) 前缀和；窗口内时间不连续（间隙）时信号为 0；信号
    最大存活一个趋势周期，间隙后过期信号自动失效。
    """
    source_step = _bar_step(rows, source_bar)
    if trend_bar == source_bar:
        closes = [float(c.close) for c in rows]
        prefix = _prefix_sums(closes)
        out: list[float] = []
        for index in range(len(rows)):
            if index + 1 < slow:
                out.append(0.0)
                continue
            # 窗口时间连续性：首尾跨度须恰 (slow-1)*step。
            if rows[index].ts - rows[index + 1 - slow].ts \
                    != (slow - 1) * source_step:
                out.append(0.0)
                continue
            fast_ma = (prefix[index + 1]
                       - prefix[index + 1 - fast]) / fast
            slow_ma = (prefix[index + 1]
                       - prefix[index + 1 - slow]) / slow
            out.append(1.0 if fast_ma > slow_ma
                       else -1.0 if fast_ma < slow_ma else 0.0)
        return out
    buckets = resample_candles(rows, source_bar, trend_bar)
    ratio = BAR_MINUTES[trend_bar] // BAR_MINUTES[source_bar]
    bucket_ms = BAR_MINUTES[trend_bar] * 60_000
    bucket_step = bucket_ms if buckets and _is_ms_ts(buckets[0].ts) \
        else ratio
    signals: list[tuple[int, float, float]] = []  # (known_from, expiry, exp)
    closes = [float(c.close) for c in buckets]
    prefix = _prefix_sums(closes)
    for index, bucket in enumerate(buckets):
        if index + 1 < slow:
            exposure = 0.0
        elif bucket.ts - buckets[index + 1 - slow].ts \
                != (slow - 1) * bucket_step:
            exposure = 0.0  # 桶序列有间隙，MA 窗口不连续
        else:
            fast_ma = (prefix[index + 1]
                       - prefix[index + 1 - fast]) / fast
            slow_ma = (prefix[index + 1]
                       - prefix[index + 1 - slow]) / slow
            exposure = (1.0 if fast_ma > slow_ma
                        else -1.0 if fast_ma < slow_ma else 0.0)
        known_from = bucket.ts + bucket_step
        signals.append((known_from, known_from + bucket_step,
                        exposure))
    out = []
    cursor = 0
    current = 0.0
    expiry: float | None = None
    for candle in rows:
        while cursor < len(signals) and signals[cursor][0] <= candle.ts:
            _known, expiry, current = signals[cursor]
            cursor += 1
        if expiry is not None and candle.ts >= expiry:
            current = 0.0  # 信号过期（间隙），不再沿用旧趋势
        out.append(current)
    return out


def _mean_reversion_exposures(rows: list[Candle], source_bar: str,
                              window: int,
                              entry_z: float) -> list[float]:
    """Fade z-score extremes: exposure = clamp(-z/entry_z, -1, 1).

    Uses only closes up to and including the current bar; a deadband
    (|z| < 0.5) keeps the sleeve flat near the mean to limit churn.
    O(n) 前缀和滑动窗口；窗口时间不连续（间隙）时不发信号。
    """
    closes = [float(c.close) for c in rows]
    step = _bar_step(rows, source_bar)
    prefix = _prefix_sums(closes)
    prefix_sq = _prefix_sums([value * value for value in closes])
    out: list[float] = []
    for index in range(len(closes)):
        if index + 1 < window:
            out.append(0.0)
            continue
        if rows[index].ts - rows[index + 1 - window].ts \
                != (window - 1) * step:
            out.append(0.0)
            continue
        total = prefix[index + 1] - prefix[index + 1 - window]
        total_sq = prefix_sq[index + 1] \
            - prefix_sq[index + 1 - window]
        mean = total / window
        variance = total_sq / window - mean * mean
        if variance <= 0:
            out.append(0.0)
            continue
        z_score = _derived((closes[index] - mean)
                           / math.sqrt(variance),
                           "z score", cap=1e6)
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
    if not 0 < cash0 <= MAX_INITIAL_CASH:
        raise QuantResearchError("initial_cash out of range")
    fee = _finite(fee_rate, "fee_rate")
    slippage_bps_value = _finite(slippage_bps, "slippage_bps")
    if not 0 <= fee < 1 or not 0 <= slippage_bps_value <= 10_000:
        raise QuantResearchError("fee/slippage out of range")
    slippage = slippage_bps_value / 10_000.0
    if fee + slippage >= 1:
        raise QuantResearchError("fee/slippage out of range")
    periods = _finite(periods_per_year, "periods_per_year")
    if not 0 < periods <= 1_000_000:
        raise QuantResearchError("periods_per_year out of range")

    rows = _validate_candles(candles, minimum=30)
    if len(rows) * max(slow, mr_window) > MAX_OPERATION_BUDGET:
        raise QuantResearchError("combo operation budget exceeded")
    closes = [float(c.close) for c in rows]
    trend = _trend_exposures(rows, source_bar, trend_bar, fast, slow)
    mean_rev = _mean_reversion_exposures(
        rows, source_bar, mr_window, entry_z)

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
            # 间隙跨越的收益不计入：信号在间隙后已过期，
            # 跨间隙价格跳变不属于任一袖套的持有期收益。
            step = _bar_step(rows, source_bar)
            if rows[index + 1].ts - candle.ts != step:
                trend_returns.append(0.0)
                mr_returns.append(0.0)
                continue
            asset_return = _derived(
                closes[index + 1] / closes[index] - 1,
                "asset return", cap=1e12)
            trend_leg = trend_w * trend[index] * asset_return
            mr_leg = mr_w * mean_rev[index] * asset_return
            trend_contribution += trend_leg
            mr_contribution += mr_leg
            trend_returns.append(trend_leg)
            mr_returns.append(mr_leg)
            equity *= 1 + trend_leg + mr_leg
            if not math.isfinite(equity) or equity <= 0 \
                    or equity > MAX_EQUITY:
                raise QuantResearchError(
                    "simulated equity exhausted/overflowed")

    equities = [max(point["equity"], MIN_PRICE) for point in points]
    returns = log_returns(equities)
    sharpe = 0.0
    if len(returns) >= 2 and statistics.stdev(returns) > 0:
        sharpe = round(_derived(
            statistics.fmean(returns) / statistics.stdev(returns)
            * math.sqrt(periods), "sharpe", cap=1000.0), 4)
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
        "total_return_pct": round(_derived(
            (equity / cash0 - 1) * 100, "total return",
            cap=1e12), 4),
        "buy_hold_pct": round(_derived(
            (closes[-1] / closes[0] - 1) * 100, "buy hold return",
            cap=1e12), 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
        "sharpe": sharpe,
        "fees_paid": round(_derived(fees_paid, "fees"), 4),
        "turnover": round(_derived(turnover_total, "turnover"), 4),
        "exposure_changes": exposure_changes,
        "avg_gross_exposure": round(statistics.fmean(gross), 4),
        "max_gross_exposure": round(max(gross), 4),
        "sleeve_contribution_pct_points": {
            "trend": round(_derived(
                trend_contribution * 100, "trend contribution",
                cap=1e12), 4),
            "mean_reversion": round(_derived(
                mr_contribution * 100, "mr contribution",
                cap=1e12), 4),
        },
        "sleeve_return_correlation": sleeve_correlation,
        "monthly_returns": monthly_returns(points),
        "decay": detect_strategy_decay(equities, window=decay_window,
                                       periods_per_year=periods),
        "points": points,
    }


# ------------------------------------------------------------ risk budget
def _floor_round(value: float, digits: int = 4) -> float:
    """建议值向下舍入（向零截断幅度），舍入不放大建议敞口/预算。"""
    factor = 10 ** digits
    return math.trunc(_derived(value, "suggested value") * factor) \
        / factor


def risk_budget_report(
        equity: float, allocations: Sequence[Mapping[str, Any]], *,
        target_vol: float | None = None, max_gross: float = 1.0,
        max_single_weight: float = 0.5,
        daily_loss_limit_pct: float = 2.0,
        drawdown_limit_pct: float = 10.0,
        allow_leverage: bool = False) -> dict[str, Any]:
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
    if not 0 < capital <= MAX_EQUITY:
        raise QuantResearchError("equity out of range")
    gross_cap = _finite(max_gross, "max_gross")
    single_cap = _finite(max_single_weight, "max_single_weight")
    if not 0 < gross_cap <= 4 or not 0 < single_cap <= 1:
        raise QuantResearchError("max_gross/max_single_weight out of range")
    if gross_cap > 1.0 and allow_leverage is not True:
        raise QuantResearchError(
            "max_gross > 1 is leveraged and refused by default; "
            "pass allow_leverage=True to label it explicitly")
    daily_pct = _finite(daily_loss_limit_pct, "daily_loss_limit_pct")
    drawdown_pct = _finite(drawdown_limit_pct, "drawdown_limit_pct")
    if not 0 < daily_pct < 100 or not 0 < drawdown_pct < 100:
        raise QuantResearchError("loss limits must be within (0, 100)")
    vol_target: float | None = None
    if target_vol is not None:
        vol_target = _finite(target_vol, "target_vol")
        if not 0 < vol_target <= MAX_VOLATILITY:
            raise QuantResearchError("target_vol out of range")
    rows = list(allocations)
    if not rows or len(rows) > MAX_ASSETS:
        raise QuantResearchError(
            f"allocations must contain 1..{MAX_ASSETS} entries")
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in rows:
        if not isinstance(entry, Mapping):
            raise QuantResearchError("each allocation must be a mapping")
        if set(entry) - {"name", "weight", "volatility"}:
            raise QuantResearchError(
                "allocation has unknown fields: "
                f"{sorted(set(entry) - {'name', 'weight', 'volatility'})}")
        name = _validate_name(entry.get("name"), "allocation name")
        key = _name_key(name)
        if key in seen:
            raise QuantResearchError(f"duplicate allocation: {name}")
        seen.add(key)
        # _finite 拒字符串数字/bool。
        weight = _finite(entry.get("weight"), f"weight[{name}]")
        if not -1.0 <= weight <= 1.0:
            raise QuantResearchError("weights must be within [-1, 1]")
        vol = _finite(entry.get("volatility"), f"volatility[{name}]")
        if not 0 < vol <= MAX_VOLATILITY:
            raise QuantResearchError("volatilities out of range")
        parsed.append({"name": name, "weight": weight,
                       "volatility": vol})

    gross = sum(abs(row["weight"]) for row in parsed)
    net = sum(row["weight"] for row in parsed)
    portfolio_vol = sum(abs(row["weight"]) * row["volatility"]
                        for row in parsed)
    warnings: list[str] = []
    if gross > 1.0 or gross_cap > 1.0:
        warnings.append("leveraged_gross_exposure")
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
            "suggested_weight": _floor_round(suggested),
            "suggested_notional": _floor_round(capital * suggested),
            "daily_loss_budget": _floor_round(
                daily_budget * contribution),
            "drawdown_loss_budget": _floor_round(
                drawdown_budget * contribution),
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
        "daily_loss_budget": _floor_round(daily_budget),
        "drawdown_limit_pct": drawdown_pct,
        "drawdown_loss_budget": _floor_round(drawdown_budget),
        "leveraged": gross > 1.0 or gross_cap > 1.0,
        "suggested_scale": _floor_round(scale),
        "suggested_gross_exposure": _floor_round(gross * scale),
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
        try:
            equity *= math.exp(_derived(value, "log return",
                                        cap=100.0))
        except OverflowError:
            raise QuantResearchError(
                "segment equity overflowed") from None
        if not math.isfinite(equity) or equity > 1e18:
            raise QuantResearchError("segment equity overflowed")
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)
    deviation = statistics.stdev(returns) if len(returns) >= 2 else 0.0
    sharpe = (statistics.fmean(returns) / deviation * math.sqrt(periods)
              if deviation > 0 else 0.0)
    sharpe = max(-100.0, min(100.0, sharpe))  # bound degenerate curves
    wins = sum(1 for value in returns if value > 0)
    return {
        "bars": len(returns),
        "return_pct": round(_derived((equity - 1) * 100,
                                     "segment return", cap=1e20), 4),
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
    if not 0 < periods <= 1_000_000:
        raise QuantResearchError("periods_per_year out of range")
    if abs(sharpe_floor) > 1000:
        raise QuantResearchError("min_sharpe out of range")
    if len(equities) > MAX_CANDLES:
        raise QuantResearchError(f"equity count exceeds {MAX_CANDLES}")
    values = [_finite(v, "equity") for v in equities]
    if any(not MIN_PRICE <= v <= MAX_EQUITY for v in values):
        raise QuantResearchError("equities must be positive/bounded")
    returns = [_derived(math.log(values[i] / values[i - 1]),
                         "log return", cap=100.0)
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
