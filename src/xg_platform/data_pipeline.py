"""本地数据管道与 ETL：CSV/JSON 校验→清洗→转换→质量门→入库/报告。

全本地、零成本：输入限定项目目录内 CSV/JSON（复用只读文档读取的
路径/符号链接/大小边界），清洗做空值归一、类型推断/按 schema 强制
转换、去重、必填行剔除；质量评分 = 完整性/一致性/异常率加权，
低于阈值（质量门）整批拒绝，绝不落知识库、不写报告。报告落盘
一律走写审批门（WriteApprovalGate，含限定范围始终允许策略），
范围外保持 pending 等人工审批。定时模板只生成只读检查规则
（规则→队列→对话只读路由），自动加载仍需人工运行本管道。
不联网、不启动 Listener/SCM。
"""
from __future__ import annotations

import json
import math
import re
import statistics
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .document_tools import (
    MAX_COLUMNS, MAX_ROWS, _parse_csv, _read_document,
    _validate_report_output,
)
from .project_readonly_handlers import PROJECT_ROOT, ReadOnlyHandlerError

MAX_CELL_CHARS = 10_000
DEFAULT_MIN_QUALITY = 70.0
_TYPES = ("int", "float", "bool", "date", "string")
_NULL_TOKENS = frozenset(
    {"", "null", "none", "n/a", "na", "nil", "-", "—"})
_BOOL_TRUE = frozenset({"true", "yes", "y", "1", "是", "真"})
_BOOL_FALSE = frozenset({"false", "no", "n", "0", "否", "假"})
_REPORT_PATH_RE = re.compile(
    r"data/reports/[A-Za-z0-9_\-\u4e00-\u9fff]{1,80}\.md")
_INPUT_PATH_RE = re.compile(
    r"[A-Za-z0-9_\-\u4e00-\u9fff]+(?:/[A-Za-z0-9_\-\u4e00-\u9fff]+)*"
    r"\.(?:csv|json)")


class PipelineError(ValueError):
    """管道输入/配置不合法（fail-closed，不产生任何写入）。"""


# ------------------------------------------------------------------ 解析
def _dedupe_columns(columns: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    result = []
    for column in columns:
        name = str(column).strip() or "col"
        if len(name) > 120:
            raise PipelineError("列名过长（上限 120 字符）")
        count = seen.get(name, 0) + 1
        seen[name] = count
        result.append(name if count == 1 else f"{name}_{count}")
    return result


def parse_dataset_text(name: str, text: str) -> dict:
    """解析 CSV/JSON 文本为 {columns, records, ragged_rows}。"""
    if not isinstance(text, str) or not text.strip():
        raise PipelineError("数据集为空")
    suffix = Path(str(name)).suffix.casefold()
    if suffix == ".csv":
        try:
            header, data, ragged = _parse_csv(text)
        except ReadOnlyHandlerError as exc:
            raise PipelineError(str(exc)) from None
        columns = _dedupe_columns(header)
        records = [dict(zip(columns, row)) for row in data]
        return {"columns": columns, "records": records,
                "ragged_rows": ragged, "format": "csv"}
    if suffix == ".json":
        try:
            payload = json.loads(text)
        except (ValueError, RecursionError):
            raise PipelineError("JSON 解析失败") from None
        if isinstance(payload, dict):
            for key in ("records", "data", "rows", "items"):
                if isinstance(payload.get(key), list):
                    payload = payload[key]
                    break
            else:
                payload = [payload]
        if not isinstance(payload, list) or not payload:
            raise PipelineError(
                "JSON 数据集须为对象数组（或含 records/data 数组）")
        if len(payload) > MAX_ROWS:
            raise PipelineError("JSON 行数超上限")
        columns: list[str] = []
        records = []
        for item in payload:
            if not isinstance(item, dict):
                raise PipelineError("JSON 每行须为对象")
            record = {}
            for key, value in item.items():
                column = str(key)
                if column not in columns:
                    columns.append(column)
                    if len(columns) > MAX_COLUMNS:
                        raise PipelineError("JSON 列数超上限")
                if isinstance(value, (dict, list)):
                    value = json.dumps(
                        value, ensure_ascii=False, sort_keys=True)
                if isinstance(value, str) \
                        and len(value) > MAX_CELL_CHARS:
                    raise PipelineError("单元格过长")
                record[column] = value
            records.append(record)
        columns = _dedupe_columns(columns)
        # 列名去重后与原键可能不一致时按位置重映射（同名键在
        # JSON 对象内本就被解析器合并，这里仅处理空白列名）。
        return {"columns": columns, "records": records,
                "ragged_rows": 0, "format": "json"}
    raise PipelineError("仅支持 .csv / .json 数据集")


# ------------------------------------------------------------------ 清洗
def validate_schema(schema: Any, columns: list[str]) -> dict:
    if schema is None:
        return {}
    if not isinstance(schema, dict):
        raise PipelineError("schema 须为对象 {列名: {type, required}}")
    result = {}
    for column, spec in schema.items():
        if column not in columns:
            raise PipelineError(f"schema 列不存在：{column}")
        if isinstance(spec, str):
            spec = {"type": spec}
        if not isinstance(spec, dict) \
                or set(spec) - {"type", "required"}:
            raise PipelineError(f"schema[{column}] 字段不合法")
        type_name = spec.get("type", "string")
        if type_name not in _TYPES:
            raise PipelineError(
                f"schema[{column}].type 须为 {_TYPES} 之一")
        required = spec.get("required", False)
        if not isinstance(required, bool):
            raise PipelineError(f"schema[{column}].required 须为布尔")
        result[column] = {"type": type_name, "required": required}
    return result


def _is_null(value: Any) -> bool:
    return value is None or (
        isinstance(value, str)
        and value.strip().casefold() in _NULL_TOKENS)


def _coerce(value: Any, type_name: str) -> tuple[Any, bool]:
    """返回 (转换值, 是否成功)。bool 不冒充 int。"""
    try:
        if type_name == "string":
            if isinstance(value, bool):
                return ("true" if value else "false"), True
            return str(value).strip(), True
        if type_name == "bool":
            if isinstance(value, bool):
                return value, True
            text = str(value).strip().casefold()
            if text in _BOOL_TRUE:
                return True, True
            if text in _BOOL_FALSE:
                return False, True
            return None, False
        if type_name in ("int", "float"):
            if isinstance(value, bool):
                return None, False
            number = float(str(value).strip().replace(",", ""))
            if not math.isfinite(number):
                return None, False
            if type_name == "int":
                if number != int(number):
                    return None, False
                return int(number), True
            return number, True
        if type_name == "date":
            text = str(value).strip()
            for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S",
                        "%Y-%m-%dT%H:%M:%S"):
                try:
                    parsed = datetime.strptime(text, fmt)
                    return parsed.date().isoformat(), True
                except ValueError:
                    continue
            return date.fromisoformat(text).isoformat(), True
    except (ValueError, OverflowError):
        return None, False
    return None, False  # pragma: no cover


def _infer_type(values: list[Any]) -> str:
    """按非空值可转换比例推断列类型（≥80% 才认定）。"""
    if not values:
        return "string"
    for type_name in ("int", "float", "bool", "date"):
        ok = sum(1 for v in values if _coerce(v, type_name)[1])
        # bool 的 1/0 与 int 重叠：纯 0/1 列优先 int（上序已保证）。
        if type_name == "bool" and all(
                str(v).strip() in ("0", "1") for v in values):
            continue
        if ok / len(values) >= 0.8:
            return type_name
    return "string"


def _anomaly_count(values: list[float]) -> int:
    if len(values) < 4:
        return 0
    ordered = sorted(values)
    def quantile(p: float) -> float:
        pos = (len(ordered) - 1) * p
        low = math.floor(pos)
        high = math.ceil(pos)
        if low == high:
            return ordered[int(pos)]
        return ordered[low] * (high - pos) + ordered[high] * (pos - low)
    q1, q3 = quantile(0.25), quantile(0.75)
    iqr = q3 - q1
    if iqr <= 0:
        median = statistics.median(ordered)
        return sum(1 for v in values if v != median) \
            if len(set(values)) > 1 else 0
    low, high = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    return sum(1 for v in values if v < low or v > high)


def clean_dataset(columns: list[str], records: list[dict], *,
                  schema: dict | None = None,
                  dedupe_keys: list[str] | None = None,
                  ragged_rows: int = 0) -> dict:
    """清洗 + 质量评分。纯计算，不写任何文件。"""
    if not columns or len(columns) > MAX_COLUMNS:
        raise PipelineError("列数不合法")
    if len(records) > MAX_ROWS:
        raise PipelineError("行数超上限")
    schema = validate_schema(schema, columns)
    if dedupe_keys is not None:
        if not isinstance(dedupe_keys, list) or not dedupe_keys \
                or any(k not in columns for k in dedupe_keys):
            raise PipelineError("dedupe_keys 须为存在的列名列表")

    input_rows = len(records)
    total_cells = input_rows * len(columns)
    null_cells = 0
    trimmed_cells = 0
    normalized: list[dict] = []
    for record in records:
        row = {}
        for column in columns:
            value = record.get(column)
            if isinstance(value, str) and value != value.strip():
                trimmed_cells += 1
            if _is_null(value):
                null_cells += 1
                row[column] = None
            else:
                row[column] = value.strip() \
                    if isinstance(value, str) else value
        normalized.append(row)

    column_types = {}
    for column in columns:
        if column in schema:
            column_types[column] = schema[column]["type"]
        else:
            values = [r[column] for r in normalized
                      if r[column] is not None]
            column_types[column] = _infer_type(values)

    type_errors = 0
    converted_cells = 0
    cleaned: list[dict] = []
    dropped_empty = dropped_required = 0
    for row in normalized:
        if all(v is None for v in row.values()):
            dropped_empty += 1
            continue
        out = {}
        for column in columns:
            value = row[column]
            if value is None:
                out[column] = None
                continue
            coerced, ok = _coerce(value, column_types[column])
            if not ok:
                type_errors += 1
                out[column] = None
            else:
                if coerced != value:
                    converted_cells += 1
                out[column] = coerced
        if any(schema.get(c, {}).get("required")
               and out[c] is None for c in columns):
            dropped_required += 1
            continue
        cleaned.append(out)

    seen: set = set()
    deduped: list[dict] = []
    duplicates = 0
    for row in cleaned:
        key = tuple(row[k] for k in dedupe_keys) if dedupe_keys \
            else tuple(row[c] for c in columns)
        marker = json.dumps(key, ensure_ascii=False, default=str)
        if marker in seen:
            duplicates += 1
            continue
        seen.add(marker)
        deduped.append(row)

    numeric_cells = anomalies = 0
    for column in columns:
        if column_types[column] in ("int", "float"):
            values = [float(r[column]) for r in deduped
                      if r[column] is not None]
            numeric_cells += len(values)
            anomalies += _anomaly_count(values)

    non_null = max(0, total_cells - null_cells)
    completeness = (non_null / total_cells) if total_cells else 0.0
    # 类型错误比重复行更伤一致性（权重 2）；异常率放大 3 倍计分，
    # 避免少量离群值被大样本稀释到无感。
    consistency = 1.0 - min(
        1.0, (2 * type_errors + duplicates + ragged_rows)
        / max(1, non_null)) if non_null else 0.0
    anomaly_rate = (anomalies / numeric_cells) if numeric_cells else 0.0
    anomaly_score = 1.0 - min(1.0, anomaly_rate * 3)
    score = round(100 * (0.4 * completeness + 0.35 * consistency
                         + 0.25 * anomaly_score), 2) if deduped else 0.0
    grade = ("A" if score >= 90 else "B" if score >= 80 else
             "C" if score >= 70 else "D" if score >= 60 else "E")
    return {
        "columns": columns,
        "records": deduped,
        "column_types": column_types,
        "stats": {
            "input_rows": input_rows,
            "output_rows": len(deduped),
            "dropped_empty_rows": dropped_empty,
            "dropped_required_rows": dropped_required,
            "duplicates_removed": duplicates,
            "null_cells": null_cells,
            "type_errors": type_errors,
            "trimmed_cells": trimmed_cells,
            "converted_cells": converted_cells,
            "ragged_rows": ragged_rows,
            "anomalies": anomalies,
            "numeric_cells": numeric_cells,
        },
        "quality": {
            "score": score, "grade": grade,
            "completeness": round(completeness, 4),
            "consistency": round(consistency, 4),
            "anomaly_rate": round(anomaly_rate, 4),
            "anomaly_score": round(anomaly_score, 4),
            "weights": {"completeness": 0.4, "consistency": 0.35,
                        "anomaly": 0.25},
        },
    }


# ------------------------------------------------------------------ 转换
def transform_dataset(columns: list[str], records: list[dict], *,
                      select: list[str] | None = None,
                      rename: dict | None = None,
                      sort_by: str | None = None,
                      descending: bool = False,
                      limit: int | None = None) -> dict:
    out_columns = list(columns)
    out_records = [dict(r) for r in records]
    if select is not None:
        if not isinstance(select, list) or not select \
                or any(c not in columns for c in select) \
                or len(set(select)) != len(select):
            raise PipelineError("select 须为不重复的存在列名列表")
        out_columns = list(select)
        out_records = [{c: r.get(c) for c in out_columns}
                       for r in out_records]
    if rename is not None:
        if not isinstance(rename, dict) or not rename:
            raise PipelineError("rename 须为非空对象 {旧列: 新列}")
        for old, new in rename.items():
            if old not in out_columns or not isinstance(new, str) \
                    or not new.strip() or len(new.strip()) > 120:
                raise PipelineError(f"rename 不合法：{old}→{new}")
        renamed = [rename.get(c, c).strip() if c in rename else c
                   for c in out_columns]
        if len(set(renamed)) != len(renamed):
            raise PipelineError("rename 后列名重复")
        out_records = [
            {(rename.get(c, c).strip() if c in rename else c): r.get(c)
             for c in out_columns} for r in out_records]
        out_columns = renamed
    if sort_by is not None:
        if sort_by not in out_columns:
            raise PipelineError(f"sort_by 列不存在：{sort_by}")
        out_records.sort(
            key=lambda r: (r.get(sort_by) is None,
                           str(r.get(sort_by))),
            reverse=bool(descending))
        # 数值列按数值序重排（字符串序会把 10 排在 2 前）。
        values = [r.get(sort_by) for r in out_records
                  if r.get(sort_by) is not None]
        if values and all(isinstance(v, (int, float))
                          and not isinstance(v, bool) for v in values):
            present = [r for r in out_records
                       if r.get(sort_by) is not None]
            absent = [r for r in out_records
                      if r.get(sort_by) is None]
            present.sort(key=lambda r: r[sort_by],
                         reverse=bool(descending))
            out_records = present + absent
    if limit is not None:
        if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
            raise PipelineError("limit 须为 1..20000 整数")
        out_records = out_records[:limit]
    return {"columns": out_columns, "records": out_records}


# ------------------------------------------------------------------ 报告
def _md_cell(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("|", "\\|").replace("\n", " ")[:200]


def build_dataset_report(*, title: str, source: str, columns: list[str],
                         records: list[dict], column_types: dict,
                         stats: dict, quality: dict,
                         min_quality: float) -> str:
    lines = [
        f"# {title}", "",
        f"- 来源：`{source}`（本地数据管道，零成本）",
        f"- 行数：输入 {stats['input_rows']} → 输出 "
        f"{stats['output_rows']}（空行剔除 "
        f"{stats['dropped_empty_rows']}、必填缺失剔除 "
        f"{stats['dropped_required_rows']}、去重 "
        f"{stats['duplicates_removed']}）",
        f"- 清洗：空值 {stats['null_cells']}、类型错误 "
        f"{stats['type_errors']}、类型转换 {stats['converted_cells']}、"
        f"异常值 {stats['anomalies']}",
        "",
        "## 数据质量", "",
        f"- 总分 **{quality['score']} / 100（{quality['grade']}）**"
        f"，质量门阈值 {min_quality}",
        f"- 完整性 {quality['completeness']:.2%}（权重 40%）",
        f"- 一致性 {quality['consistency']:.2%}（权重 35%，"
        "类型错误权重 2，扣重复/参差行）",
        f"- 异常率 {quality['anomaly_rate']:.2%}（权重 25%，"
        "数值列 IQR 离群，计分放大 3 倍）",
        "",
        "## 列与类型", "",
        "| 列 | 类型 | 非空 | 数值均值 |", "|---|---|---|---|",
    ]
    for column in columns:
        values = [r.get(column) for r in records
                  if r.get(column) is not None]
        numeric = [float(v) for v in values
                   if isinstance(v, (int, float))
                   and not isinstance(v, bool)]
        mean = f"{statistics.fmean(numeric):.4g}" if numeric else "-"
        lines.append(
            f"| {_md_cell(column)} | {column_types.get(column, '-')} "
            f"| {len(values)} | {mean} |")
    lines += ["", f"## 数据预览（前 {min(20, len(records))} 行）", ""]
    if records:
        lines.append("| " + " | ".join(_md_cell(c) for c in columns)
                     + " |")
        lines.append("|" + "---|" * len(columns))
        for record in records[:20]:
            lines.append("| " + " | ".join(
                _md_cell(record.get(c)) for c in columns) + " |")
    else:
        lines.append("（无输出行）")
    lines += ["", "---",
              "由 data_pipeline 生成；报告写入经写审批门审计，"
              "质量门未通过的数据不会入库。", ""]
    return "\n".join(lines)


# ------------------------------------------------------------------ 管道
def run_pipeline(*, input_path: str,
                 root: str | Path = PROJECT_ROOT,
                 data_dir: str | Path | None = None,
                 schema: dict | None = None,
                 dedupe_keys: list[str] | None = None,
                 select: list[str] | None = None,
                 rename: dict | None = None,
                 sort_by: str | None = None,
                 descending: bool = False,
                 limit: int | None = None,
                 min_quality: float = DEFAULT_MIN_QUALITY,
                 load_knowledge: bool = False,
                 report_path: str | None = None,
                 title: str | None = None) -> dict:
    """跑完整管道。质量门未过返回 rejected_quality 且零写入。"""
    if isinstance(min_quality, bool) \
            or not isinstance(min_quality, (int, float)) \
            or not math.isfinite(min_quality) \
            or not 0 <= min_quality <= 100:
        raise PipelineError("min_quality 须为 0..100")
    root = Path(root)
    data_dir = Path(data_dir) if data_dir else root / "data"
    try:
        _path, text = _read_document(
            input_path, root=root, suffixes={".csv", ".json"})
    except ReadOnlyHandlerError as exc:
        raise PipelineError(str(exc)) from None
    parsed = parse_dataset_text(input_path, text)
    cleaned = clean_dataset(
        parsed["columns"], parsed["records"], schema=schema,
        dedupe_keys=dedupe_keys, ragged_rows=parsed["ragged_rows"])
    transformed = transform_dataset(
        cleaned["columns"], cleaned["records"], select=select,
        rename=rename, sort_by=sort_by, descending=descending,
        limit=limit)
    columns, records = transformed["columns"], transformed["records"]
    column_types = {
        (rename.get(c, c).strip() if rename and c in rename else c):
        cleaned["column_types"][c]
        for c in cleaned["columns"] if c in columns or rename}
    column_types = {c: column_types.get(c, "string") for c in columns}
    quality, stats = cleaned["quality"], cleaned["stats"]
    report_title = (title or f"数据管道报告：{Path(input_path).name}")
    if len(report_title) > 200:
        raise PipelineError("title 过长")
    result = {
        "status": "completed", "input_path": input_path,
        "format": parsed["format"], "columns": columns,
        "column_types": column_types, "records": records,
        "stats": stats, "quality": quality,
        "min_quality": float(min_quality),
        "knowledge_doc_id": None, "report": None,
    }
    if quality["score"] < float(min_quality):
        result["status"] = "rejected_quality"
        return result
    content = build_dataset_report(
        title=report_title, source=input_path, columns=columns,
        records=records, column_types=column_types, stats=stats,
        quality=quality, min_quality=float(min_quality))
    result["report_content"] = content
    if load_knowledge:
        from .knowledge_base import KnowledgeBase
        kb = KnowledgeBase(data_dir / "knowledge.sqlite3")
        result["knowledge_doc_id"] = kb.add_document(
            title=report_title,
            source_label=f"pipeline:{input_path}", content=content)
    if report_path is not None:
        if not isinstance(report_path, str) \
                or not _REPORT_PATH_RE.fullmatch(report_path):
            raise PipelineError(
                "report_path 限 data/reports/<名称>.md")
        from .write_approval import WriteApprovalGate
        parent = _validate_report_output(report_path, root)
        parent.mkdir(parents=True, exist_ok=True)
        gate = WriteApprovalGate.from_config(
            root=root, db_path=data_dir / "approvals.sqlite3",
            config_path=root / "config" / "write_policy.json")
        request = gate.submit(
            agent_id="engineering", path=report_path, content=content,
            summary=f"数据管道报告 {report_path}（质量分 "
                    f"{quality['score']}）")
        executed = False
        if request["status"] == "approved":
            gate.execute(request["request_id"])
            executed = True
        result["report"] = {
            "request_id": request["request_id"],
            "status": "executed" if executed else request["status"],
            "path": report_path, "executed": executed,
            "decided_by": request.get("decided_by"),
            "bytes": len(content.encode("utf-8"))}
    return result


# ------------------------------------------------------- 定时任务模板
def data_pipeline_templates(input_path: str = "data/imports/input.csv",
                            *, daily_at: str = "02:30") -> tuple:
    """定时数据任务模板：规则→队列只读检查（不自动加载/写文件）。

    实际 ETL 加载（落知识库/报告）仍由人工运行 tools/data_pipeline.py，
    模板只做每日只读解析检查与队列空闲提醒，payload 过规则白名单
    与对话写意图拦截双重校验。
    """
    if not isinstance(input_path, str) \
            or not _INPUT_PATH_RE.fullmatch(input_path):
        raise PipelineError(
            "input_path 须为项目相对 .csv/.json 路径")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", daily_at or ""):
        raise PipelineError("daily_at 须为 HH:MM（24 小时）")
    return (
        {"name": "数据管道每日质量检查",
         "event_type": "schedule", "condition": {"daily_at": daily_at},
         "action_type": "enqueue_task",
         "params": {"payload": f"解析 {input_path}",
                    "title": "数据管道每日质量检查（只读）",
                    "priority": 0},
         "cooldown_seconds": 3600, "daily_limit": 1},
        {"name": "数据管道队列空闲提醒",
         "event_type": "queue_idle", "condition": {},
         "action_type": "notify_alert",
         "params": {"message": f"队列空闲，可人工运行数据管道导入 "
                               f"{input_path}（质量门把关）",
                    "severity": "info"},
         "cooldown_seconds": 86400, "daily_limit": 1},
    )


def install_data_pipeline_templates(engine, *,
                                    input_path: str =
                                    "data/imports/input.csv",
                                    daily_at: str = "02:30",
                                    now: datetime | None = None) -> dict:
    """显式安装定时模板；幂等，同名已存在跳过绝不覆盖。"""
    added, skipped, mismatched = [], [], []
    for spec in data_pipeline_templates(input_path, daily_at=daily_at):
        existing = engine.get_rule(spec["name"])
        if existing is not None:
            if (existing.event_type != spec["event_type"]
                    or existing.action_type != spec["action_type"]):
                mismatched.append(spec["name"])
            else:
                skipped.append(spec["name"])
            continue
        try:
            rule = engine.add_rule(
                spec["name"], spec["event_type"], spec["action_type"],
                condition=dict(spec["condition"]),
                params=dict(spec["params"]),
                cooldown_seconds=spec["cooldown_seconds"],
                daily_limit=spec["daily_limit"], now=now)
        except Exception:
            if engine.get_rule(spec["name"]) is not None:
                skipped.append(spec["name"])
                continue
            raise
        added.append({"name": rule.name, "rule_id": rule.rule_id})
    return {"added": added, "skipped": skipped,
            "mismatched": mismatched}
