#!/usr/bin/env python3
"""Import real historical candles from OKX public market data.

No API key, no account, public endpoint only:

    py tools\\fetch_candles.py                     (BTC+ETH, 1H, 4 pages)
    py tools\\fetch_candles.py --inst BTC-USDT-SWAP --bar 1H --pages 10

Writes ``data/candles/<INST>_<BAR>.json`` with source/fetched-at
metadata. Rate-limited between pages. Feed the file to
``tools/backtest_report.py``.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.candle_data import (  # noqa: E402
    CandleDataError, fetch_candles, save_candles)


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inst", action="append", dest="insts",
                        help="instrument, repeatable "
                             "(default BTC-USDT-SWAP ETH-USDT-SWAP)")
    parser.add_argument("--bar", default="1H")
    parser.add_argument("--pages", type=int, default=4,
                        help="pages of up to 300 candles (default 4)")
    args = parser.parse_args(argv)
    insts = args.insts or ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    for inst in insts:
        try:
            candles = fetch_candles(inst, args.bar, pages=args.pages)
            path = save_candles(candles, inst, args.bar)
        except CandleDataError as exc:
            print(f"{inst} {args.bar}: FAILED {exc}", file=sys.stderr)
            return 1
        print(f"{inst} {args.bar}: {len(candles)} candles "
              f"[{candles[0].ts if candles else '-'} .. "
              f"{candles[-1].ts if candles else '-'}] -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
