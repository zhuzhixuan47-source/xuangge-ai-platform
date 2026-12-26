"""Public historical candle import (OKX public market data, no key).

Fetches OHLC candles from OKX's public endpoint
``GET /api/v5/market/candles`` (no account, no API key, no signing) with
pagination and rate limiting, and stores them as local JSON under
``data/candles/`` with source metadata. The transport is injectable so
tests run fully offline with a mock.

Safety scope: public market data only. This module never reads
credentials, never touches account/trade endpoints, and validates the
instrument/bar against allowlists before building any URL.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from xg_platform.paper_trading import Candle

_ROOT = Path(__file__).resolve().parents[2]
CANDLE_DIR = _ROOT / "data" / "candles"
BASE_URL = "https://www.okx.com"
CANDLES_PATH = "/api/v5/market/candles"
ALLOWED_BARS = ("1m", "5m", "15m", "30m", "1H", "4H", "1D")
_INSTRUMENT = re.compile(r"^[A-Z0-9]{2,10}-USDT-SWAP$")
MAX_LIMIT = 300  # OKX public candles page size cap
# R4 大小上限：本地 K 线文件字节/根数围栏，防巨型文件 DoS。
MAX_CANDLE_FILE_BYTES = 16 * 1024 * 1024
MAX_CANDLE_ROWS = 100_000

# transport(url, timeout) -> (status, body_text)
Transport = Callable[[str, float], "tuple[int, str]"]


class CandleDataError(RuntimeError):
    pass


def _urllib_transport(url: str, timeout: float) -> tuple[int, str]:
    request = urllib.request.Request(
        url, headers={"User-Agent": "xg-platform-candle-import/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - normalized for callers
        raise CandleDataError(
            f"transport failure: {type(exc).__name__}") from None


def build_candles_url(inst_id: str, bar: str, *, limit: int = MAX_LIMIT,
                      after: int | None = None) -> str:
    if not _INSTRUMENT.match(inst_id or ""):
        raise CandleDataError(f"instrument not allowlisted: {inst_id!r}")
    if bar not in ALLOWED_BARS:
        raise CandleDataError(f"bar not allowlisted: {bar!r}")
    if not 1 <= limit <= MAX_LIMIT:
        raise CandleDataError(f"limit must be 1..{MAX_LIMIT}")
    params: dict[str, str] = {"instId": inst_id, "bar": bar,
                              "limit": str(limit)}
    if after is not None:
        params["after"] = str(int(after))
    return f"{BASE_URL}{CANDLES_PATH}?{urllib.parse.urlencode(params)}"


def parse_candle_rows(payload: Any) -> list[Candle]:
    """Parse an OKX candles payload into ascending, confirmed candles.

    Rows are ``[ts, open, high, low, close, vol, ..., confirm]`` newest
    first. Unconfirmed (still-forming) candles are dropped so backtests
    never repaint on a partial bar.
    """
    if not isinstance(payload, dict) or payload.get("code") != "0":
        code = payload.get("code") if isinstance(payload, dict) else None
        raise CandleDataError(f"OKX candles error code={code}")
    rows = payload.get("data")
    if not isinstance(rows, list) or len(rows) > MAX_CANDLE_ROWS:
        raise CandleDataError("OKX candles payload missing data list")
    candles: list[Candle] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            raise CandleDataError("malformed candle row")
        if len(row) >= 9:
            if str(row[8]) not in ("0", "1"):
                raise CandleDataError("malformed candle confirm flag")
            if str(row[8]) != "1":
                continue  # unconfirmed bar
        try:
            ts, open_, high, low, close = (int(row[0]), float(row[1]),
                                           float(row[2]), float(row[3]),
                                           float(row[4]))
        except (TypeError, ValueError):
            raise CandleDataError("non-numeric candle row") from None
        if min(open_, high, low, close) <= 0 or high < low:
            raise CandleDataError("invalid candle prices")
        candles.append(Candle(ts, open_, high, low, close))
    candles.sort(key=lambda c: c.ts)
    return candles


def fetch_candles(inst_id: str = "BTC-USDT-SWAP", bar: str = "1H", *,
                  pages: int = 4, transport: Transport | None = None,
                  sleep: Callable[[float], None] = time.sleep,
                  rate_limit_seconds: float = 0.25,
                  timeout: float = 15.0) -> list[Candle]:
    """Fetch up to ``pages`` * 300 candles, newest page first, paginating
    backwards with OKX's ``after`` cursor. Returns ascending, deduped."""
    if not 1 <= pages <= 50:
        raise CandleDataError("pages must be 1..50")
    send = transport or _urllib_transport
    by_ts: dict[int, Candle] = {}
    after: int | None = None
    for page in range(pages):
        if page:
            sleep(rate_limit_seconds)
        url = build_candles_url(inst_id, bar, after=after)
        status, body = send(url, timeout)
        if status != 200:
            raise CandleDataError(f"HTTP {status} from public candles")
        try:
            payload = json.loads(body)
        except ValueError:
            raise CandleDataError("non-JSON candles response") from None
        batch = parse_candle_rows(payload)
        if not batch:
            break
        for candle in batch:
            by_ts.setdefault(candle.ts, candle)
        oldest = batch[0].ts
        if after is not None and oldest >= after:
            break  # cursor not advancing; stop rather than loop
        after = oldest
        if len(batch) < 2:
            break
    return [by_ts[ts] for ts in sorted(by_ts)]


def candle_file(inst_id: str, bar: str,
                directory: str | Path | None = None) -> Path:
    if not _INSTRUMENT.match(inst_id or "") or bar not in ALLOWED_BARS:
        raise CandleDataError("instrument/bar not allowlisted")
    return Path(directory or CANDLE_DIR) / f"{inst_id}_{bar}.json"


def save_candles(candles: list[Candle], inst_id: str, bar: str, *,
                 directory: str | Path | None = None,
                 fetched_at: str | None = None) -> Path:
    if len(candles) > MAX_CANDLE_ROWS:
        raise CandleDataError(
            f"candle count exceeds {MAX_CANDLE_ROWS}")
    path = candle_file(inst_id, bar, directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "source": f"{BASE_URL}{CANDLES_PATH} (public, no key)",
        "inst_id": inst_id,
        "bar": bar,
        "fetched_at": fetched_at or datetime.now(timezone.utc).isoformat(),
        "count": len(candles),
        "first_ts": candles[0].ts if candles else None,
        "last_ts": candles[-1].ts if candles else None,
        "candles": [[c.ts, c.open, c.high, c.low, c.close]
                    for c in candles],
    }
    serialized = json.dumps(document, ensure_ascii=False,
                            allow_nan=False)
    if len(serialized.encode("utf-8")) > MAX_CANDLE_FILE_BYTES:
        raise CandleDataError("candle file would exceed size limit")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(serialized, encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_candles(path: str | Path) -> tuple[dict[str, Any], list[Candle]]:
    # 大小上限围栏：限长读，超限拒绝不全量载入。
    with open(path, "rb") as stream:
        raw = stream.read(MAX_CANDLE_FILE_BYTES + 1)
    if len(raw) > MAX_CANDLE_FILE_BYTES:
        raise CandleDataError(f"candle file too large: {path}")
    document = json.loads(raw.decode("utf-8"))
    if not isinstance(document, dict) \
            or not isinstance(document.get("candles"), list) \
            or len(document["candles"]) > MAX_CANDLE_ROWS:
        raise CandleDataError(f"not a candle file: {path}")
    candles = [Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                      float(r[4])) for r in document["candles"]]
    candles.sort(key=lambda c: c.ts)
    meta = {k: document.get(k) for k in
            ("source", "inst_id", "bar", "fetched_at", "count",
             "first_ts", "last_ts")}
    return meta, candles
