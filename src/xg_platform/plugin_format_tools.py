"""内置受信插件处理器：数据格式转换（纯计算、只读、零文件/网络）。

JSON / YAML / CSV 互转。YAML 用纯标准库子集解析/生成（映射、列表、
标量、嵌套缩进），不依赖第三方库、不支持锚点/标签/自定义类型——
遇到不支持的构造直接报错（fail-closed），绝不 eval。输入上限由网关
schema（字符串 ≤4096）与本模块二次校验共同保证，输出有界。
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
from typing import Any

MAX_TEXT_CHARS = 4096
MAX_RESULT_CHARS = 12_000
MAX_NODES = 2_000
MAX_DEPTH = 20
MAX_CSV_ROWS = 500
MAX_CSV_COLS = 64
FORMATS = ("json", "yaml", "csv")

_KEY_RE = re.compile(r"[A-Za-z0-9_\-\u4e00-\u9fff][A-Za-z0-9_ \-\u4e00-\u9fff]*")
_INT_RE = re.compile(r"-?(0|[1-9]\d*)")
_FLOAT_RE = re.compile(r"-?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?")


def _require(arguments: dict[str, Any]) -> tuple[str, str, str]:
    if not isinstance(arguments, dict) \
            or set(arguments) != {"text", "from_format", "to_format"}:
        raise ValueError(
            "convert_format requires exactly {text, from_format, to_format}")
    text = arguments.get("text")
    if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
        raise ValueError("text must be a string within the input limit")
    source = arguments.get("from_format")
    target = arguments.get("to_format")
    for value in (source, target):
        if value not in FORMATS:
            raise ValueError(f"format must be one of {FORMATS}")
    return text, source, target


def _check_nodes(value: Any, depth: int = 0, counter: list | None = None):
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > MAX_NODES or depth > MAX_DEPTH:
        raise ValueError("document too large or nested too deep")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("mapping keys must be strings")
            _check_nodes(item, depth + 1, counter)
    elif isinstance(value, list):
        for item in value:
            _check_nodes(item, depth + 1, counter)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite numbers are not allowed")
    elif value is not None and not isinstance(
            value, (str, int, float, bool)):
        raise ValueError(f"unsupported value type {type(value).__name__}")
    return value


# ------------------------------------------------------------- YAML 子集
def _yaml_scalar(raw: str) -> Any:
    raw = raw.strip()
    if raw in ("", "~", "null", "Null", "NULL"):
        return None
    if raw in ("true", "True", "TRUE"):
        return True
    if raw in ("false", "False", "FALSE"):
        return False
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("invalid double-quoted YAML string") from exc
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1].replace("''", "'")
    if raw[0] in "[{":
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "flow collections must be valid JSON") from exc
    if raw[0] in "&*!|>%@`":
        raise ValueError("YAML anchors/tags/block scalars not supported")
    if _INT_RE.fullmatch(raw):
        return int(raw)
    if _FLOAT_RE.fullmatch(raw) and any(c in raw for c in ".eE"):
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("non-finite numbers are not allowed")
        return value
    return raw


def _yaml_lines(text: str) -> list[tuple[int, str]]:
    lines = []
    for raw in text.splitlines():
        if "\t" in raw[:len(raw) - len(raw.lstrip())]:
            raise ValueError("YAML indentation must use spaces")
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") \
                or stripped in ("---", "..."):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((indent, stripped))
    return lines


def _parse_yaml_block(lines, index, indent):
    """解析同一缩进层级的映射或列表，返回 (value, next_index)。"""
    if index >= len(lines):
        return None, index
    first_indent, first = lines[index]
    if first_indent != indent:
        raise ValueError("inconsistent YAML indentation")
    if first == "-" or first.startswith("- "):
        items = []
        while index < len(lines):
            line_indent, content = lines[index]
            if line_indent != indent or not (
                    content == "-" or content.startswith("- ")):
                break
            rest = content[1:].strip()
            index += 1
            if not rest:
                if index < len(lines) and lines[index][0] > indent:
                    value, index = _parse_yaml_block(
                        lines, index, lines[index][0])
                else:
                    value = None
                items.append(value)
            elif _looks_like_mapping(rest):
                # "- key: value" 内联映射首行：后续更深缩进行同属该映射。
                sub = [(indent + 2, rest)]
                while index < len(lines) and lines[index][0] > indent:
                    sub.append(lines[index])
                    index += 1
                value, consumed = _parse_yaml_block(sub, 0, indent + 2)
                if consumed != len(sub):
                    raise ValueError("invalid YAML list mapping")
                items.append(value)
            else:
                items.append(_yaml_scalar(rest))
            if len(items) > MAX_NODES:
                raise ValueError("document too large")
        return items, index
    mapping: dict[str, Any] = {}
    while index < len(lines):
        line_indent, content = lines[index]
        if line_indent != indent:
            break
        if content == "-" or content.startswith("- "):
            break
        key, sep, rest = content.partition(":")
        key = key.strip()
        if not sep or not key or (rest and not rest.startswith(" ")):
            raise ValueError(f"invalid YAML mapping line: {content[:60]!r}")
        if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'":
            key = str(_yaml_scalar(key))
        elif not _KEY_RE.fullmatch(key):
            raise ValueError(f"invalid YAML key: {key[:60]!r}")
        if key in mapping:
            raise ValueError(f"duplicate YAML key: {key}")
        index += 1
        rest = rest.strip()
        if rest:
            mapping[key] = _yaml_scalar(rest)
        elif index < len(lines) and lines[index][0] > indent:
            value, index = _parse_yaml_block(
                lines, index, lines[index][0])
            mapping[key] = value
        elif index < len(lines) and lines[index][0] == indent \
                and (lines[index][1] == "-"
                     or lines[index][1].startswith("- ")):
            # YAML 允许列表与父键同缩进。
            value, index = _parse_yaml_block(lines, index, indent)
            mapping[key] = value
        else:
            mapping[key] = None
        if len(mapping) > MAX_NODES:
            raise ValueError("document too large")
    return mapping, index


def _looks_like_mapping(rest: str) -> bool:
    key, sep, tail = rest.partition(":")
    return bool(sep) and bool(_KEY_RE.fullmatch(key.strip())) \
        and (not tail or tail.startswith(" "))


def parse_yaml_subset(text: str) -> Any:
    lines = _yaml_lines(text)
    if not lines:
        return None
    if len(lines) == 1 and not _looks_like_mapping(lines[0][1]) \
            and not lines[0][1].startswith("-"):
        return _yaml_scalar(lines[0][1])
    value, index = _parse_yaml_block(lines, 0, lines[0][0])
    if index != len(lines):
        raise ValueError("trailing YAML content could not be parsed")
    return value


def _yaml_scalar_text(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value)
    if not text or text != text.strip() or any(
            c in text for c in ":#\n\"'[]{}&*!|>%@`,") \
            or text in ("true", "false", "null", "~") \
            or _INT_RE.fullmatch(text) or _FLOAT_RE.fullmatch(text):
        return json.dumps(text, ensure_ascii=False)
    return text


def dump_yaml_subset(value: Any, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return pad + "{}"
        rows = []
        for key, item in value.items():
            key_text = key if _KEY_RE.fullmatch(key) else json.dumps(
                key, ensure_ascii=False)
            if isinstance(item, (dict, list)) and item:
                rows.append(f"{pad}{key_text}:")
                rows.append(dump_yaml_subset(item, indent + 1))
            elif isinstance(item, dict):
                rows.append(f"{pad}{key_text}: {{}}")
            elif isinstance(item, list):
                rows.append(f"{pad}{key_text}: []")
            else:
                rows.append(
                    f"{pad}{key_text}: {_yaml_scalar_text(item)}")
        return "\n".join(rows)
    if isinstance(value, list):
        if not value:
            return pad + "[]"
        rows = []
        for item in value:
            if isinstance(item, (dict, list)) and item:
                rows.append(f"{pad}-")
                rows.append(dump_yaml_subset(item, indent + 1))
            elif isinstance(item, dict):
                rows.append(f"{pad}- {{}}")
            elif isinstance(item, list):
                rows.append(f"{pad}- []")
            else:
                rows.append(f"{pad}- {_yaml_scalar_text(item)}")
        return "\n".join(rows)
    return pad + _yaml_scalar_text(value)


# ------------------------------------------------------------------ CSV
def parse_csv_text(text: str) -> list[dict[str, Any]]:
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        raise ValueError(f"invalid CSV: {exc}") from exc
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        return []
    header = [cell.strip() for cell in rows[0]]
    if not header or len(header) > MAX_CSV_COLS \
            or any(not name for name in header) \
            or len(set(header)) != len(header):
        raise ValueError("CSV header must be unique non-empty names")
    if len(rows) - 1 > MAX_CSV_ROWS:
        raise ValueError("CSV has too many rows")
    records = []
    for row in rows[1:]:
        if len(row) != len(header):
            raise ValueError("CSV row width does not match header")
        records.append({name: (cell if cell != "" else None)
                        for name, cell in zip(header, row)})
    return records


def dump_csv_text(value: Any) -> str:
    if isinstance(value, dict):
        records = [value]
    elif isinstance(value, list) and all(
            isinstance(item, dict) for item in value):
        records = value
    else:
        raise ValueError(
            "CSV output requires an object or a list of objects")
    if len(records) > MAX_CSV_ROWS:
        raise ValueError("too many records for CSV output")
    header: list[str] = []
    for record in records:
        for key in record:
            if key not in header:
                header.append(key)
    if not header or len(header) > MAX_CSV_COLS:
        raise ValueError("CSV columns out of bounds")
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    for record in records:
        row = []
        for key in header:
            cell = record.get(key)
            if cell is None:
                row.append("")
            elif isinstance(cell, (dict, list)):
                row.append(json.dumps(cell, ensure_ascii=False))
            elif isinstance(cell, bool):
                row.append("true" if cell else "false")
            else:
                row.append(str(cell))
        writer.writerow(row)
    return buffer.getvalue().rstrip("\n")


def convert_format(arguments: dict[str, Any]) -> str:
    """JSON/YAML/CSV 互转（纯计算）；同格式转换做规范化重排。"""
    text, source, target = _require(arguments)
    if source == "json":
        try:
            value = json.loads(text)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc
    elif source == "yaml":
        value = parse_yaml_subset(text)
    else:
        value = parse_csv_text(text)
    _check_nodes(value)
    if target == "json":
        result = json.dumps(value, ensure_ascii=False, indent=2)
    elif target == "yaml":
        result = dump_yaml_subset(value)
    else:
        result = dump_csv_text(value)
    if len(result) > MAX_RESULT_CHARS:
        raise ValueError("converted result exceeds the output limit")
    payload = {
        "tool": "format.convert",
        "from_format": source,
        "to_format": target,
        "result": result,
        "result_chars": len(result),
    }
    return json.dumps(payload, ensure_ascii=False)
