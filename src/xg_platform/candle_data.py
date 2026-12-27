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
import math
import os
import re
import stat as stat_module
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from xg_platform.paper_trading import (
    MAX_CANDLE_PRICE, MIN_CANDLE_PRICE, Candle)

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


def _is_reparse_point(info: os.stat_result) -> bool:
    # Same口径 as project_readonly_handlers: symlink or any Windows
    # reparse point (junction etc.) via st_file_attributes.
    attrs = getattr(info, "st_file_attributes", 0)
    return stat_module.S_ISLNK(info.st_mode) or bool(
        attrs & getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT",
                        0x400))


def _read_candle_file(path: str | Path) -> bytes:
    """Single fenced read: refuse symlink/reparse/non-regular files
    (FIFO/device), fstat + bounded read on the same fd.  O_NONBLOCK
    keeps a FIFO open from hanging before the fstat rejection;
    Windows lacks O_NOFOLLOW/O_NONBLOCK, so the lstat reparse
    pre-check carries there (residual race noted in prior audits)."""
    target = Path(path)
    try:
        before = target.lstat()
    except OSError as exc:
        raise CandleDataError(
            f"candle file unreadable: {target.name}") from exc
    if _is_reparse_point(before) \
            or not stat_module.S_ISREG(before.st_mode):
        raise CandleDataError(
            f"candle file refused (link or not a file): {target.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise CandleDataError(
            f"candle file unreadable: {target.name}") from exc
    try:
        info = os.fstat(fd)
        if _is_reparse_point(info) \
                or not stat_module.S_ISREG(info.st_mode):
            raise CandleDataError(
                f"candle file refused (link or not a file): "
                f"{target.name}")
        if info.st_size > MAX_CANDLE_FILE_BYTES:
            raise CandleDataError(f"candle file too large: {target.name}")
        chunks: list[bytes] = []
        remaining = MAX_CANDLE_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except CandleDataError:
        raise
    except OSError as exc:
        raise CandleDataError(
            f"candle file unreadable: {target.name}") from exc
    finally:
        os.close(fd)
    if len(raw) > MAX_CANDLE_FILE_BYTES:
        raise CandleDataError(f"candle file too large: {target.name}")
    return raw


def _row_price(value: Any) -> float:
    if isinstance(value, bool):
        raise CandleDataError("malformed candle row")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise CandleDataError("non-numeric candle row") from None
    if not math.isfinite(number) \
            or not MIN_CANDLE_PRICE <= number <= MAX_CANDLE_PRICE:
        raise CandleDataError("candle price magnitude out of range")
    return number


def _row_ts(value: Any) -> int:
    if isinstance(value, bool):
        raise CandleDataError("malformed candle row")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise CandleDataError("malformed candle timestamp")
        value = int(value)
    try:
        ts = int(value)
    except (TypeError, ValueError, OverflowError):
        raise CandleDataError("malformed candle timestamp") from None
    if isinstance(value, str) and str(ts) != value.strip().lstrip("+"):
        raise CandleDataError("malformed candle timestamp")
    if abs(ts) > 10**15:
        raise CandleDataError("candle timestamp out of range")
    return ts


def _row_to_candle(row: Any) -> Candle:
    if not isinstance(row, (list, tuple)) or len(row) < 5:
        raise CandleDataError("malformed candle row")
    candle = Candle(_row_ts(row[0]), _row_price(row[1]),
                    _row_price(row[2]), _row_price(row[3]),
                    _row_price(row[4]))
    if candle.high < max(candle.open, candle.close) \
            or candle.low > min(candle.open, candle.close) \
            or candle.high < candle.low:
        raise CandleDataError("candle OHLC values are inconsistent")
    return candle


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
    if not isinstance(inst_id, str) or not _INSTRUMENT.match(inst_id):
        raise CandleDataError(
            f"instrument not allowlisted: {inst_id!r:.64}")
    if bar not in ALLOWED_BARS:
        raise CandleDataError(f"bar not allowlisted: {bar!r:.64}")
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or not 1 <= limit <= MAX_LIMIT:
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
        candles.append(_row_to_candle(row))
    candles.sort(key=lambda c: c.ts)
    return candles


def fetch_candles(inst_id: str = "BTC-USDT-SWAP", bar: str = "1H", *,
                  pages: int = 4, transport: Transport | None = None,
                  sleep: Callable[[float], None] = time.sleep,
                  rate_limit_seconds: float = 0.25,
                  timeout: float = 15.0) -> list[Candle]:
    """Fetch up to ``pages`` * 300 candles, newest page first, paginating
    backwards with OKX's ``after`` cursor. Returns ascending, deduped."""
    if isinstance(pages, bool) or not isinstance(pages, int) \
            or not 1 <= pages <= 50:
        raise CandleDataError("pages must be 1..50")
    for value, name in ((rate_limit_seconds, "rate_limit_seconds"),
                        (timeout, "timeout")):
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)) or float(value) < 0:
            raise CandleDataError(f"{name} must be finite and >= 0")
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
        if not isinstance(body, str) \
                or len(body.encode("utf-8", "ignore")) \
                > MAX_CANDLE_FILE_BYTES:
            raise CandleDataError("candles response too large")
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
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
    if not isinstance(inst_id, str) or not _INSTRUMENT.match(inst_id) \
            or bar not in ALLOWED_BARS:
        raise CandleDataError("instrument/bar not allowlisted")
    return Path(directory or CANDLE_DIR) / f"{inst_id}_{bar}.json"


def save_candles(candles: list[Candle], inst_id: str, bar: str, *,
                 directory: str | Path | None = None,
                 fetched_at: str | None = None) -> Path:
    if isinstance(candles, (str, bytes)) or candles is None:
        raise CandleDataError("candles must be a sequence of Candle")
    try:
        candles = [_row_to_candle(
            [c.ts, c.open, c.high, c.low, c.close])
            if isinstance(c, Candle) else _row_to_candle(c)
            for c in candles]
    except (TypeError, AttributeError):
        raise CandleDataError(
            "candles must be a sequence of Candle") from None
    if len(candles) > MAX_CANDLE_ROWS:
        raise CandleDataError(
            f"candle count exceeds {MAX_CANDLE_ROWS}")
    if fetched_at is not None and (
            not isinstance(fetched_at, str) or len(fetched_at) > 64
            or any(ord(ch) < 32 or 127 <= ord(ch) <= 159
                   for ch in fetched_at)):
        raise CandleDataError("fetched_at must be a short clean string")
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
    """Load a local candle file behind the fenced read.

    Every malformed shape (bad JSON/UTF-8, non-list rows, short or
    non-numeric rows, inconsistent OHLC, duplicate timestamps, a
    non-allowlisted inst_id/bar) is normalized to CandleDataError so
    CLI callers can refuse with rc2 instead of a traceback.  The
    inst_id whitelist is what keeps a hostile file from injecting a
    terminal-escape "symbol" into downstream rendering.
    """
    raw = _read_candle_file(path)
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise CandleDataError(
            f"not a candle file: {Path(path).name}") from None
    if not isinstance(document, dict) \
            or not isinstance(document.get("candles"), list) \
            or len(document["candles"]) > MAX_CANDLE_ROWS:
        raise CandleDataError(f"not a candle file: {Path(path).name}")
    inst_id = document.get("inst_id")
    if inst_id is not None and (
            not isinstance(inst_id, str)
            or not _INSTRUMENT.match(inst_id)):
        raise CandleDataError("candle file inst_id not allowlisted")
    bar = document.get("bar")
    if bar is not None and bar not in ALLOWED_BARS:
        raise CandleDataError("candle file bar not allowlisted")
    candles = [_row_to_candle(row) for row in document["candles"]]
    candles.sort(key=lambda c: c.ts)
    if any(b.ts == a.ts for a, b in zip(candles, candles[1:])):
        raise CandleDataError("candle file has duplicate timestamps")
    meta = {k: document.get(k) for k in
            ("source", "inst_id", "bar", "fetched_at", "count",
             "first_ts", "last_ts")}
    return meta, candles
