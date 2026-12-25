#!/usr/bin/env python3
"""Local platform dashboard generator (static HTML, offline, zero cost).

    py tools\\dashboard.py                 (Windows, repo root)
    python3 tools/dashboard.py            (Linux)
    py tools\\dashboard.py --output data\\dashboard.html

Writes one self-contained HTML file (inline CSS/SVG only: no CDN, no
fonts, no scripts, no server) to ``data/dashboard.html`` by default and
prints its path; open it in any browser, offline. Content: platform
status (reusing ``platform_status.collect_status``), paper-trading
accounts from ``data/paper_trading/*.json``, multi-strategy backtest
comparison over ``data/candles/*.json`` (``strategies.compare_strategies``
plus a pure-SVG price curve), and the recent tool-audit summary when an
audit DB exists. Missing/corrupt data degrades to an explicit
"未启用/暂无数据" note instead of failing. Everything shown is
simulated/paper state -- never live trading, never credentials (env
vars are reported as present/absent booleans only, via platform_status).
"""
from __future__ import annotations

import argparse
import html
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from platform_status import collect_status  # noqa: E402

# Simulated position sizing for the backtest table: ~5,000 USDT notional
# per strategy entry, matching the earlier BTC qty=0.1 convention.
TARGET_NOTIONAL = 5_000.0
MIN_CANDLES = 30


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _num(value, digits: int = 2) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return _esc(value)


def _pct(value) -> str:
    if value is None:
        return "-"
    cls = "pos" if float(value) > 0 else "neg" if float(value) < 0 else ""
    return f'<span class="{cls}">{float(value):+.2f}%</span>'


def _badge(on: bool, on_text: str = "已启用",
           off_text: str = "未启用") -> str:
    cls = "badge-on" if on else "badge-off"
    return f'<span class="badge {cls}">{on_text if on else off_text}</span>'


# ------------------------------------------------------------------ data
def collect_paper_accounts(data_dir: Path) -> list[dict]:
    """Paper accounts from data/paper_trading/*.json; [] when none."""
    from xg_platform.paper_trading import PaperAccount

    accounts = []
    folder = data_dir / "paper_trading"
    if not folder.is_dir():
        return accounts
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            status = PaperAccount.from_dict(data).status()
            accounts.append({"name": path.stem, "status": status})
        except Exception as exc:  # corrupt file: degrade, never crash
            accounts.append({"name": path.stem,
                             "error": type(exc).__name__})
    return accounts


def collect_backtests(data_dir: Path) -> list[dict]:
    """Three-strategy comparison per candle file in data/candles/."""
    from xg_platform.candle_data import load_candles
    from xg_platform.strategies import compare_strategies

    results = []
    folder = data_dir / "candles"
    if not folder.is_dir():
        return results
    for path in sorted(folder.glob("*.json")):
        try:
            meta, candles = load_candles(path)
        except Exception as exc:
            results.append({"file": path.name,
                            "error": type(exc).__name__})
            continue
        entry = {"file": path.name, "meta": meta, "candles": candles}
        if len(candles) < MIN_CANDLES:
            entry["error"] = f"K 线不足 {MIN_CANDLES} 根（{len(candles)}）"
        else:
            symbol = meta.get("inst_id") or "BTC-USDT-SWAP"
            last = candles[-1].close
            qty = round(TARGET_NOTIONAL / last, 6) if last > 0 else 0.1
            entry["qty"] = qty
            entry["rows"] = compare_strategies(
                candles, symbol=symbol, qty=qty)
        results.append(entry)
    return results


def collect_dashboard(data_dir: Path | None = None,
                      audit_db: str | None = None) -> dict:
    data_dir = Path(data_dir) if data_dir else ROOT / "data"
    if audit_db is None:
        for name in ("tool_audit.sqlite3", "audit.sqlite3"):
            if (data_dir / name).exists():
                audit_db = str(data_dir / name)
                break
    return {
        "generated_at": datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M:%S %Z"),
        "status": collect_status(audit_db),
        "paper_accounts": collect_paper_accounts(data_dir),
        "backtests": collect_backtests(data_dir),
    }


# ------------------------------------------------------------------- svg
def price_curve_svg(candles, width: int = 720, height: int = 180) -> str:
    """Pure inline SVG polyline of close prices (downsampled)."""
    closes = [c.close for c in candles]
    if len(closes) < 2:
        return ""
    step = max(1, len(closes) // 240)
    points = closes[::step]
    if points[-1] != closes[-1]:
        points.append(closes[-1])
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1.0
    pad = 6
    coords = []
    for i, value in enumerate(points):
        x = pad + i * (width - 2 * pad) / (len(points) - 1)
        y = pad + (hi - value) / span * (height - 2 * pad - 14)
        coords.append(f"{x:.1f},{y:.1f}")
    color = "#3fb950" if closes[-1] >= closes[0] else "#f85149"
    return (
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="价格曲线">'
        f'<polyline fill="none" stroke="{color}" stroke-width="1.6" '
        f'points="{" ".join(coords)}"/>'
        f'<text x="{pad}" y="{height - 2}" class="svg-label">'
        f'首 {_num(closes[0])} · 末 {_num(closes[-1])} · '
        f'高 {_num(hi)} · 低 {_num(lo)}</text></svg>')


# ----------------------------------------------------------------- html
_CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#0d1117;color:#e6edf3;
 font-family:system-ui,"Segoe UI","Microsoft YaHei",sans-serif}
main{max-width:960px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:24px;margin:0 0 4px}
h2{font-size:17px;margin:0 0 12px;color:#79c0ff}
.sub{color:#8b949e;font-size:13px;margin-bottom:20px}
.card{background:#161b22;border:1px solid #30363d;border-radius:10px;
 padding:16px 18px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));
 gap:12px}
.kv{background:#0d1117;border:1px solid #21262d;border-radius:8px;
 padding:10px 12px}
.kv .k{color:#8b949e;font-size:12px}
.kv .v{font-size:16px;margin-top:2px;word-break:break-all}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:6px 8px;text-align:right;border-bottom:1px solid #21262d}
th:first-child,td:first-child{text-align:left}
th{color:#8b949e;font-weight:600}
.pos{color:#3fb950}.neg{color:#f85149}
.badge{font-size:12px;padding:1px 8px;border-radius:999px;
 border:1px solid #30363d}
.badge-on{color:#3fb950;border-color:#238636}
.badge-off{color:#8b949e}
.empty{color:#8b949e;font-size:14px}
.note{color:#d29922;font-size:13px}
svg{width:100%;height:auto;display:block;margin-top:8px}
.svg-label{fill:#8b949e;font-size:11px}
code{color:#a5d6ff;font-size:12px}
footer{color:#8b949e;font-size:12px;text-align:center;margin-top:24px}
"""


def _kv(label: str, value_html: str) -> str:
    return (f'<div class="kv"><div class="k">{_esc(label)}</div>'
            f'<div class="v">{value_html}</div></div>')


def _status_section(status: dict) -> str:
    tests, comp = status["tests"], status["components"]
    guardian = comp["guardian"]
    loop = comp["readonly_loop"]
    provider = comp["model_provider"]
    okx = comp["okx_readonly"]
    creds = okx["credential_env_present"]
    cards = [
        _kv("测试基线（静态计数）", f"{tests['static_test_count']} 例"),
        _kv("最近记录基线（Windows）",
            _esc(tests["last_recorded_windows_baseline"] or "无记录")),
        _kv("Guardian 模块", _badge(guardian["modules_present"],
                                    "齐全", "缺失")),
        _kv("生产 Listener", _badge(False, "", "未启动（需单独批准）")),
        _kv("SCM 服务", _badge(False, "", "未安装（需单独批准）")),
        _kv("只读闭环工具",
            "<code>" + "</code><br><code>".join(
                _esc(t) for t in loop["project_tools"]) + "</code>"),
        _kv("模型 provider",
            f"{_esc(provider['model'])}<br><code>"
            f"{_esc(provider['base_url'])}</code><br>"
            + _badge(provider["transport_enabled"],
                     "传输已启用", "传输未启用")
            + " Key 环境变量 "
            + _badge(provider["api_key_env_present"], "存在", "不存在")),
        _kv("OKX 只读骨架",
            _badge(okx["transport_enabled"], "传输已启用", "传输未启用")
            + f"<br>只读端点 {len(okx['allowlisted_get_endpoints'])} 个"
            f" · 写端点代码层硬拒绝<br>凭据环境变量 "
            + _badge(all(creds.values()), "齐全", "未设置")),
        _kv("OKX 闭环工具（okx.query）",
            _badge(loop["okx_enabled_by_default"],
                   "默认启用", "默认未启用")),
        _kv("运行环境", f"{_esc(status['os'])} · Python "
                        f"{_esc(status['python'])}"),
    ]
    return ('<section class="card"><h2>平台状态</h2><div class="grid">'
            + "".join(cards) + "</div></section>")


def _paper_section(accounts: list[dict]) -> str:
    head = '<section class="card"><h2>模拟账户（paper trading）</h2>'
    if not accounts:
        return (head + '<p class="empty">未启用：data/paper_trading/ '
                '下暂无模拟账户。启用 paper.trade 后在此显示权益、'
                '持仓与盈亏。</p></section>')
    blocks = []
    for account in accounts:
        if "error" in account:
            blocks.append(
                f'<p class="note">账户 {_esc(account["name"])} '
                f'读取失败（{_esc(account["error"])}），已跳过。</p>')
            continue
        s = account["status"]
        pnl = s["equity"] - s["initial_cash"]
        cards = [
            _kv("账户", _esc(account["name"])),
            _kv("权益", _num(s["equity"])),
            _kv("初始资金", _num(s["initial_cash"])),
            _kv("总盈亏", _pct(pnl / s["initial_cash"] * 100
                               if s["initial_cash"] else None)
                + f" ({_num(pnl)})"),
            _kv("已实现盈亏", _num(s["realized_pnl"])),
            _kv("手续费", _num(s["fees_paid"])),
            _kv("占用保证金", _num(s["used_margin"])),
            _kv("风控状态",
                ("熔断中 " if s["circuit_open"] else "正常 ")
                + _badge(s["kill_active"], "kill switch 已触发",
                         "kill switch 未触发")),
        ]
        block = '<div class="grid">' + "".join(cards) + "</div>"
        if s["positions"]:
            rows = "".join(
                "<tr>"
                f"<td>{_esc(p['symbol'])}</td><td>{_num(p['qty'], 6)}</td>"
                f"<td>{_num(p['avg_entry'])}</td>"
                f"<td>{_num(p['mark'])}</td>"
                f"<td>{_num(p['leverage'], 1)}x</td>"
                f"<td>{_num(p['unrealized_pnl'])}</td>"
                f"<td>{_num(p['liquidation_price'])}</td></tr>"
                for p in s["positions"])
            block += (
                "<table><tr><th>持仓</th><th>数量</th><th>均价</th>"
                "<th>标记价</th><th>杠杆</th><th>未实现盈亏</th>"
                "<th>强平价估算</th></tr>" + rows + "</table>")
        else:
            block += '<p class="empty">当前无持仓。</p>'
        blocks.append(block)
    return head + "".join(blocks) + "</section>"


def _backtest_section(backtests: list[dict]) -> str:
    head = '<section class="card"><h2>策略回测对比（模拟）</h2>'
    if not backtests:
        return (head + '<p class="empty">暂无数据：data/candles/ 下没有 '
                'K 线文件。先运行 <code>py tools\\fetch_candles.py</code> '
                '拉取公开 K 线，再重新生成仪表盘。</p></section>')
    blocks = []
    for entry in backtests:
        if "error" in entry and "rows" not in entry:
            blocks.append(
                f'<p class="note">{_esc(entry["file"])}：'
                f'{_esc(entry["error"])}，已跳过。</p>')
            continue
        meta = entry["meta"]
        rows = "".join(
            "<tr>"
            f"<td>{_esc(r['strategy'])}</td>"
            f"<td>{_pct(r['total_return_pct'])}</td>"
            f"<td>{_num(r['max_drawdown_pct'])}"
            f"{'%' if r['max_drawdown_pct'] is not None else ''}</td>"
            f"<td>{r['trades']}</td><td>{_num(r['win_rate_pct'], 1)}%</td>"
            f"<td>{_num(r['fees_paid'])}</td>"
            f"<td>{r['risk_rejections']}</td>"
            f"<td>{_num(r['final_equity'])}</td></tr>"
            for r in entry["rows"])
        blocks.append(
            f"<h3>{_esc(meta.get('inst_id') or entry['file'])} "
            f"{_esc(meta.get('bar') or '')} · {len(entry['candles'])} 根"
            f" K 线 · 单笔数量 {_num(entry['qty'], 6)}"
            f"（名义约 {_num(TARGET_NOTIONAL, 0)}）</h3>"
            f'<p class="empty">来源 {_esc(meta.get("source"))} · '
            f'抓取于 {_esc(meta.get("fetched_at"))}</p>'
            "<table><tr><th>策略</th><th>收益</th><th>最大回撤</th>"
            "<th>交易数</th><th>胜率</th><th>手续费</th><th>风控拒绝</th>"
            "<th>期末权益</th></tr>" + rows + "</table>"
            + price_curve_svg(entry["candles"]))
    return head + "".join(blocks) + "</section>"


def _audit_section(audit: dict) -> str:
    head = '<section class="card"><h2>最近审计</h2>'
    if not audit.get("database"):
        return (head + '<p class="empty">暂无审计数据库'
                '（data/tool_audit.sqlite3 不存在）。</p></section>')
    if audit.get("error"):
        return (head + f'<p class="note">审计库读取失败'
                f'（{_esc(audit["error"])}）。</p></section>')
    rows = "".join(
        f"<tr><td>{_esc(r['at'])}</td><td>{_esc(r['agent_id'])}</td>"
        f"<td>{_esc(r['tool_id'])}</td><td>{_esc(r['status'])}</td></tr>"
        for r in audit.get("recent", []))
    return (head + f'<p class="empty">共 {audit.get("total_rows")} 行，'
            '最近 5 条：</p>'
            "<table><tr><th>时间</th><th>智能体</th><th>工具</th>"
            "<th>状态</th></tr>" + rows + "</table></section>")


def render_html(dashboard: dict) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,'
        'initial-scale=1">'
        "<title>轩哥AI智能体平台 · 本地仪表盘</title>"
        f"<style>{_CSS}</style></head><body><main>"
        "<h1>轩哥AI智能体平台 · 本地仪表盘</h1>"
        f'<div class="sub">生成时间 {_esc(dashboard["generated_at"])}'
        " · 本地静态文件，离线可开 · "
        '<span class="note">全部为模拟/纸面状态，非实盘，'
        "不构成投资建议</span></div>"
        + _status_section(dashboard["status"])
        + _paper_section(dashboard["paper_accounts"])
        + _backtest_section(dashboard["backtests"])
        + _audit_section(dashboard["status"]["audit"])
        + "<footer>轩哥AI智能体平台 · tools/dashboard.py 生成 · "
          "历史模拟不代表未来收益</footer>"
        "</main></body></html>\n")


def generate(data_dir: Path | None = None,
             output: Path | None = None,
             audit_db: str | None = None) -> Path:
    data_dir = Path(data_dir) if data_dir else ROOT / "data"
    output = Path(output) if output else data_dir / "dashboard.html"
    page = render_html(collect_dashboard(data_dir, audit_db))
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(output.suffix + ".tmp")
    tmp.write_text(page, encoding="utf-8")
    os.replace(tmp, output)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None,
                        help="data directory (default: <repo>/data)")
    parser.add_argument("--output", default=None,
                        help="output HTML (default: <data>/dashboard.html)")
    parser.add_argument("--audit-db", default=None,
                        help="path to tool audit sqlite DB (read-only)")
    args = parser.parse_args(argv)
    path = generate(
        Path(args.data_dir) if args.data_dir else None,
        Path(args.output) if args.output else None,
        args.audit_db)
    print(f"仪表盘已生成: {path}")
    print("用浏览器打开该文件即可（离线，无需服务器）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
