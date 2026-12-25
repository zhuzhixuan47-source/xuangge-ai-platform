"""代码执行沙箱工具（code.run / test.run，强隔离、默认禁用）。

智能体验证想法时在隔离子进程里跑 Python 代码片段或项目测试文件：
- 三层门控默认全关：闭环 ``enable_code_sandbox`` + 网关注册显式开启
  + handler 需环境变量 ``XG_ENABLE_CODE_SANDBOX=1`` 或
  ``config/code_sandbox.json`` 中 ``enabled: true``；未开启时先做
  静态校验再 fail-closed 返回 ``not_enabled``，不执行任何代码。
- code.run 静态 AST 检查：导入仅 allowlist（math/json/re 等纯计算
  模块），os/subprocess/socket/open/eval/exec/__import__ 等危险
  名称与一切下划线属性访问一律拒绝。
- 执行隔离：独立子进程（``-I -B``）、临时沙箱工作目录、最小环境
  （无凭据透传）、超时硬上限 10s、输出上限截断、受限 builtins
  （无 open/eval/exec/input）、audit hook 拦截 socket/subprocess/
  os.system/写文件，Unix 上另加 CPU/内存/文件大小资源限制。
- test.run：仅 ``tests/test_*.py`` 白名单路径，固定 argv 跑
  unittest，超时有界（默认 25s），返回结果摘要。
残余风险：进程级隔离不是虚拟机级；靠 AST allowlist + 受限
builtins + audit hook + 默认禁用收窄暴露面，开启需显式决定。
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
ENABLE_ENV = "XG_ENABLE_CODE_SANDBOX"
MAX_CODE_CHARS = 4000          # 网关字符串参数上限 4096 内
MAX_TIMEOUT_SECONDS = 10
DEFAULT_TIMEOUT_SECONDS = 5
MAX_OUTPUT_CHARS = 8000
MAX_TEST_TIMEOUT_SECONDS = 25
DEFAULT_TEST_TIMEOUT_SECONDS = 25

# 纯计算模块 allowlist；其余导入（含 os/sys/subprocess/socket/
# pathlib/io/ctypes/importlib）静态拒绝。operator/string 已移除
# （安全审计 A）：operator.attrgetter/itemgetter/methodcaller 与
# string.Formatter.get_field/format_field 是绕过下划线属性禁令的
# 间接属性访问通道（如 attrgetter("__class__")、
# Formatter().format("{0.__class__}", x)）。
ALLOWED_IMPORTS = frozenset({
    "math", "statistics", "random", "json", "re", "datetime",
    "collections", "itertools", "functools", "decimal", "fractions",
    "textwrap", "unicodedata", "heapq", "bisect", "array",
    "calendar", "numbers",
})
DENIED_NAMES = frozenset({
    "open", "eval", "exec", "compile", "__import__", "input",
    "globals", "locals", "vars", "getattr", "setattr", "delattr",
    "hasattr", "breakpoint", "exit", "quit", "help", "memoryview",
    "object", "format", "format_map",
    "super", "type", "classmethod", "staticmethod", "property",
    # Indirect attribute/item access, however it is spelled or
    # reached (import alias, attribute, or bare name).
    "attrgetter", "itemgetter", "methodcaller",
    "Formatter", "get_field", "format_field", "vformat",
    "getattribute", "mro", "subclasses",
})
# Attribute spellings of the same indirect-access channels; checked
# in addition to the blanket underscore-attribute ban.
DENIED_ATTRIBUTES = DENIED_NAMES
_TEST_PATH_RE = re.compile(r"^tests/test_[A-Za-z0-9_]+\.py$")
# Submodules of allowlisted roots that reach stdin/filesystem helpers.
_DENIED_SUBMODULES = frozenset({"json.tool"})


class SandboxRejectedError(ValueError):
    """静态校验拒绝（危险代码/越界路径），执行前 fail-closed。"""


@dataclass(frozen=True)
class CodeSandboxConfig:
    enabled: bool = False
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    max_output_chars: int = MAX_OUTPUT_CHARS
    test_timeout_seconds: int = DEFAULT_TEST_TIMEOUT_SECONDS

    @classmethod
    def from_file(cls, path: Path | None = None) -> "CodeSandboxConfig":
        path = path or ROOT / "config" / "code_sandbox.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()  # 缺失/损坏配置 = 禁用，fail-closed
        if not isinstance(data, dict):
            return cls()

        def _bounded(key: str, default: int, low: int, high: int) -> int:
            value = data.get(key)
            if type(value) is not int or not low <= value <= high:
                return default
            return value

        return cls(
            enabled=data.get("enabled") is True,
            timeout_seconds=_bounded(
                "timeout_seconds", DEFAULT_TIMEOUT_SECONDS,
                1, MAX_TIMEOUT_SECONDS),
            max_output_chars=_bounded(
                "max_output_chars", MAX_OUTPUT_CHARS, 100, MAX_OUTPUT_CHARS),
            test_timeout_seconds=_bounded(
                "test_timeout_seconds", DEFAULT_TEST_TIMEOUT_SECONDS,
                1, MAX_TEST_TIMEOUT_SECONDS))


def _handler_config() -> CodeSandboxConfig:
    config = CodeSandboxConfig.from_file()
    if os.environ.get(ENABLE_ENV) == "1" and not config.enabled:
        config = CodeSandboxConfig(
            enabled=True, timeout_seconds=config.timeout_seconds,
            max_output_chars=config.max_output_chars,
            test_timeout_seconds=config.test_timeout_seconds)
    return config


# ------------------------------------------------------------ 静态检查
def validate_code(code: str) -> str:
    """AST 静态校验；危险构造抛 SandboxRejectedError。"""
    if not isinstance(code, str) or not code.strip():
        raise SandboxRejectedError("code must be a non-empty string")
    if len(code) > MAX_CODE_CHARS:
        raise SandboxRejectedError(
            f"code exceeds {MAX_CODE_CHARS} chars")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise SandboxRejectedError(
            f"syntax error: {exc.msg} (line {exc.lineno})") from exc
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORTS \
                        or alias.name in _DENIED_SUBMODULES:
                    raise SandboxRejectedError(
                        f"import of {alias.name!r} is not allowlisted")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if node.level or root not in ALLOWED_IMPORTS \
                    or node.module in _DENIED_SUBMODULES:
                raise SandboxRejectedError(
                    f"import from {node.module!r} is not allowlisted")
            for alias in node.names:
                if alias.name.startswith("_") \
                        or alias.name in DENIED_NAMES:
                    raise SandboxRejectedError(
                        f"imported name {alias.name!r} is denied")
        elif isinstance(node, ast.Name):
            if node.id in DENIED_NAMES or node.id.startswith("__"):
                raise SandboxRejectedError(
                    f"name {node.id!r} is denied in the sandbox")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") \
                    or node.attr in DENIED_ATTRIBUTES:
                raise SandboxRejectedError(
                    f"attribute {node.attr!r} is denied in the sandbox")
        elif isinstance(node, ast.arg):
            if node.arg in DENIED_NAMES:
                raise SandboxRejectedError(
                    f"parameter name {node.arg!r} is denied")
    return code


def validate_test_path(path: str) -> str:
    """仅 tests/test_*.py 相对路径；越界/不存在拒绝。"""
    if not isinstance(path, str) or not _TEST_PATH_RE.match(path):
        raise SandboxRejectedError(
            "test path must match tests/test_<name>.py")
    resolved = (ROOT / path).resolve()
    tests_root = (ROOT / "tests").resolve()
    if tests_root not in resolved.parents or not resolved.is_file():
        raise SandboxRejectedError("test file does not exist in tests/")
    return path


# ------------------------------------------------------------ 沙箱执行
_BOOTSTRAP = r"""
import sys

_code = sys.stdin.read()
_max_out = int(sys.argv[1])
_cpu = int(sys.argv[2])
_written = [0]
_real_write = sys.stdout.write


def _audit(event, args):
    if event in ("socket.connect", "socket.bind", "socket.getaddrinfo",
                 "subprocess.Popen", "os.system", "os.exec", "os.spawn",
                 "os.fork", "os.posix_spawn", "os.kill",
                 # Deletion / rename / link / metadata mutation: even
                 # if sandbox code somehow obtains os, it cannot
                 # remove, rename, replace, link or truncate files.
                 # (os.replace/os.unlink report as os.rename/os.remove
                 # on CPython; listed anyway for other versions.)
                 "os.remove", "os.unlink", "os.rename", "os.replace",
                 "os.rmdir", "os.mkdir", "os.symlink", "os.link",
                 "os.truncate", "os.chmod", "os.chown",
                 "os.putenv", "os.unsetenv") \
            or event.startswith("ctypes."):
        raise PermissionError("blocked in sandbox: " + event)
    if event == "open":
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else 0
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) \
                or (isinstance(flags, int) and flags & 0o3003):
            raise PermissionError("file writes are blocked in sandbox")


sys.addaudithook(_audit)
try:
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (_cpu, _cpu + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    _as = 512 * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (_as, _as))
except Exception:
    pass


def _print(*args, sep=" ", end="\n", **_kw):
    text = sep.join(str(a) for a in args) + end
    _written[0] += len(text)
    if _written[0] > _max_out:
        keep = max(0, _max_out - (_written[0] - len(text)))
        if keep:
            _real_write(text[:keep])
        _real_write("\n[output truncated]\n")
        raise SystemExit(0)
    _real_write(text)


_SAFE_BUILTINS = {
    "print": _print, "len": len, "range": range, "list": list,
    "dict": dict, "set": set, "tuple": tuple, "frozenset": frozenset,
    "str": str, "int": int, "float": float, "bool": bool,
    "complex": complex, "bytes": bytes, "bytearray": bytearray,
    "abs": abs, "min": min, "max": max, "sum": sum, "sorted": sorted,
    "reversed": reversed, "enumerate": enumerate, "zip": zip,
    "map": map, "filter": filter, "round": round, "divmod": divmod,
    "pow": pow, "chr": chr, "ord": ord, "hex": hex, "bin": bin,
    "oct": oct, "repr": repr, "isinstance": isinstance,
    "iter": iter, "next": next, "slice": slice, "any": any, "all": all,
    "True": True, "False": False, "None": None,
    "Exception": Exception, "ValueError": ValueError,
    "TypeError": TypeError, "KeyError": KeyError,
    "IndexError": IndexError, "ZeroDivisionError": ZeroDivisionError,
    "RuntimeError": RuntimeError, "StopIteration": StopIteration,
    "ArithmeticError": ArithmeticError, "LookupError": LookupError,
    "__build_class__": __build_class__,
    "__import__": __import__,
}
_globals = {"__builtins__": _SAFE_BUILTINS, "__name__": "__sandbox__"}
try:
    exec(compile(_code, "<sandbox>", "exec"), _globals)
except SystemExit as exc:
    raise SystemExit(exc.code if isinstance(exc.code, int) else 0)
"""


def _minimal_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in
           ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP")
           if k in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n[truncated]", True


def run_code_sandbox(code: str, *, timeout_seconds: int | None = None,
                     config: CodeSandboxConfig | None = None) -> dict:
    """校验后在隔离子进程执行代码片段，返回结构化结果。

    调用方负责 enabled 门控（handler 层）；本函数只做静态校验与
    隔离执行，供 handler 与测试复用。
    """
    config = config or CodeSandboxConfig(enabled=True)
    validate_code(code)
    timeout = config.timeout_seconds if timeout_seconds is None \
        else timeout_seconds
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
        raise SandboxRejectedError(
            f"timeout_seconds must be 1..{MAX_TIMEOUT_SECONDS}")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="xg-sandbox-") as sandbox_dir:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", _BOOTSTRAP,
                 str(config.max_output_chars), str(timeout + 1)],
                input=code.encode("utf-8"), capture_output=True,
                timeout=timeout, cwd=sandbox_dir, env=_minimal_env())
        except subprocess.TimeoutExpired as exc:
            stdout, _ = _truncate(
                (exc.stdout or b"").decode("utf-8", "replace"),
                config.max_output_chars)
            return {
                "status": "timeout", "exit_code": None,
                "stdout": stdout, "stderr": "",
                "duration_ms": int((time.monotonic() - started) * 1000),
                "detail": f"exceeded {timeout}s timeout; process killed",
            }
    stdout, out_truncated = _truncate(
        proc.stdout.decode("utf-8", "replace"), config.max_output_chars)
    stderr, err_truncated = _truncate(
        proc.stderr.decode("utf-8", "replace"), 2000)
    return {
        "status": "ok" if proc.returncode == 0 else "error",
        "exit_code": proc.returncode,
        "stdout": stdout, "stderr": stderr,
        "truncated": out_truncated or err_truncated
        or "[output truncated]" in stdout,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def run_project_test(path: str, *, timeout_seconds: int | None = None,
                     config: CodeSandboxConfig | None = None) -> dict:
    """跑 tests/ 白名单内单个测试文件，返回结果摘要。"""
    config = config or CodeSandboxConfig(enabled=True)
    validate_test_path(path)
    timeout = config.test_timeout_seconds if timeout_seconds is None \
        else timeout_seconds
    if type(timeout) is not int \
            or not 1 <= timeout <= MAX_TEST_TIMEOUT_SECONDS:
        raise SandboxRejectedError(
            f"timeout_seconds must be 1..{MAX_TEST_TIMEOUT_SECONDS}")
    module = path[:-3].replace("/", ".")
    env = _minimal_env()
    env["PYTHONPATH"] = str(ROOT / "src")
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", module],
            capture_output=True, timeout=timeout, cwd=str(ROOT), env=env)
    except subprocess.TimeoutExpired as exc:
        tail, _ = _truncate(
            (exc.stderr or b"").decode("utf-8", "replace")[-2000:], 2000)
        return {
            "status": "timeout", "test_file": path, "exit_code": None,
            "summary": f"exceeded {timeout}s timeout; process killed",
            "output_tail": tail,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    combined = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    ran = re.search(r"Ran (\d+) tests? in ([\d.]+)s", combined)
    verdict = "OK" if re.search(r"^OK\b", combined, re.M) else (
        "FAILED" if "FAILED" in combined else "UNKNOWN")
    summary = (f"Ran {ran.group(1)} tests in {ran.group(2)}s"
               if ran else "no test summary found")
    failures = re.findall(r"^(?:FAIL|ERROR): (\S+)", combined, re.M)
    tail, _ = _truncate(combined[-2000:], 2000)
    return {
        "status": "passed" if proc.returncode == 0 and verdict == "OK"
        else "failed",
        "test_file": path, "exit_code": proc.returncode,
        "summary": f"{summary} · {verdict}",
        "failures": failures[:20],
        "output_tail": tail,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


# ------------------------------------------------------------ 工具 handler
def _not_enabled(tool: str) -> str:
    return json.dumps({
        "status": "not_enabled", "tool": tool,
        "detail": "code sandbox is disabled by default; nothing was "
                  f"executed. Enable explicitly via {ENABLE_ENV}=1 or "
                  "config/code_sandbox.json.",
    }, ensure_ascii=False)


def code_run(arguments: dict[str, Any]) -> str:
    """工具 handler（能力 ``code.run``）：默认禁用，fail-closed。"""
    code = arguments.get("code")
    timeout = arguments.get("timeout_seconds") or None
    if timeout is not None and type(timeout) is not int:
        raise ValueError("timeout_seconds must be an integer")
    validate_code(code if isinstance(code, str) else "")
    config = _handler_config()
    if not config.enabled:
        return _not_enabled("code.run")
    result = run_code_sandbox(code, timeout_seconds=timeout,
                              config=config)
    return json.dumps(result, ensure_ascii=False)


def test_run(arguments: dict[str, Any]) -> str:
    """工具 handler（能力 ``tests.run``）：默认禁用，fail-closed。"""
    path = arguments.get("path")
    timeout = arguments.get("timeout_seconds") or None
    if timeout is not None and type(timeout) is not int:
        raise ValueError("timeout_seconds must be an integer")
    validate_test_path(path if isinstance(path, str) else "")
    config = _handler_config()
    if not config.enabled:
        return _not_enabled("test.run")
    result = run_project_test(path, timeout_seconds=timeout,
                              config=config)
    return json.dumps(result, ensure_ascii=False)
