"""内置受信插件处理器：数学计算（纯计算、只读、零文件/网络）。

表达式安全求值走 AST 白名单（四则/幂/取模/常用数学函数/常量），
不 eval、不访问名字空间；幂指数与结果量级有界，防资源耗尽。
"""
from __future__ import annotations

import ast
import json
import math
import re
import statistics
from typing import Any

MAX_EXPRESSION_CHARS = 500
MAX_AST_NODES = 100
MAX_ABS_RESULT = 1e15
MAX_EXPONENT = 64
MAX_NUMBERS = 500

_FUNCTIONS = {
    "sqrt": math.sqrt, "abs": abs, "floor": math.floor,
    "ceil": math.ceil, "round": round, "log": math.log,
    "log10": math.log10, "exp": math.exp, "sin": math.sin,
    "cos": math.cos, "tan": math.tan, "min": min, "max": max,
}
_CONSTANTS = {"pi": math.pi, "e": math.e, "tau": math.tau}
_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv,
           ast.Mod, ast.Pow)


def _bounded(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("result is not a number")
    result = float(value)
    if not math.isfinite(result) or abs(result) > MAX_ABS_RESULT:
        raise ValueError("result magnitude out of bounds")
    return result


def _eval_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) \
                or not isinstance(node.value, (int, float)):
            raise ValueError("only numeric literals are allowed")
        return _bounded(node.value)
    if isinstance(node, ast.Name):
        if node.id in _CONSTANTS:
            return _CONSTANTS[node.id]
        raise ValueError(f"unknown name {node.id!r}")
    if isinstance(node, ast.UnaryOp) \
            and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _eval_node(node.operand)
        return _bounded(value if isinstance(node.op, ast.UAdd) else -value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, _BINOPS):
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > MAX_EXPONENT:
            raise ValueError("exponent out of bounds")
        try:
            if isinstance(node.op, ast.Add):
                result = left + right
            elif isinstance(node.op, ast.Sub):
                result = left - right
            elif isinstance(node.op, ast.Mult):
                result = left * right
            elif isinstance(node.op, ast.Div):
                result = left / right
            elif isinstance(node.op, ast.FloorDiv):
                result = left // right
            elif isinstance(node.op, ast.Mod):
                result = left % right
            else:
                result = left ** right
        except (ZeroDivisionError, OverflowError, ValueError) as exc:
            raise ValueError(f"arithmetic error: {exc}") from exc
        return _bounded(result)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) \
                or node.func.id not in _FUNCTIONS or node.keywords:
            raise ValueError("only whitelisted math functions are allowed")
        args = [_eval_node(arg) for arg in node.args]
        if not 1 <= len(args) <= 8:
            raise ValueError("function argument count out of bounds")
        try:
            return _bounded(_FUNCTIONS[node.func.id](*args))
        except (ValueError, OverflowError, TypeError) as exc:
            raise ValueError(f"function error: {exc}") from exc
    raise ValueError(
        f"expression element not allowed: {type(node).__name__}")


def evaluate(arguments: dict[str, Any]) -> str:
    """表达式安全求值：AST 白名单（纯计算，绝不 eval）。"""
    if not isinstance(arguments, dict) \
            or set(arguments) != {"expression"}:
        raise ValueError("evaluate requires exactly {expression}")
    expression = arguments.get("expression")
    if not isinstance(expression, str) or not expression.strip() \
            or len(expression) > MAX_EXPRESSION_CHARS:
        raise ValueError("expression must be text within the limit")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except (SyntaxError, RecursionError, MemoryError) as exc:
        raise ValueError(f"invalid expression: {exc}") from exc
    if sum(1 for _ in ast.walk(tree)) > MAX_AST_NODES:
        raise ValueError("expression too complex")
    result = _eval_node(tree)
    payload = {
        "tool": "math.evaluate",
        "expression": expression.strip(),
        "result": int(result) if result == int(result)
        and abs(result) < 1e15 else round(result, 10),
    }
    return json.dumps(payload, ensure_ascii=False)


def statistics_tool(arguments: dict[str, Any]) -> str:
    """数值统计：逗号/空格/分号分隔数字串的描述统计（纯计算）。"""
    if not isinstance(arguments, dict) or set(arguments) != {"text"}:
        raise ValueError("statistics requires exactly {text}")
    text = arguments.get("text")
    if not isinstance(text, str) or len(text) > 4096:
        raise ValueError("text must be a string within the input limit")
    tokens = [t for t in re.split(r"[\s,;，；、]+", text.strip()) if t]
    if not tokens or len(tokens) > MAX_NUMBERS:
        raise ValueError(f"number count must be 1..{MAX_NUMBERS}")
    numbers = []
    for token in tokens:
        try:
            value = float(token)
        except ValueError as exc:
            raise ValueError(f"not a number: {token[:32]!r}") from exc
        numbers.append(_bounded(value))
    payload = {
        "tool": "math.statistics",
        "count": len(numbers),
        "sum": round(sum(numbers), 10),
        "mean": round(statistics.fmean(numbers), 10),
        "median": round(statistics.median(numbers), 10),
        "stdev": round(statistics.pstdev(numbers), 10)
        if len(numbers) > 1 else 0.0,
        "min": min(numbers),
        "max": max(numbers),
    }
    return json.dumps(payload, ensure_ascii=False)
