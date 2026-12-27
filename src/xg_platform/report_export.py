"""仪表盘报告导出（HTML/PDF 骨架，离线、零成本、只读聚合）。

HTML：自包含单文件（内联 CSS/SVG，零外部资源，CSP 禁脚本/
base-uri/form-action），含协作/绩效/预算图表、趋势异常标注与
数据源健康标注（source_health：ok|missing|corrupt|partial、
回退口径、截断口径），可直接打印存 PDF。
PDF：标准库手写最小 PDF 1.4 骨架（ASCII 指标摘要页），
中文明细以 HTML 报告为准——如实标注，不假装完整排版。

导出只写 data/reports/ 下：reports 目录 resolve 后必须位于
data_dir 内且拒绝 symlink 目录；文件名带毫秒+随机后缀防覆盖，
碰撞重试；both 格式先把两份都写 tmp 并 fsync，再逐个 replace，
最后 fsync 目录。渲染层对直调输入一律有界（列表截断、数值
钳制、标签剥离控制符并脱敏密钥模式、颜色白名单校验）。
"""
from __future__ import annotations

import html
import math
import os
import re
import secrets
from datetime import datetime
from pathlib import Path

from .visualization import collect_visualization

REPORT_FORMATS = ("html", "pdf", "both")
_MAX_ROWS = 100
_COUNT_CAP = 10 ** 9
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f"
    r"\u202a-\u202e\u2066-\u2069\ufeff]")
_SECRET_RES = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{4,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{8,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"(?i)\bBearer\s+\S+"),
    re.compile(
        r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|"
        r"secret|password|passwd)\s*[:=]\s*\S+"),
)


def _clean_text(value, limit: int = 200) -> str:
    """标签清洗：剥离双向控制符/换行/NUL，脱敏密钥，限长。"""
    if value is None:
        text = ""
    elif isinstance(value, bytes):
        text = value.decode("utf-8", "replace")
    else:
        text = str(value)
    text = _CONTROL_RE.sub(" ", text)
    for pattern in _SECRET_RES:
        if pattern.groups:
            text = pattern.sub(r"\1=[已脱敏]", text)
        else:
            text = pattern.sub("[已脱敏]", text)
    return " ".join(text.split())[:limit]


def _esc(value, limit: int = 200) -> str:
    return html.escape(_clean_text(value, limit), quote=True)


def _count(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, float):
        if math.isnan(value) or value <= 0:
            return 0
        if math.isinf(value) or value >= _COUNT_CAP:
            return _COUNT_CAP
        return int(value)
    try:
        return max(0, min(int(value), _COUNT_CAP))
    except (TypeError, ValueError, OverflowError):
        return 0


def _money(value) -> float:
    """金额钳制：非法/NaN 按 0，Inf/超大按上限，负数按 0。"""
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if math.isnan(number):
        return 0.0
    if math.isinf(number):
        return 1e9 if number > 0 else 0.0
    return max(0.0, min(number, 1e9))


def _pct(rate) -> str:
    if isinstance(rate, bool) or rate is None:
        return "—"
    try:
        number = float(rate)
    except (TypeError, ValueError, OverflowError):
        return "—"
    if math.isnan(number):
        return "—"
    if math.isinf(number):
        number = 1.0 if number > 0 else 0.0
    return f"{max(0.0, min(1.0, number)) * 100:.0f}%"


def _rows(value, limit: int = _MAX_ROWS) -> list[dict]:
    """渲染直调有界：非 list 按空，截断，过滤非 dict 条目。"""
    if not isinstance(value, (list, tuple)):
        return []
    return [entry for entry in value[:limit]
            if isinstance(entry, dict)]


def _section(value) -> dict:
    return value if isinstance(value, dict) else {}


def build_dashboard_report(data_dir: Path | None = None,
                           days: int = 14,
                           now: datetime | None = None) -> dict:
    """聚合报告数据（只读，逐源降级口径同 visualization）。"""
    if not isinstance(now, datetime):
        now = datetime.now().astimezone()
    viz = collect_visualization(data_dir, days=days, now=now)
    return {"generated_at": now.isoformat(timespec="seconds"),
            "days": viz.get("days"), "visualization": viz,
            "source_health": viz.get("source_health") or {},
            "anomalies": viz.get("anomalies") or []}


def _bar_rows(rows: list[tuple[str, int, str]], color: str) -> str:
    """横向条渲染：颜色白名单、count 钳制、标签清洗转义、有界。"""
    safe_color = color if isinstance(color, str) and \
        _COLOR_RE.match(color) else "#00b7ff"
    cleaned: list[tuple[str, int, str]] = []
    if isinstance(rows, (list, tuple)):
        for row in rows[:_MAX_ROWS]:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            label = _clean_text(row[0], 80)
            count = _count(row[1])
            note = _clean_text(row[2], 80) if len(row) > 2 else ""
            cleaned.append((label, count, note))
    if not cleaned:
        return '<p class="dim">暂无数据。</p>'
    peak = max(count for _, count, _ in cleaned) or 1
    out = []
    for label, count, note in cleaned:
        width = max(2, round(420 * count / peak))
        out.append(
            f'<div class="bar-row"><span class="bar-label">'
            f'{html.escape(label, quote=True)}</span>'
            f'<svg width="430" height="16" role="img">'
            f'<rect width="{width}" height="13" y="1" rx="3" '
            f'fill="{html.escape(safe_color, quote=True)}" '
            f'fill-opacity=".85"/></svg>'
            f'<span>{count} {html.escape(note, quote=True)}</span>'
            f'</div>')
    return "".join(out)


_HEALTH_LABELS = {
    "daily_tasks": "按日任务", "success": "成功率",
    "tool_distribution": "工具分布", "activity": "活动热力",
    "memory_growth": "记忆增长", "collaboration": "协作",
    "performance": "绩效", "budget": "预算",
    "anomalies": "趋势异常",
}
_STATUS_LABELS = {"ok": "正常", "missing": "缺失",
                  "corrupt": "损坏/不可用", "partial": "部分降级"}


def _health_html(viz: dict) -> str:
    """数据源健康标注：每源状态/错误类型/回退与截断口径。"""
    health = _section(viz.get("source_health"))
    items = []
    for key in list(_HEALTH_LABELS)[:_MAX_ROWS]:
        entry = _section(health.get(key))
        if not entry:
            continue
        status = _clean_text(entry.get("status"), 20) or "missing"
        label = _HEALTH_LABELS[key]
        text = f"{label}：{_STATUS_LABELS.get(status, status)}"
        if entry.get("error"):
            text += f"（{_clean_text(entry.get('error'), 40)}）"
        if entry.get("note"):
            text += f" · {_clean_text(entry.get('note'), 120)}"
        if entry.get("symlink"):
            text += " · 数据源为 symlink（已标注来源）"
        items.append(f"<li>{html.escape(text, quote=True)}</li>")
    tools = _section(viz.get("tool_distribution"))
    if tools.get("fallback") or tools.get("note"):
        items.append(
            "<li>工具分布口径："
            f"{_esc(tools.get('note'), 120) or '审计库不可用，已回退'}"
            "</li>")
    budget = _section(viz.get("budget"))
    if budget.get("truncated"):
        items.append(
            f"<li>预算口径：目标共 {_count(budget.get('goal_count'))} "
            f"个，仅聚合前 {_count(budget.get('fetched_count'))} 个"
            "（已截断标注，总量为已聚合部分）</li>")
    collab = _section(viz.get("collaboration"))
    if collab.get("agents_truncated") or \
            collab.get("flows_truncated"):
        items.append(
            f"<li>协作口径：智能体共 "
            f"{_count(collab.get('agent_count'))} 个、任务总量 "
            f"{_count(collab.get('total'))}（真实计数），"
            "图表仅展示 Top 部分（已截断标注）</li>")
    if not items:
        return ""
    return ('<section class="card"><h2>数据源健康</h2><ul>'
            + "".join(items) + "</ul></section>")


def render_report_html(report: dict) -> str:
    report = _section(report)
    viz = _section(report.get("visualization"))
    days = min(_count(viz.get("days")) or 14, 90)
    success = _section(viz.get("success"))
    collab = _section(viz.get("collaboration"))
    perf = _section(viz.get("performance"))
    budget = _section(viz.get("budget"))
    daily_rows = [(_clean_text(d.get("date"), 32)[5:],
                   _count(d.get("total")),
                   f"完成 {_count(d.get('completed'))}")
                  for d in _rows(viz.get("daily_tasks"), 90)]
    agent_rows = [(_clean_text(a.get("agent"), 40),
                   _count(a.get("total")),
                   f"成功率 {_pct(a.get('success_rate'))} · "
                   f"审计 PASS {_count(a.get('audit_pass'))}/"
                   f"FAIL {_count(a.get('audit_fail'))}")
                  for a in _rows(collab.get("agents"))]
    flow_rows = "".join(
        f"<tr><td>{_esc(f.get('from'), 40)}</td><td>→</td>"
        f"<td>{_esc(f.get('to'), 40)}</td>"
        f"<td>{_count(f.get('count'))}</td></tr>"
        for f in _rows(collab.get("flows")))
    perf_rows = [(_clean_text(p.get("date"), 32)[5:],
                  round(100 * min(1.0, max(0.0, _money(
                      p.get("success_rate")))))
                  if p.get("success_rate") is not None else 0,
                  f"%（{_count(p.get('completed'))}/"
                  f"{_count(p.get('total'))}）")
                 for p in _rows(perf.get("daily"), 90)]
    budget_rows = "".join(
        f"<tr><td>{_esc(g.get('title'), 60)}</td>"
        f"<td>{_esc(g.get('status'), 20)}</td>"
        f"<td>{_count(g.get('steps_used'))}/"
        f"{_count(g.get('steps_cap'))} 步</td>"
        f"<td>${_money(g.get('cost_used_usd')):.4f}/"
        f"${_money(g.get('cost_cap_usd')):.2f}</td>"
        f"<td>{_pct(g.get('utilization'))}</td></tr>"
        for g in _rows(budget.get("goals")))
    anomaly_items = "".join(
        f"<li>⚠️ {_esc(a.get('note'), 200)}</li>"
        for a in _rows(report.get("anomalies"), 20))
    generated_at = _esc(report.get("generated_at"), 64)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>轩哥AI智能体平台仪表盘报告</title>
<style>
body{{font-family:system-ui,sans-serif;background:#06101f;color:#e8f2ff;
margin:0;padding:28px}}
.card{{background:rgba(16,36,66,.72);border:1px solid #1d4e79;
border-radius:14px;padding:18px 22px;margin:0 auto 16px;max-width:920px}}
h1{{font-size:24px}} h2{{font-size:17px;color:#7df3ff}}
.dim{{color:#8fa8c8}} table{{border-collapse:collapse;width:100%}}
td,th{{padding:6px 10px;border-bottom:1px solid #1d3557;text-align:left}}
.bar-row{{display:flex;align-items:center;gap:10px;margin:4px 0}}
.bar-label{{width:150px;overflow:hidden;text-overflow:ellipsis;
white-space:nowrap}}
@media print{{body{{background:#fff;color:#111}}
.card{{background:#fff;border-color:#bbb}} h2{{color:#0b4f71}}}}
</style></head><body>
<section class="card"><h1>轩哥AI智能体平台 · 仪表盘报告</h1>
<p class="dim">生成时间 {generated_at} · 近 {days} 天 ·
真实聚合，缺失数据源自动降级并标注，不编造 · 离线导出，零外部资源</p>
<p>任务共 {_count(success.get('total'))} · 已完成
{_count(success.get('completed'))} · 失败 {_count(success.get('failed'))} ·
成功率 {_pct(success.get('rate'))}</p></section>
{_health_html(viz)}
<section class="card"><h2>按日任务量</h2>
{_bar_rows(daily_rows, '#00b7ff')}</section>
<section class="card"><h2>协作：智能体任务量与审计裁决</h2>
{_bar_rows(agent_rows, '#8b5cff')}
{f'<table><tr><th>派单</th><th></th><th>执行</th><th>任务数</th></tr>{flow_rows}</table>' if flow_rows else ''}
</section>
<section class="card"><h2>绩效：每日成功率</h2>
{_bar_rows(perf_rows, '#00d68f')}</section>
<section class="card"><h2>预算：目标终身预算利用率</h2>
<p class="dim">目标 {_count(budget.get('goal_count'))} 个 · 累计
{_count(budget.get('total_steps_used'))} 步 · 接近上限（≥80%）
{_count(budget.get('near_limit'))} 个 · 已耗尽
{_count(budget.get('exhausted'))} 个</p>
{f'<table><tr><th>目标</th><th>状态</th><th>步数</th><th>成本</th><th>利用率</th></tr>{budget_rows}</table>' if budget_rows else '<p class="dim">暂无目标数据（或预算数据源已降级，见数据源健康）。</p>'}
</section>
<section class="card"><h2>趋势异常标注</h2>
{f'<ul>{anomaly_items}</ul>' if anomaly_items else '<p class="dim">近窗口未检出趋势异常（中位数/MAD 稳健口径，只标注不处置）。</p>'}
</section>
</body></html>
"""


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(
        ")", "\\)")


def render_report_pdf(report: dict) -> bytes:
    """最小 PDF 1.4 骨架：ASCII 指标摘要（中文明细见 HTML 报告）。"""
    report = _section(report)
    viz = _section(report.get("visualization"))
    success = _section(viz.get("success"))
    budget = _section(viz.get("budget"))
    collab = _section(viz.get("collaboration"))
    health = _section(viz.get("source_health"))
    degraded = sum(1 for entry in list(health.values())[:_MAX_ROWS]
                   if isinstance(entry, dict)
                   and entry.get("status") != "ok")
    # generated_at 清洗限长：剥离控制符/换行，防 PDF 内容注入。
    generated_at = _clean_text(report.get("generated_at"), 64)
    lines = [
        "Xuangge AI Platform - Dashboard Report (PDF skeleton)",
        f"Generated: {generated_at}",
        f"Window: last {min(_count(viz.get('days')) or 14, 90)} days",
        "",
        f"Tasks total: {_count(success.get('total'))}",
        f"Completed: {_count(success.get('completed'))}  "
        f"Failed: {_count(success.get('failed'))}",
        f"Success rate: {_pct(success.get('rate'))}",
        f"Collaboration tasks: {_count(collab.get('total'))}",
        f"Goals: {_count(budget.get('goal_count'))}  "
        f"Steps used: {_count(budget.get('total_steps_used'))}",
        f"Budget near limit: {_count(budget.get('near_limit'))}  "
        f"Exhausted: {_count(budget.get('exhausted'))}",
        f"Trend anomalies: {len(_rows(report.get('anomalies'), 20))}",
        f"Degraded sources: {degraded} (see HTML source health)",
        "",
        "Full Chinese detail, charts and anomaly notes:",
        "see the HTML report exported alongside this file.",
    ]
    content = ["BT /F1 13 Tf 56 780 Td 18 TL"]
    for index, line in enumerate(lines):
        safe = _pdf_escape(
            _clean_text(line, 120).encode("ascii", "replace").decode())
        content.append(f"({safe}) Tj" + (" T*" if index < len(lines) - 1
                                         else ""))
    content.append("ET")
    stream = "\n".join(content).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
        + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


def _reports_dir(data_dir: Path) -> Path:
    """导出目录校验：resolve 后须在 data_dir 内，拒绝 symlink。"""
    base = Path(data_dir).resolve()
    out_dir = Path(data_dir) / "reports"
    if out_dir.is_symlink():
        raise ValueError("拒绝：data/reports 为 symlink 目录")
    out_dir.mkdir(parents=True, exist_ok=True)
    if out_dir.is_symlink():
        raise ValueError("拒绝：data/reports 为 symlink 目录")
    resolved = out_dir.resolve()
    if resolved != base / "reports" or \
            not resolved.is_relative_to(base):
        raise ValueError("拒绝：导出目录不在 data_dir 内")
    return resolved


def _fsync_dir(path: Path) -> None:
    """目录 fsync（落盘目录项）；平台不支持时静默跳过。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def export_dashboard_report(data_dir: Path | None = None,
                            fmt: str = "both", days: int = 14,
                            now: datetime | None = None) -> dict:
    """导出到 data/reports/（原子落盘），返回路径与异常计数。

    文件名带毫秒+随机后缀防覆盖，目标已存在则换后缀重试；
    both 先把两份 payload 都写 tmp 并 fsync，再逐个 replace，
    避免只落一半时另一半还是旧文件；最后 fsync 目录。
    """
    if fmt not in REPORT_FORMATS:
        raise ValueError(f"fmt must be one of {REPORT_FORMATS}")
    data_dir = Path(data_dir) if data_dir else Path("data")
    if not isinstance(now, datetime):
        now = datetime.now().astimezone()
    report = build_dashboard_report(data_dir, days=days, now=now)
    out_dir = _reports_dir(data_dir)
    stamp = now.strftime("%Y%m%d-%H%M%S") + \
        f"-{now.microsecond // 1000:03d}"
    payloads: list[tuple[str, bytes]] = []
    if fmt in ("html", "both"):
        payloads.append(("html",
                         render_report_html(report).encode("utf-8")))
    if fmt in ("pdf", "both"):
        payloads.append(("pdf", render_report_pdf(report)))
    last_error: Exception | None = None
    for _attempt in range(10):
        suffix = secrets.token_hex(4)
        targets = [(out_dir / f"dashboard-report-{stamp}-{suffix}.{ext}",
                    payload) for ext, payload in payloads]
        if any(os.path.lexists(target) for target, _ in targets):
            continue  # 碰撞：换随机后缀重试，绝不覆盖已有报告
        tmps: list[tuple[Path, Path]] = []
        try:
            for target, payload in targets:
                tmp = out_dir / f".{target.name}." \
                    f"{secrets.token_hex(4)}.tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT
                             | os.O_EXCL, 0o600)
                tmps.append((tmp, target))
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            # 两份 tmp 全部就绪后才 replace（成对落盘）；
            # 先全查碰撞再逐个 replace，避免落一半才发现碰撞。
            for _tmp, target in tmps:
                if os.path.lexists(target):
                    raise FileExistsError(str(target))
            for tmp, target in tmps:
                os.replace(tmp, target)
            _fsync_dir(out_dir)
            return {"files": [str(target) for target, _ in targets],
                    "format": fmt,
                    "days": report["days"],
                    "anomalies": len(report["anomalies"]),
                    "source_health": report["source_health"],
                    "generated_at": report["generated_at"]}
        except FileExistsError as exc:
            last_error = exc
            for tmp, _target in tmps:
                tmp.unlink(missing_ok=True)
            continue
        except BaseException:
            for tmp, _target in tmps:
                tmp.unlink(missing_ok=True)
            raise
    raise FileExistsError(
        f"报告文件名碰撞重试耗尽: {last_error}")
