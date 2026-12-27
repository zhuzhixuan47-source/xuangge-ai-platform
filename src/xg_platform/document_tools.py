"""文档解析 / 数据分析 / 报告生成（只读解析 + 审批门写入，零成本）。

doc.parse：Markdown 大纲、CSV 表格统计、JSON 结构摘要、日志错误
聚合，限定项目目录、只读、有界。data.analyze：CSV 数值列统计
（均值/中位数/极值/趋势/异常点），纯标准库。报告生成把任务
结果、能力评估与回测汇总成 Markdown，写入一律走写审批门
（WriteApprovalGate，含 Cameron 批准的限定范围始终允许策略）：
范围内自动批准并执行，范围外保持 pending 等人工审批，绝不绕过。
不联网、不启动 Listener/SCM。
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import sqlite3
import statistics
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .project_readonly_handlers import (
    PROJECT_ROOT, ReadOnlyHandlerError, _is_reparse_point, _json,
    _open_binary_with_retry, _resolve_project_path,
)

MAX_DOC_BYTES = 512 * 1024
MAX_ROWS = 20_000
MAX_COLUMNS = 64
MAX_OUTLINE = 100
MAX_ANOMALIES = 20
MAX_REPORT_CHARS = 60_000
_DOC_SUFFIXES = {".md", ".csv", ".json", ".log", ".txt"}
_LEVEL_RE = re.compile(
    r"\b(CRITICAL|FATAL|ERROR|WARN(?:ING)?|INFO|DEBUG|TRACE)\b")
_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]*\)")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")


# ------------------------------------------------------------------ 读取
def _read_document(relative_path: str, *, root: Path | None = None,
                   suffixes=_DOC_SUFFIXES) -> tuple[Path, str]:
    path = _resolve_project_path(relative_path, root=root)
    if not path.is_file() or path.suffix.lower() not in suffixes:
        raise ReadOnlyHandlerError(
            "document type is not allowed (md/csv/json/log/txt only)")
    try:
        before = path.lstat()
        if _is_reparse_point(before):
            raise ReadOnlyHandlerError("symbolic links are not allowed")
        with _open_binary_with_retry(path) as stream:
            opened = os.fstat(stream.fileno())
            if _is_reparse_point(opened):
                raise ReadOnlyHandlerError("symbolic links are not allowed")
            if opened.st_size > MAX_DOC_BYTES:
                raise ReadOnlyHandlerError("document exceeds read limit")
            raw = stream.read(MAX_DOC_BYTES + 1)
        if len(raw) > MAX_DOC_BYTES:
            raise ReadOnlyHandlerError("document exceeds read limit")
        return path, raw.decode("utf-8")
    except ReadOnlyHandlerError:
        raise
    except (UnicodeError, OSError):
        raise ReadOnlyHandlerError(
            "document is not readable UTF-8 text") from None


def _num(value: str) -> float | None:
    text = value.strip().replace(",", "")
    if not text or text.lower() in ("nan", "inf", "-inf", "+inf"):
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _round(value: float | None, digits: int = 6):
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _safe_mean(values: list[float]) -> float:
    try:
        return statistics.fmean(values)
    except OverflowError:
        # fsum intermediate overflow (e.g. [1e308, 1e308]): scale first.
        return math.fsum(value / len(values) for value in values)


def _safe_median(values: list[float]) -> float:
    try:
        median = statistics.median(values)
    except OverflowError:
        median = math.inf
    if math.isfinite(median):
        return median
    low = statistics.median_low(values)
    high = statistics.median_high(values)
    return low / 2 + high / 2


def _safe_pstdev(values: list[float]) -> float | None:
    try:
        result = statistics.pstdev(values)
    except OverflowError:
        result = math.inf
    if math.isfinite(result):
        return result
    scale = max((abs(value) for value in values), default=0.0)
    if not scale:
        return 0.0
    scaled = statistics.pstdev([value / scale for value in values])
    result = scaled * scale
    return result if math.isfinite(result) else None


# -------------------------------------------------------------- CSV 基础
def _parse_csv(text: str) -> tuple[list[str], list[list[str]], int]:
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        raise ReadOnlyHandlerError(f"invalid CSV: {exc}") from None
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        raise ReadOnlyHandlerError("CSV document is empty")
    if len(rows) > MAX_ROWS + 1:
        raise ReadOnlyHandlerError("CSV row limit exceeded")
    width = max(len(row) for row in rows)
    if width > MAX_COLUMNS:
        raise ReadOnlyHandlerError("CSV column limit exceeded")
    ragged = sum(1 for row in rows if len(row) != width)
    rows = [row + [""] * (width - len(row)) for row in rows]
    first = rows[0]
    has_header = any(cell.strip() and _num(cell) is None
                     for cell in first)
    if has_header:
        header = [cell.strip() or f"col_{i + 1}"
                  for i, cell in enumerate(first)]
        data = rows[1:]
    else:
        header = [f"col_{i + 1}" for i in range(width)]
        data = rows
    return header, data, ragged


def _column_values(data: list[list[str]], index: int) -> list[str]:
    return [row[index] for row in data]


def _numeric_stats(values: list[float]) -> dict:
    if not values:
        return {}
    try:
        total = math.fsum(values)
    except OverflowError:
        total = None  # degrade: sum unrepresentable, other stats valid
    return {
        "count": len(values),
        "mean": _round(_safe_mean(values)),
        "median": _round(_safe_median(values)),
        "stdev": _round(_safe_pstdev(values)) if len(values) > 1
        else 0.0,
        "min": _round(min(values)),
        "max": _round(max(values)),
        "sum": _round(total),
    }


def _csv_summary(text: str) -> dict:
    header, data, ragged = _parse_csv(text)
    columns = []
    for index, name in enumerate(header):
        cells = _column_values(data, index)
        present = [c for c in cells if c.strip()]
        numbers = [n for c in present if (n := _num(c)) is not None]
        if present and len(numbers) == len(present):
            kind = "numeric"
        elif numbers:
            kind = "mixed"
        elif present:
            kind = "text"
        else:
            kind = "empty"
        entry = {
            "name": name, "type": kind,
            "non_empty": len(present),
            "empty": len(cells) - len(present),
            "unique": len(set(present)),
        }
        if numbers:
            entry["numeric"] = _numeric_stats(numbers)
        columns.append(entry)
    return {"rows": len(data), "columns": columns,
            "column_count": len(header), "ragged_rows": ragged}


# ------------------------------------------------------------ 文档解析
def _markdown_summary(text: str) -> dict:
    outline = []
    heading_counts: Counter = Counter()
    code_blocks = 0
    in_code = False
    tables = 0
    first_paragraph = ""
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("```"):
            if not in_code:
                code_blocks += 1
            in_code = not in_code
            continue
        if in_code:
            continue
        match = _HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            heading_counts[level] += 1
            if len(outline) < MAX_OUTLINE:
                outline.append({"level": level,
                                "title": match.group(2)[:160],
                                "line": lineno})
            continue
        if "|" in line and _TABLE_SEP_RE.match(line) \
                and "-" in line:
            tables += 1
        if not first_paragraph and stripped \
                and not stripped.startswith(("#", "-", "*", ">", "|")):
            first_paragraph = stripped[:300]
    return {
        "outline": outline,
        "heading_counts": {str(k): heading_counts[k]
                           for k in sorted(heading_counts)},
        "code_blocks": code_blocks,
        "links": len(_LINK_RE.findall(text)),
        "tables": tables,
        "first_paragraph": first_paragraph,
    }


def _json_summary(text: str) -> dict:
    try:
        value = json.loads(text)
    except RecursionError:
        raise ReadOnlyHandlerError(
            "JSON nesting exceeds depth limit") from None
    except ValueError as exc:
        raise ReadOnlyHandlerError(f"invalid JSON: {exc.msg}") from None
    type_counts: Counter = Counter()
    max_depth = 0
    nodes = 0
    stack = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > 200_000:
            raise ReadOnlyHandlerError("JSON node limit exceeded")
        max_depth = max(max_depth, depth)
        if isinstance(node, dict):
            type_counts["object"] += 1
            stack.extend((v, depth + 1) for v in node.values())
        elif isinstance(node, list):
            type_counts["array"] += 1
            stack.extend((v, depth + 1) for v in node)
        elif isinstance(node, bool):
            type_counts["boolean"] += 1
        elif isinstance(node, (int, float)):
            type_counts["number"] += 1
        elif isinstance(node, str):
            type_counts["string"] += 1
        else:
            type_counts["null"] += 1

    def shape(node, depth=0):
        # Hard depth cap for both containers: deeply nested arrays
        # must not recurse into RecursionError.
        if depth >= 3:
            if isinstance(node, dict):
                return {"type": "object", "keys": len(node)}
            if isinstance(node, list):
                return {"type": "array", "length": len(node)}
            return {"type": type(node).__name__}
        if isinstance(node, dict):
            return {"type": "object", "keys": {
                key: shape(node[key], depth + 1)
                for key in list(node)[:20]}}
        if isinstance(node, list):
            return {"type": "array", "length": len(node),
                    "item": shape(node[0], depth + 1) if node else None}
        return {"type": type(node).__name__}

    summary = {"root_type": type(value).__name__,
               "max_depth": max_depth, "nodes": nodes,
               "type_counts": dict(sorted(type_counts.items())),
               "shape": shape(value)}
    if isinstance(value, dict):
        summary["top_keys"] = list(value)[:50]
    if isinstance(value, list):
        summary["length"] = len(value)
    return summary


def _log_summary(text: str) -> dict:
    lines = text.splitlines()
    levels: Counter = Counter()
    errors: Counter = Counter()
    timestamps = []
    for line in lines:
        match = _LEVEL_RE.search(line)
        if match:
            level = match.group(1)
            level = "WARN" if level.startswith("WARN") else level
            levels[level] += 1
            if level in ("ERROR", "CRITICAL", "FATAL"):
                message = _TS_RE.sub("", line)
                message = re.sub(r"\d+", "#", message).strip(" -[]:")[:160]
                if message:
                    errors[message] += 1
        ts = _TS_RE.search(line)
        if ts:
            timestamps.append(ts.group(0))
    return {
        "level_counts": dict(sorted(levels.items())),
        "error_lines": sum(levels.get(k, 0)
                           for k in ("ERROR", "CRITICAL", "FATAL")),
        "top_errors": [{"message": msg, "count": count}
                       for msg, count in errors.most_common(10)],
        "first_timestamp": timestamps[0] if timestamps else None,
        "last_timestamp": timestamps[-1] if timestamps else None,
    }


def parse_document_text(name: str, text: str) -> dict:
    """Pure structured parse by suffix (md/csv/json/log/txt)."""
    suffix = Path(name).suffix.lower()
    base = {"path": name, "lines": len(text.splitlines()),
            "chars": len(text),
            "bytes": len(text.encode("utf-8"))}
    if suffix == ".md":
        return {**base, "format": "markdown",
                **_markdown_summary(text)}
    if suffix == ".csv":
        return {**base, "format": "csv", **_csv_summary(text)}
    if suffix == ".json":
        return {**base, "format": "json", **_json_summary(text)}
    if suffix == ".log" or (suffix == ".txt"
                            and _LEVEL_RE.search(text)):
        return {**base, "format": "log", **_log_summary(text)}
    if suffix == ".txt":
        words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}",
                           text)
        return {**base, "format": "text",
                "words": len(text.split()),
                "top_terms": [{"term": term, "count": count}
                              for term, count in
                              Counter(words).most_common(10)]}
    raise ReadOnlyHandlerError(
        "document type is not allowed (md/csv/json/log/txt only)")


def doc_parse(arguments: dict) -> str:
    """Tool handler: structured read-only document parse."""
    if set(arguments) != {"path"}:
        raise ReadOnlyHandlerError("path is required")
    _path, text = _read_document(arguments["path"])
    return _json(parse_document_text(arguments["path"], text))


# ------------------------------------------------------------ 数据分析
def _trend(values: list[float]) -> dict:
    n = len(values)
    if n < 2:
        return {"direction": "flat", "slope_per_row": 0.0,
                "first": _round(values[0]) if values else None,
                "last": _round(values[-1]) if values else None,
                "change_pct": None}
    x_mean = (n - 1) / 2
    # Scale huge magnitudes down so slope arithmetic cannot overflow.
    magnitude = max((abs(v) for v in values), default=0.0) or 1.0
    scaled = [v / magnitude for v in values]
    y_mean = _safe_mean(scaled)
    denom = sum((i - x_mean) ** 2 for i in range(n))
    slope_scaled = sum((i - x_mean) * (v - y_mean)
                       for i, v in enumerate(scaled)) / denom \
        if denom else 0.0
    slope = slope_scaled * magnitude
    scale = abs(y_mean) if y_mean else 1.0
    relative = slope_scaled * (n - 1) / scale
    direction = "up" if relative > 0.02 else \
        "down" if relative < -0.02 else "flat"
    change = None
    if values[0]:
        change = _round((values[-1] - values[0]) / abs(values[0]) * 100, 4)
    return {"direction": direction, "slope_per_row": _round(slope),
            "first": _round(values[0]), "last": _round(values[-1]),
            "change_pct": change}


def _anomalies(values: list[float]) -> list[dict]:
    if len(values) < 4:
        return []
    ordered = sorted(values)
    q1 = ordered[len(ordered) // 4]
    q3 = ordered[(3 * len(ordered)) // 4]
    iqr = q3 - q1
    mean = _safe_mean(values)
    stdev = _safe_pstdev(values) or 0.0
    found = []
    for index, value in enumerate(values):
        zscore = abs(value - mean) / stdev if stdev else 0.0
        iqr_out = bool(iqr) and (value < q1 - 1.5 * iqr
                                 or value > q3 + 1.5 * iqr)
        if zscore > 3 or iqr_out:
            found.append({"row": index, "value": _round(value),
                          "zscore": _round(zscore, 3),
                          "method": "zscore>3" if zscore > 3
                          else "iqr_outlier"})
            if len(found) >= MAX_ANOMALIES:
                break
    return found


def analyze_csv_text(text: str, column: str = "") -> dict:
    """Pure CSV numeric analysis: stats, trend, anomalies per column."""
    header, data, ragged = _parse_csv(text)
    if column:
        if column not in header:
            raise ReadOnlyHandlerError(
                f"column not found: {column} (have {header})")
        indexes = [header.index(column)]
    else:
        indexes = list(range(len(header)))
    columns = []
    for index in indexes:
        cells = _column_values(data, index)
        pairs = [(i, n) for i, c in enumerate(cells)
                 if (n := _num(c)) is not None]
        present = [c for c in cells if c.strip()]
        entry = {"name": header[index],
                 "non_empty": len(present),
                 "numeric_count": len(pairs)}
        if pairs:
            values = [n for _i, n in pairs]
            entry["stats"] = _numeric_stats(values)
            entry["trend"] = _trend(values)
            anomalies = _anomalies(values)
            for anomaly in anomalies:  # map back to data row index
                anomaly["row"] = pairs[anomaly["row"]][0]
            entry["anomalies"] = anomalies
        else:
            entry["stats"] = None
            entry["top_values"] = [
                {"value": value[:80], "count": count}
                for value, count in Counter(present).most_common(5)]
        columns.append(entry)
    if column and not columns[0]["numeric_count"]:
        raise ReadOnlyHandlerError(
            f"column {column} has no numeric values")
    return {"rows": len(data), "ragged_rows": ragged,
            "columns": columns}


def data_analyze(arguments: dict) -> str:
    """Tool handler: CSV numeric analysis (read-only, bounded)."""
    if set(arguments) != {"path", "column"}:
        raise ReadOnlyHandlerError("path and column are required")
    column = arguments["column"]
    if not isinstance(column, str) or len(column) > 128:
        raise ReadOnlyHandlerError("invalid column name")
    _path, text = _read_document(arguments["path"], suffixes={".csv"})
    result = analyze_csv_text(text, column.strip())
    return _json({"path": arguments["path"], **result})


# ------------------------------------------------------------ 报告生成
def _ro_rows(db_path: Path, query: str) -> list[dict]:
    if not db_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(
                Path(db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query).fetchall()]
    except sqlite3.Error:
        return []


def _md_cell(value) -> str:
    return str(value if value is not None else "—").replace(
        "|", "\\|").replace("\n", " ")[:200]


def build_platform_report(*, data_dir: str | Path,
                          title: str = "轩哥AI智能体平台运行报告",
                          generated_at: str | None = None,
                          include_backtests: bool = True) -> str:
    """汇总任务/评估/目标/回测为 Markdown（纯本地只读聚合）。"""
    from .agent_improvement import collect_evaluation, format_evaluation

    data_dir = Path(data_dir)
    stamp = generated_at or datetime.now().astimezone().strftime(
        "%Y-%m-%d %H:%M:%S %Z")
    lines = [f"# {title}", "",
             f"生成时间：{stamp} · 本地离线汇总 · "
             "模拟/纸面状态，非实盘，不构成投资建议", ""]
    evaluation = collect_evaluation(data_dir)
    lines += ["## 能力评估", "", "```",
              format_evaluation(evaluation), "```", ""]
    tasks = _ro_rows(
        data_dir / "agent_state.sqlite3",
        "SELECT task_id, goal, tool_id, status, verdict, created_at "
        "FROM agent_tasks ORDER BY created_at DESC LIMIT 20")
    lines += ["## 最近任务", ""]
    if tasks:
        lines += ["| 时间 | 目标 | 工具 | 状态 | 审计 |",
                  "|---|---|---|---|---|"]
        lines += [
            f"| {_md_cell(t.get('created_at'))} | "
            f"{_md_cell(t.get('goal'))} | {_md_cell(t.get('tool_id'))} | "
            f"{_md_cell(t.get('status'))} | {_md_cell(t.get('verdict'))} |"
            for t in tasks]
    else:
        lines.append("暂无任务记录。")
    goals = _ro_rows(
        data_dir / "agent_state.sqlite3",
        "SELECT title, status, steps_used, max_steps, cost_used_usd, "
        "verdict FROM agent_goals ORDER BY created_at DESC LIMIT 20")
    lines += ["", "## 自主目标", ""]
    if goals:
        lines += ["| 目标 | 状态 | 步数 | 模拟成本 USD | 验收 |",
                  "|---|---|---|---|---|"]
        lines += [
            f"| {_md_cell(g.get('title'))} | {_md_cell(g.get('status'))} | "
            f"{g.get('steps_used')}/{g.get('max_steps')} | "
            f"{g.get('cost_used_usd')} | {_md_cell(g.get('verdict'))} |"
            for g in goals]
    else:
        lines.append("暂无目标记录。")
    if include_backtests:
        lines += ["", "## 策略回测汇总（模拟）", ""]
        folder = data_dir / "candles"
        files = sorted(folder.glob("*.json")) if folder.is_dir() else []
        if not files:
            lines.append("暂无 K 线数据（先跑 tools/fetch_candles.py）。")
        for path in files[:6]:
            try:
                from .candle_data import load_candles
                from .strategies import compare_strategies
                meta, candles = load_candles(path)
                if len(candles) < 30:
                    lines.append(f"- {path.name}：K 线不足 30 根，跳过。")
                    continue
                symbol = meta.get("inst_id") or "BTC-USDT-SWAP"
                last = candles[-1].close
                qty = round(5000.0 / last, 6) if last > 0 else 0.1
                rows = compare_strategies(candles, symbol=symbol, qty=qty)
            except Exception as exc:  # 损坏数据降级，不拖垮报告
                lines.append(
                    f"- {path.name}：回测读取失败（{type(exc).__name__}）。")
                continue
            lines += [f"### {path.name}（{len(candles)} 根）", "",
                      "| 策略 | 收益% | 最大回撤% | 交易数 | 胜率% |",
                      "|---|---|---|---|---|"]
            for row in rows:
                lines.append(
                    f"| {_md_cell(row.get('strategy'))} | "
                    f"{row.get('total_return_pct')} | "
                    f"{row.get('max_drawdown_pct')} | "
                    f"{row.get('trades')} | {row.get('win_rate_pct')} |")
            lines.append("")
    lines += ["", "---",
              "由 document_tools.build_platform_report 生成；"
              "写入经写审批门审计。", ""]
    report = "\n".join(lines)
    if len(report) > MAX_REPORT_CHARS:
        report = report[:MAX_REPORT_CHARS] + "\n…（报告已截断）\n"
    return report


_REPORT_SUFFIXES = {".txt", ".md", ".py", ".json", ".toml", ".yaml",
                    ".yml", ".ini", ".log", ".xml", ".csv"}
_REPORT_FORBIDDEN = {".git", ".venv", "venv", "node_modules",
                     "__pycache__", ".env", "secrets", "credentials"}


def _validate_report_output(output_path, root: Path) -> Path:
    """Validate report target inside root BEFORE any mkdir.

    Mirrors WriteApprovalGate.validate_write_target component rules
    but tolerates not-yet-existing parent directories (submit_report
    creates them); existing ancestors must be real directories, never
    symlink/reparse points, so mkdir cannot escape the project.
    Returns the parent directory to create.
    """
    if not isinstance(output_path, str) or not output_path \
            or "\x00" in output_path or len(output_path) > 512 \
            or output_path.startswith(("/", "\\")) \
            or ":" in output_path:
        raise ReadOnlyHandlerError(
            "report output_path must be a project-relative path")
    parts = output_path.replace("\\", "/").split("/")
    for part in parts:
        if (part in ("", ".", "..") or part.endswith((".", " "))
                or part.startswith(".")
                or part.rstrip(" .").casefold() in _REPORT_FORBIDDEN):
            raise ReadOnlyHandlerError(
                "report output_path component is not allowed")
    if Path(parts[-1]).suffix.lower() not in _REPORT_SUFFIXES:
        raise ReadOnlyHandlerError(
            "report output_path file type is not allowed")
    try:
        base = root.resolve(strict=True)
    except OSError:
        raise ReadOnlyHandlerError(
            "report root does not exist") from None
    current = base
    for part in parts[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break  # remaining parents will be created under base
        except OSError:
            raise ReadOnlyHandlerError(
                "report output_path is not accessible") from None
        if _is_reparse_point(info) or not current.is_dir():
            raise ReadOnlyHandlerError(
                "report output_path parent is not a real directory")
    parent = base.joinpath(*parts[:-1]) if len(parts) > 1 else base
    target = parent / parts[-1]
    try:
        if _is_reparse_point(target.lstat()):
            raise ReadOnlyHandlerError(
                "report output_path target is a symbolic link")
    except FileNotFoundError:
        pass
    return parent


def submit_report(*, root: str | Path = PROJECT_ROOT,
                  data_dir: str | Path | None = None,
                  output_path: str = "data/reports/platform_report.md",
                  agent_id: str = "engineering",
                  title: str = "轩哥AI智能体平台运行报告") -> dict:
    """生成报告并经写审批门落盘（始终允许范围内自动执行）。"""
    from .write_approval import WriteApprovalGate

    root = Path(root)
    # Scope check first: out-of-scope paths create no directories.
    parent = _validate_report_output(output_path, root)
    data_dir = Path(data_dir) if data_dir else root / "data"
    content = build_platform_report(data_dir=data_dir, title=title)
    # 报告目录由本地工具创建；文件写入本身仍走审批门。
    parent.mkdir(parents=True, exist_ok=True)
    gate = WriteApprovalGate.from_config(
        root=root, db_path=data_dir / "approvals.sqlite3",
        config_path=root / "config" / "write_policy.json")
    request = gate.submit(
        agent_id=agent_id, path=output_path, content=content,
        summary=f"生成平台运行报告 {output_path}")
    executed = False
    if request["status"] == "approved":
        gate.execute(request["request_id"])
        executed = True
    return {"request_id": request["request_id"],
            "status": "executed" if executed else request["status"],
            "path": output_path, "executed": executed,
            "bytes": len(content.encode("utf-8")),
            "decided_by": request.get("decided_by")}
