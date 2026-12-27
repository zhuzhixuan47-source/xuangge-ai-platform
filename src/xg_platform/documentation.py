"""文档完整性校验与 API 参考生成（v1.0 准备，离线只读）。

校验口径（全部静态分析，绝不执行被检代码、不发网络请求）：
- 用户手册覆盖 tools/ 下每个 CLI 工具；手册中每条
  ``py tools\\x.py`` / ``python tools/x.py`` 示例的工具真实存在、
  长/短 ``选项`` 与工具源码 argparse 声明一致、首个子命令与工具
  声明（add_parser / 位置参数 choices）一致（表格 ``a\\|b``
  备选逐个校验；源码字面量/分发比较不算声明）；
- README/手册/架构/API/迁移/CHANGELOG 的相对链接经 URL 解码与
  规范化后强制落在项目根内、目标为普通文件，外部链接只允许
  http/https/mailto，Markdown 锚点校验到标题；
- 架构文档记录当前分层/安全门/数据存储且不含过期口径；
- API 参考由源码 AST 确定性生成，落盘文件与生成结果逐字一致
  （防漂移；重新生成用 ``tools/docs_check.py generate-api``）；
  签名默认值一律渲染 ``=…``、docstring 转义脱敏，坏模块
  （不可解析/超限/编码错误/非普通文件）计入问题、绝不 fail-open；
- 迁移指南覆盖 0.2→1.1 每个版本与备份/回滚/兼容口径；
- README/CHANGELOG 非空且版本与 ``__version__`` 一致；文档含
  高置信密钥样式时只报文件:行号、不回显值。

全部读取走围栏限长读：lstat 拒绝符号链接/junction/reparse 与
非普通文件（FIFO/设备），O_NOFOLLOW|O_NONBLOCK（可用时）打开后
fstat 复核同一文件，分块实读硬上限 4MiB+1 判超限，区分
缺失/超限/编码/非普通文件诊断。生成 API 参考只写
``docs/API_REFERENCE.md``（原子写、拒绝符号链接、临写前复检
父目录、写后校验仍在根内），其余检查真只读：不建库、不写
文件、不启动 Listener/SCM。
"""
from __future__ import annotations

import ast
import errno
import html
import os
import re
import shlex
import stat as stat_module
import tempfile
from pathlib import Path
from urllib.parse import unquote

from . import __version__

ROOT = Path(__file__).resolve().parents[2]

REQUIRED_DOCS = (
    "README.md", "CHANGELOG.md", "docs/USER_MANUAL.md",
    "docs/ARCHITECTURE.md", "docs/API_REFERENCE.md",
    "docs/MIGRATION_GUIDE.md",
)
# R9 C-H2：能力宣称静态映射——手册/README 宣称的 v1.1 能力
# 必须有真实模块+CLI 入口且 API 参考含对应模块节，删模块
# 重生成 API 后校验仍须红，不能全绿而 CLI 已崩。
REQUIRED_MODULES = (
    ("daily_utility", "tools/daily.py"),
    ("local_model_utility", "tools/model.py"),
)
# 动态 choices 的静态映射（源码非字面量时由此核对，R9 C-M2）。
_KNOWN_OPTION_CHOICES = {
    ("model.py", "--template"): (
        "summarize", "rewrite", "classify", "code-explain"),
    ("daily.py", "--risk"): ("readonly", "approval"),
}
_BUILTIN_TEMPLATE_IDS = frozenset({
    "morning_briefing", "project_inspection", "health_check",
    "status_overview", "weekly_report", "structure_overview",
    "code_search", "document_summary", "knowledge_search",
    "goal_review", "queue_review", "approvals_review",
    "backup_check", "report_generate",
})
_LINK_DOCS = REQUIRED_DOCS
_MIGRATION_VERSIONS = ("0.2", "0.3", "0.4", "0.5", "0.6", "0.7",
                       "0.8", "0.9", "1.0", "1.1")
_MAX_DOC_BYTES = 4 * 1024 * 1024
_MAX_LINK_TARGET = 2048
_MAX_LINK_TEXT = 2048
_MAX_LINKS_PER_DOC = 2000
_MAX_EXAMPLES = 10000
_MAX_TOOL_FILES = 512
_MAX_MODULE_FILES = 1024
_MAX_FILES_READ = 2048
_MAX_TOTAL_BYTES = 32 * 1024 * 1024
_MAX_PROBLEMS_SHOWN = 200
_MAX_SECRET_HITS_PER_DOC = 20
_EXAMPLE_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-])(?:python3?|py)"
    r"(?:[ \t]+-[A-Za-z0-9][A-Za-z0-9.]*)?[ \t]+"
    r"(?:\./|\.\\)?[\"']?tools[\\/]([A-Za-z0-9_\-]+\.py)"
    r"(?![A-Za-z0-9_])")
_OPTION_RE = re.compile(r"--[a-z][a-z0-9-]*")
_SUBCOMMAND_RE = re.compile(r"[a-z][a-z0-9-]*")
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# 首个位置参数是自由文本/数值而非子命令的工具（不做子命令校验）。
# health.py/docs_check.py 不在此列：其子命令走 add_parser/choices
# 真校验（无子命令示例仍合法跳过）。
_FREE_FORM_TOOLS = frozenset({
    "agent_chat.py", "quickstart.py", "console.py", "dashboard.py",
    "evaluate.py", "platform_status.py", "doctor.py", "benchmark.py",
    "acceptance.py", "export_package.py", "fetch_candles.py",
    "backtest_report.py", "h2d_acceptance.py",
})
_ARCHITECTURE_MARKERS = (
    "交互层", "编排层", "安全层", "记忆与知识层", "工具层",
    "Guardian", "审批门", "审计哈希链", "data/", "API_REFERENCE",
    "MIGRATION_GUIDE", "不构成授权", "Listener/SCM",
)
_ARCHITECTURE_STALE = (
    "实际工具执行链路尚未实现", "尚未实现真实模型 API、HTTP API",
    "第一阶段基线", "0.1.0-dev 已实现",
)
_MIGRATION_MARKERS = (
    "升级前备份", "回滚", "doctor", "acceptance", "数据兼容",
    "--allow-unsigned-legacy", "重新 enable", "检查点",
    "终身预算", "默认只看当前版", "不自动下载", "绝不自动重放",
    "Windows 复验",
)
# 高置信密钥样式：只报位置不回显值；宁缺毋滥避免示例文字误报。
_SECRET_PATTERNS = (
    ("OpenAI/Anthropic 样式密钥",
     re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{20,}")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token",
     re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained token",
     re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("私钥头",
     re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}")),
)
# bidi 控制、零宽与不可见格式字符：报告/生成物一律剥离。
_INVISIBLE = frozenset(
    "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2066\u2067\u2068\u2069\ufeff\u00ad\u061c")
_DIAG_MESSAGES = {
    "missing": "缺失",
    "oversize": "超过 4MiB 上限",
    "encoding": "非 UTF-8 编码",
    "non_regular": "非普通文件",
    "symlink": "为符号链接/junction/reparse，拒绝读取",
    "unreadable": "不可读",
    "outside": "越出项目根，拒绝读取",
    "changed": "读取期间发生变化，拒绝读取",
    "parse_error": "源码不可解析",
    "no_modules": "无公开模块",
    "too_many_files": "文件数超过预算上限",
    "budget": "读取预算（文件数/总字节）超限",
}


def _strip_invisible(text: str) -> str:
    return "".join(
        " " if (ord(ch) < 32 or 127 <= ord(ch) <= 159
                or ch in _INVISIBLE) else ch
        for ch in text)


_GENERIC_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|api[_-]?key|secret|token|"
    r"authorization)(\s*(?:[:=：]|\bis\b|是|为)\s*)"
    r"(?:Basic|Digest|Bearer)?\s*"
    r"(?!str\b|bytes\b|int\b|bool\b|float\b|dict\b|list\b"
    r"|None\b|…|\[已脱敏\])"
    r"[^\s,;，；\]\)]{1,200}")
_AUTH_SCHEME_RE = re.compile(
    r"(?i)\b(Basic|Digest)\s+[A-Za-z0-9._~+/=-]{4,}")


def _redact_secrets(text: str) -> str:
    """高置信形态 + 通用赋值形态脱敏（R9 C-M4）。

    ``password is …``/``api_key=…``/``Authorization: Basic …``
    等低熵密钥不原样抄入生成文档。
    """
    for _kind, pattern in _SECRET_PATTERNS:
        text = pattern.sub("[已脱敏]", text)
    text = _GENERIC_SECRET_ASSIGN_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[已脱敏]", text)
    text = _AUTH_SCHEME_RE.sub(
        lambda m: f"{m.group(1)} [已脱敏]", text)
    return text


def _clean_problem(value: object, limit: int = 300) -> str:
    """清洗问题文本：剥控制符/bidi/零宽、脱敏密钥与链接 query、限长。"""
    text = _redact_secrets(_strip_invisible(str(value)))
    text = re.sub(r"\?[^\s]*", "?…", text)
    text = " ".join(text.split())
    return text[:limit]


def _cap_problems(problems: list[str]) -> tuple[list[str], int]:
    """清洗+去重+排序，展示上限 200 条并保留总数。"""
    cleaned = sorted({_clean_problem(p) for p in problems if p})
    return cleaned[:_MAX_PROBLEMS_SHOWN], len(cleaned)


class _Budget:
    """一次校验的文件数/总字节预算，超限后各阶段停读并报错。"""

    def __init__(self) -> None:
        self.files = 0
        self.bytes = 0
        self.exceeded = False

    def charge(self, nbytes: int) -> bool:
        self.files += 1
        self.bytes += max(0, nbytes)
        if self.files > _MAX_FILES_READ \
                or self.bytes > _MAX_TOTAL_BYTES:
            self.exceeded = True
            return False
        return True

    def summary(self) -> dict:
        return {"files_read": self.files, "bytes_read": self.bytes,
                "exceeded": self.exceeded}


def _is_link(info: os.stat_result) -> bool:
    attrs = getattr(info, "st_file_attributes", 0)
    return stat_module.S_ISLNK(info.st_mode) or bool(
        attrs & getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT",
                        0x400))


def _component_diag(root: Path, path: Path) -> str | None:
    """root（锚点本身除外）到 path 逐级 lstat 拒链接，防目录越界。"""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return "outside"
    current = root
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return "missing"
        except (NotADirectoryError, OSError):
            return "unreadable"
        if _is_link(info):
            return "symlink"
    return None


def _read_diag(path: Path, root: Path | None = None,
               limit: int = _MAX_DOC_BYTES) -> tuple[str, str | None, int]:
    """围栏限长读，返回 (文本, 诊断码或 None, 实读字节数)。

    lstat 拒 symlink/junction/reparse 与非普通文件（FIFO 打开前
    即拒，不挂死；/dev/zero 等设备不读不 OOM）；O_NOFOLLOW|
    O_NONBLOCK（可用时）打开后 fstat 复核普通文件与身份，分块
    实读 limit+1 判超限（不信 st_size）。
    """
    if root is not None:
        diag = _component_diag(root, path)
        if diag is not None:
            return "", diag, 0
    try:
        before = path.lstat()
    except FileNotFoundError:
        return "", "missing", 0
    except (NotADirectoryError, OSError):
        return "", "unreadable", 0
    if _is_link(before):
        return "", "symlink", 0
    if not stat_module.S_ISREG(before.st_mode):
        return "", "non_regular", 0
    if before.st_size > limit:
        return "", "oversize", 0
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return "", "missing", 0
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "", "symlink", 0
        return "", "unreadable", 0
    try:
        info = os.fstat(fd)
        if _is_link(info) or not stat_module.S_ISREG(info.st_mode):
            return "", "non_regular", 0
        if before.st_ino and info.st_ino \
                and (before.st_dev, before.st_ino) \
                != (info.st_dev, info.st_ino):
            return "", "changed", 0
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return "", "unreadable", 0
    finally:
        os.close(fd)
    if len(raw) > limit:
        return "", "oversize", len(raw)
    try:
        return raw.decode("utf-8-sig"), None, len(raw)
    except UnicodeDecodeError:
        return "", "encoding", len(raw)


def _read(path: Path, root: Path | None = None) -> str:
    text, _diag, _size = _read_diag(path, root)
    return text


def _list_py_files(directory: Path, root: Path,
                   cap: int) -> tuple[list[Path], str | None, bool]:
    """列目录下 .py 文件（目录本身走围栏），返回 (路径, 诊断, 是否截断)。"""
    diag = _component_diag(root, directory)
    if diag is not None:
        return [], diag, False
    try:
        info = directory.lstat()
    except OSError:
        return [], "missing", False
    if not stat_module.S_ISDIR(info.st_mode):
        return [], "non_regular", False
    names: list[str] = []
    truncated = False
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".py"):
                    continue
                if len(names) >= cap:
                    truncated = True
                    break
                names.append(entry.name)
    except OSError:
        return [], "unreadable", False
    names.sort()
    return [directory / name for name in names], None, truncated


def _strip_comment(rest: str) -> str:
    """只认空格+# 注释（引号内 # 不算）；#x 粘连后选项仍校验。"""
    quote = ""
    for index, ch in enumerate(rest):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and index > 0 and rest[index - 1] in " \t":
            return rest[:index]
    return rest


def extract_manual_examples(manual: str) -> list[dict]:
    """提取手册全部示例（py/python、两种斜杠、多空格）。

    截断只认行尾/反引号/下一条示例/表格分隔与空格+# 注释；
    中文标点、说明括号后的选项仍纳入校验（fail-closed）。
    """
    matches = []
    for match in _EXAMPLE_RE.finditer(manual):
        matches.append(match)
        if len(matches) > _MAX_EXAMPLES:
            break
    examples = []
    for index, match in enumerate(matches[:_MAX_EXAMPLES]):
        start = match.end()
        end = len(manual)
        for separator in ("\n", "`"):
            found = manual.find(separator, start)
            if found != -1:
                end = min(end, found)
        if index + 1 < len(matches):
            end = min(end, matches[index + 1].start())
        rest = manual[start:end]
        table = rest.find(" |")
        if table != -1:
            rest = rest[:table]
        rest = _strip_comment(rest).replace("\\|", "|").strip()
        try:
            tokens = shlex.split(rest, posix=False) if rest else []
        except ValueError:
            tokens = rest.split()
        tokens = [t.strip("\"'") for t in tokens]
        short_options: set[str] = set()
        for token in tokens:
            for alternative in token.strip("[]()").split("|"):
                short = re.fullmatch(
                    r"-([A-Za-z]{1,4})(?:=.*)?", alternative)
                if short:
                    short_options.update(short.group(1))
        examples.append({
            "tool": match.group(1), "tokens": tokens,
            "options": sorted(set(_OPTION_RE.findall(rest))),
            "short_options": sorted(short_options)})
    return examples


def _loop_variables(tree: ast.AST) -> dict[str, list[str]]:
    """for name in ("a", "b"): add_parser(name) 的字面量展开表。"""
    variables: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.For) \
                or not isinstance(node.iter, (ast.List, ast.Tuple)):
            continue
        if isinstance(node.target, ast.Name):
            values = [e.value for e in node.iter.elts
                      if isinstance(e, ast.Constant)
                      and isinstance(e.value, str)]
            if values and len(values) == len(node.iter.elts):
                variables.setdefault(node.target.id, []).extend(values)
        elif isinstance(node.target, (ast.List, ast.Tuple)):
            for position, target in enumerate(node.target.elts):
                if not isinstance(target, ast.Name):
                    continue
                values = []
                for elt in node.iter.elts:
                    if isinstance(elt, (ast.List, ast.Tuple)) \
                            and position < len(elt.elts) \
                            and isinstance(elt.elts[position],
                                           ast.Constant) \
                            and isinstance(elt.elts[position].value, str):
                        values.append(elt.elts[position].value)
                if values:
                    variables.setdefault(target.id, []).extend(values)
    return variables


_NO_VALUE_ACTIONS = frozenset({
    "store_true", "store_false", "store_const", "append_const",
    "count", "help", "version"})


def _tool_declarations(path: Path, root: Path | None = None,
                       budget: _Budget | None = None) -> dict:
    """AST 静态提取工具声明（不执行工具代码）。

    子命令只认 add_parser（含循环字面量展开）与位置参数 choices；
    选项 choices、源码字面量、分发比较（== "x" 等）不算声明。
    """
    result: dict = {"options": set(), "short_options": set(),
                    "subcommands": set(), "takes_value": {},
                    "option_choices": {}, "diag": None}
    text, diag, size = _read_diag(path, root)
    if budget is not None:
        budget.charge(size)
    if diag is not None:
        result["diag"] = diag
        return result
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        result["diag"] = "parse_error"
        return result
    loop_vars = _loop_variables(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) \
                or not isinstance(node.func, ast.Attribute):
            continue
        literals = [a.value for a in node.args
                    if isinstance(a, ast.Constant)
                    and isinstance(a.value, str)]
        if node.func.attr == "add_argument":
            keywords = {k.arg: k.value for k in node.keywords if k.arg}
            action = keywords.get("action")
            takes_value = not (
                isinstance(action, ast.Constant)
                and action.value in _NO_VALUE_ACTIONS)
            nargs = keywords.get("nargs")
            if isinstance(nargs, ast.Constant) and nargs.value == 0:
                takes_value = False
            choices_node = keywords.get("choices")
            literal_choices = None
            if isinstance(choices_node, (ast.List, ast.Tuple)) \
                    and choices_node.elts and all(
                        isinstance(e, ast.Constant)
                        and isinstance(e.value, str)
                        for e in choices_node.elts):
                literal_choices = tuple(
                    e.value for e in choices_node.elts)
            for value in literals:
                if value.startswith("--"):
                    result["options"].add(value)
                    result["takes_value"][value] = takes_value
                    if literal_choices:
                        result["option_choices"][value] = \
                            literal_choices
                elif re.fullmatch(r"-[A-Za-z]", value):
                    result["short_options"].add(value[1])
                    result["takes_value"][value] = takes_value
            # 仅位置参数 choices 算子命令；选项 choices 是选项值。
            if literals and not any(v.startswith("-") for v in literals):
                choices = keywords.get("choices")
                if isinstance(choices, (ast.List, ast.Tuple)):
                    result["subcommands"].update(
                        e.value for e in choices.elts
                        if isinstance(e, ast.Constant)
                        and isinstance(e.value, str))
        elif node.func.attr == "add_parser" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) \
                    and isinstance(first.value, str):
                result["subcommands"].add(first.value)
            elif isinstance(first, ast.Name) \
                    and first.id in loop_vars:
                result["subcommands"].update(loop_vars[first.id])
    return result


def _first_positional(tokens: list[str],
                      takes_value: dict) -> tuple[str | None, list[str]]:
    """跳过选项（及其值）找首个位置参数；返回 (token, 后续 tokens)。"""
    index = 0
    while index < len(tokens):
        token = tokens[index].strip("[]")
        if token == "--":
            index += 1
            break
        if token.startswith("--"):
            name = token.split("=", 1)[0].split("|", 1)[0]
            index += 1
            if "=" not in token and takes_value.get(name, True) \
                    and index < len(tokens) \
                    and not tokens[index].startswith("-"):
                index += 1
            continue
        if re.fullmatch(r"-[A-Za-z]{1,4}(?:=.*)?", token):
            index += 1
            if "=" not in token and takes_value.get(token[:2], True) \
                    and index < len(tokens) \
                    and not tokens[index].startswith("-"):
                index += 1
            continue
        break
    if index >= len(tokens):
        return None, []
    return tokens[index], tokens[index + 1:]


def validate_manual_examples(root: Path, manual: str,
                             _budget: _Budget | None = None,
                             *, check_coverage: bool = True) -> dict:
    """手册命令/示例全验证：覆盖、存在、长/短选项、子命令、
    选项 choices 值与模板 id（R9 C-M2）。

    ``check_coverage=False`` 供 quickstart catalog 复用同一
    参数层校验（catalog 是速查子集，不要求覆盖全部工具）。
    """
    root = Path(root)
    budget = _budget if _budget is not None else _Budget()
    problems: list[str] = []
    tool_paths, diag, truncated = _list_py_files(
        root / "tools", root, _MAX_TOOL_FILES)
    if diag is not None:
        problems.append(
            f"tools/ {_DIAG_MESSAGES.get(diag, diag)}，无法核对手册覆盖")
    if truncated:
        problems.append(
            f"tools/ 工具文件数超过上限 {_MAX_TOOL_FILES}")
    all_tools = [p.name for p in tool_paths]
    examples = extract_manual_examples(manual)
    if len(examples) >= _MAX_EXAMPLES:
        problems.append(f"手册示例数达到上限 {_MAX_EXAMPLES}，拒绝全量校验")
    documented = {e["tool"] for e in examples}
    if check_coverage:
        for tool in all_tools:
            if tool not in documented:
                problems.append(f"手册未覆盖工具 tools\\{tool}")
    declarations: dict[str, dict] = {}
    options_checked = 0
    short_options_checked = 0
    subcommands_checked = 0
    choices_checked = 0
    for example in examples:
        tool = example["tool"]
        if tool not in all_tools:
            problems.append(f"手册引用不存在的工具 tools\\{tool}")
            continue
        if tool not in declarations:
            if budget.exceeded:
                problems.append("手册校验读取预算超限，停止继续校验")
                break
            declarations[tool] = _tool_declarations(
                root / "tools" / tool, root, budget)
            decl_diag = declarations[tool]["diag"]
            if decl_diag is not None:
                problems.append(
                    f"工具源码{_DIAG_MESSAGES.get(decl_diag, decl_diag)}"
                    f" tools\\{tool}，声明无法核对")
        declared = declarations[tool]
        for option in example["options"]:
            options_checked += 1
            if option != "--help" and option not in declared["options"]:
                problems.append(
                    f"手册示例选项不存在 tools\\{tool} {option}")
        for short in example["short_options"]:
            short_options_checked += 1
            if short != "h" and short not in declared["short_options"]:
                problems.append(
                    f"手册示例短选项不存在 tools\\{tool} -{short}")
        # R9 C-M2：选项 choices 值校验（字面量声明 + 静态映射）。
        tokens = example["tokens"]
        for index, token in enumerate(tokens):
            if not token.startswith("--"):
                continue
            name, eq, inline = token.partition("=")
            name = name.split("|")[0]
            choices = declared["option_choices"].get(name) \
                or _KNOWN_OPTION_CHOICES.get((tool, name))
            if not choices:
                continue
            if eq:
                value = inline
            elif index + 1 < len(tokens) \
                    and not tokens[index + 1].startswith("-"):
                value = tokens[index + 1]
            else:
                continue
            for alternative in value.strip("[]()").split("|"):
                alternative = alternative.strip("[]()\"'")
                if not alternative or any(
                        mark in alternative
                        for mark in ("<", ">", "{", "}", "$", "…")):
                    continue
                choices_checked += 1
                if alternative not in choices:
                    problems.append(
                        f"手册示例选项值不存在 tools\\{tool} "
                        f"{name} {alternative}")
        # daily.py template <id> 须为内置模板 id。
        if tool == "daily.py" and len(tokens) >= 2 \
                and tokens[0] == "template":
            template_id = tokens[1].strip("[]()\"'")
            if template_id and not any(
                    mark in template_id
                    for mark in ("<", ">", "{", "}", "$", "…", "|")):
                choices_checked += 1
                if template_id not in _BUILTIN_TEMPLATE_IDS:
                    problems.append(
                        "手册示例模板 id 不存在 tools\\daily.py "
                        f"template {template_id}")
        if tool in _FREE_FORM_TOOLS or not example["tokens"]:
            continue
        first, following = _first_positional(
            example["tokens"], declared["takes_value"])
        if first is None:
            continue
        candidates = [part.strip("[]")
                      for part in first.strip("[]").split("|")]
        if "|" in first:
            # 表格备选跨 token（如 [alerts\|ack <id>\|verify]）
            for token in following:
                if "|" not in token:
                    continue
                candidates.extend(
                    part.strip("[]") for part in token.split("|"))
        for sub in candidates:
            if not _SUBCOMMAND_RE.fullmatch(sub):
                continue
            subcommands_checked += 1
            if sub not in declared["subcommands"]:
                problems.append(
                    f"手册示例子命令不存在 tools\\{tool} {sub}")
    shown, total = _cap_problems(problems)
    return {"ok": total == 0, "problems": shown,
            "problems_total": total,
            "problems_truncated": total > len(shown),
            "tools_total": len(all_tools),
            "tools_documented": len(documented & set(all_tools)),
            "examples_checked": len(examples),
            "options_checked": options_checked,
            "short_options_checked": short_options_checked,
            "subcommands_checked": subcommands_checked,
            "choices_checked": choices_checked}


def _quickstart_catalog_commands(
        root: Path, budget: _Budget) -> list[str] | None:
    """AST 静态解析 quickstart COMMAND_CATALOG（不执行代码）。"""
    text, diag, size = _read_diag(
        root / "tools" / "quickstart.py", root)
    budget.charge(size)
    if diag is not None or not text:
        return None
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        elif isinstance(node, ast.Assign) \
                and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        if not (isinstance(target, ast.Name)
                and target.id == "COMMAND_CATALOG"
                and value is not None):
            continue
        try:
            catalog = ast.literal_eval(value)
            commands = []
            for _group, items in catalog:
                for command, _desc in items:
                    if not isinstance(command, str):
                        return None
                    commands.append(command)
            return commands
        except (TypeError, ValueError, SyntaxError,
                RecursionError):
            return None
    return None


def validate_catalog_commands(
        root: Path,
        _budget: _Budget | None = None) -> dict:
    """quickstart catalog 参数层校验（R9 C-M2）。

    catalog 每条命令复用手册示例校验（工具存在、长/短选项、
    子命令、choices），``--bogus-opt`` 不再全绿。
    """
    root = Path(root)
    budget = _budget if _budget is not None else _Budget()
    commands = _quickstart_catalog_commands(root, budget)
    if commands is None:
        return {"ok": False,
                "problems": ["tools/quickstart.py "
                             "COMMAND_CATALOG 缺失或不可静态解析"],
                "commands_checked": 0}
    pseudo_manual = "\n".join(
        f"`{command}`" for command in commands)
    result = validate_manual_examples(
        root, pseudo_manual, budget, check_coverage=False)
    problems = [f"quickstart catalog：{problem}"
                for problem in result["problems"]]
    return {"ok": not problems, "problems": problems,
            "commands_checked": len(commands),
            "options_checked": result["options_checked"],
            "subcommands_checked": result["subcommands_checked"],
            "choices_checked": result["choices_checked"]}


_REF_DEF_RE = re.compile(
    r"^[ \t]{0,3}\[([^\]\n]{1,200})\]:[ \t]*"
    r"(?:<([^>\n]{1,2048})>|(\S{1,2048}))", re.M)
_HREF_RE = re.compile(
    r"(?i)<(?:a|img|link)\b[^>]{0,512}?\b(?:href|src)\s*=\s*"
    r"(?:\"([^\"]{0,2048})\"|'([^']{0,2048})'"
    r"|([^\s>]{1,2048}))")


def _extract_links(text: str) -> tuple[list[str], int, bool]:
    """线性扫描提取链接目标（无回溯正则，防 ReDoS）。

    覆盖内联 ``[text](target)``、参考式定义
    ``[label]: target`` 与 HTML ``<a href>``/``<img src>``
    （R9 C-M3），三者同围栏校验。链接文本/目标各限 2048
    字符、每文档链接数有上限。返回
    (目标列表, 超长/无效计数, 是否因数量上限截断)。
    """
    links: list[str] = []
    invalid = 0
    pos = 0
    while len(links) < _MAX_LINKS_PER_DOC:
        index = text.find("](", pos)
        if index == -1:
            break
        open_bracket = text.rfind(
            "[", max(0, index - _MAX_LINK_TEXT), index)
        if open_bracket == -1:
            pos = index + 2
            continue
        start = index + 2
        end = text.find(")", start, start + _MAX_LINK_TARGET + 512)
        if end == -1:
            invalid += 1
            pos = start + _MAX_LINK_TARGET
            continue
        raw = text[start:end].strip()
        if raw.startswith("<"):
            closing = raw.find(">")
            target = raw[1:closing] if closing != -1 else raw[1:]
        else:
            target = raw.split()[0] if raw.split() else ""
        if len(target) > _MAX_LINK_TARGET:
            invalid += 1
        else:
            links.append(target)
        pos = end + 1
    truncated = text.find("](", pos) != -1 \
        and len(links) >= _MAX_LINKS_PER_DOC
    # 参考式定义（脚注 [^x]: 不是链接，跳过）。
    for match in _REF_DEF_RE.finditer(text):
        if len(links) >= _MAX_LINKS_PER_DOC:
            truncated = True
            break
        if match.group(1).startswith("^"):
            continue
        links.append(match.group(2) or match.group(3) or "")
    # HTML href/src。
    for match in _HREF_RE.finditer(text):
        if len(links) >= _MAX_LINKS_PER_DOC:
            truncated = True
            break
        target = next(
            (g for g in match.groups() if g is not None), "")
        if len(target) > _MAX_LINK_TARGET:
            invalid += 1
        else:
            links.append(target)
    return links, invalid, truncated

def _heading_slugs(text: str) -> set[str]:
    """GitHub 风格标题锚点集合（含显式 {#id}）。"""
    slugs: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        explicit = re.search(r"\{#([A-Za-z0-9_\-]+)\}\s*$", stripped)
        if explicit:
            slugs.add(explicit.group(1).lower())
        match = re.match(r"#{1,6}\s+(.*)$", stripped)
        if not match:
            continue
        heading = match.group(1).strip().rstrip("#").strip()
        heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        heading = heading.replace("`", "").replace("*", "")
        slug = "".join(
            ch if (ch.isalnum() or ch in "-_") else
            "-" if ch.isspace() else ""
            for ch in heading.lower())
        slug = re.sub(r"-+", "-", slug).strip("-")
        if slug:
            slugs.add(slug)
    return slugs


def _validate_one_link(root: Path, relative: str, link: str,
                       texts: dict[str, str],
                       budget: _Budget,
                       slug_cache: dict[str, set[str]] | None = None,
                       ) -> str | None:
    if any(ord(ch) < 32 or 127 <= ord(ch) <= 159
           or ch in _INVISIBLE for ch in link):
        return f"{relative} 链接含控制/不可见字符 {_clean_problem(link)}"
    if not link:
        return f"{relative} 链接目标为空"
    path_part, _, fragment = link.partition("#")
    path_part = path_part.split("?", 1)[0]
    if not path_part:
        # 同文档锚点
        if fragment:
            try:
                anchor = unquote(fragment, errors="strict")
            except (UnicodeDecodeError, ValueError):
                return f"{relative} 锚点编码无效 {_clean_problem(link)}"
            slugs = (slug_cache or {}).get(relative)
            if slugs is None:
                slugs = _heading_slugs(texts.get(relative, ""))
                if slug_cache is not None:
                    slug_cache[relative] = slugs
            if anchor.lower() not in slugs:
                return f"{relative} 锚点不存在 {_clean_problem(link)}"
        return None
    scheme = _SCHEME_RE.match(path_part)
    if scheme:
        if scheme.group(1).lower() in ("http", "https", "mailto"):
            return None
        return (f"{relative} 链接 scheme 不允许 "
                f"{scheme.group(1).lower()}:…")
    if path_part.startswith(("//", "\\\\")):
        return f"{relative} 链接为协议相对/UNC，拒绝 {_clean_problem(link)}"
    if path_part.startswith(("/", "\\")):
        return f"{relative} 链接为绝对路径，拒绝 {_clean_problem(link)}"
    try:
        decoded = unquote(path_part, errors="strict")
    except (UnicodeDecodeError, ValueError):
        return f"{relative} 链接编码无效 {_clean_problem(link)}"
    if "\x00" in decoded or decoded.startswith(("/", "\\")) \
            or _DRIVE_RE.match(decoded):
        return (f"{relative} 链接为绝对路径/盘符，拒绝 "
                f"{_clean_problem(link)}")
    # 规范化后强制 root 内：以文档所在目录为起点逐段折叠 .. 。
    stack = list(Path(relative).parent.parts)
    if stack == ["."]:
        stack = []
    for part in decoded.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not stack:
                return (f"{relative} 链接越出项目根，拒绝 "
                        f"{_clean_problem(link)}")
            stack.pop()
        else:
            stack.append(part)
    if not stack:
        return f"{relative} 链接目标为目录 {_clean_problem(link)}"
    target = root.joinpath(*stack)
    diag = _component_diag(root, target)
    if diag == "missing":
        return f"{relative} 链接不存在 {_clean_problem(link)}"
    if diag is not None:
        return (f"{relative} 链接目标"
                f"{_DIAG_MESSAGES.get(diag, diag)} "
                f"{_clean_problem(link)}")
    try:
        info = target.lstat()
    except OSError:
        return f"{relative} 链接不存在 {_clean_problem(link)}"
    if not stat_module.S_ISREG(info.st_mode):
        return f"{relative} 链接目标非普通文件 {_clean_problem(link)}"
    if fragment and target.suffix.lower() in (".md", ".markdown"):
        try:
            anchor = unquote(fragment, errors="strict")
        except (UnicodeDecodeError, ValueError):
            return f"{relative} 锚点编码无效 {_clean_problem(link)}"
        target_relative = "/".join(stack)
        target_text = texts.get(target_relative)
        if target_text is None:
            if budget.exceeded:
                return "链接校验读取预算超限，停止锚点校验"
            target_text, read_diag, size = _read_diag(target, root)
            budget.charge(size)
            if read_diag is not None:
                return (f"{relative} 链接目标"
                        f"{_DIAG_MESSAGES.get(read_diag, read_diag)} "
                        f"{_clean_problem(link)}")
            texts[target_relative] = target_text
        slugs = (slug_cache or {}).get(target_relative)
        if slugs is None:
            slugs = _heading_slugs(target_text)
            if slug_cache is not None:
                slug_cache[target_relative] = slugs
        if anchor.lower() not in slugs:
            return f"{relative} 锚点不存在 {_clean_problem(link)}"
    return None


def _validate_links(root: Path, texts: dict[str, str],
                    budget: _Budget) -> list[str]:
    problems = []
    slug_cache: dict[str, set[str]] = {}
    for relative in _LINK_DOCS:
        links, invalid, truncated = _extract_links(
            texts.get(relative, ""))
        if invalid:
            problems.append(
                f"{relative} 含 {invalid} 条超长/无效链接"
                f"（目标上限 {_MAX_LINK_TARGET} 字符）")
        if truncated:
            problems.append(
                f"{relative} 链接数超过上限 {_MAX_LINKS_PER_DOC}")
        for link in links:
            problem = _validate_one_link(
                root, relative, link, texts, budget, slug_cache)
            if problem:
                problems.append(problem)
    return problems


def _secret_scan(relative: str, text: str) -> list[str]:
    """文档密钥样式扫描：只报文件:行号与类型，永不回显值。"""
    problems = []
    for line_number, line in enumerate(text.splitlines(), 1):
        for kind, pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                problems.append(
                    f"{relative}:{line_number} 疑似密钥"
                    f"（{kind}，值已隐藏）")
                break
        if len(problems) >= _MAX_SECRET_HITS_PER_DOC:
            problems.append(
                f"{relative} 疑似密钥命中过多，仅报前 "
                f"{_MAX_SECRET_HITS_PER_DOC} 处")
            break
    return problems


def _escape_docstring(line: str) -> str:
    """docstring 首行：HTML 转义并中和反引号/[]()/<>/#，脱敏密钥。"""
    text = _redact_secrets(_strip_invisible(line).strip())[:160]
    text = html.escape(text, quote=False)
    text = text.replace("`", "'").replace("[", "\\[") \
        .replace("]", "\\]").replace("(", "\\(").replace(")", "\\)") \
        .replace("|", "\\|").replace("#", "\\#")
    if text[:1] in ("-", "+", "*"):
        text = "\\" + text
    return text


def _escape_code(text: str) -> str:
    """代码跨度内文本（签名/名称）：脱敏、剥不可见、反引号与 | 中和。"""
    cleaned = _redact_secrets(_strip_invisible(text))
    return " ".join(cleaned.split()).replace("`", "'") \
        .replace("|", "\\|")


def _escape_stem(stem: str) -> str:
    """模块 stem 转义，防文件名注入 Markdown/HTML。"""
    text = html.escape(_strip_invisible(stem).strip(), quote=False)
    for ch in ("`", "[", "]", "(", ")", "#", "|", "*", " "):
        text = text.replace(ch, "\\" + ch if ch != " " else "%20")
    return text


def _docstring_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node) or ""
    line = doc.strip().splitlines()[0].strip() if doc.strip() else ""
    return _escape_docstring(line) if line else ""


def _annotation(node: ast.expr | None) -> str:
    if node is None:
        return ""
    try:
        return ": " + _escape_code(ast.unparse(node))
    except Exception:  # pragma: no cover - unparse 极端失败兜底
        return ": …"


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """签名只保留参数名+注解，默认值一律渲染 =…（防密钥抄入）。"""
    args = node.args
    parts: list[str] = []
    positional = list(args.posonlyargs) + list(args.args)
    defaults: list[ast.expr | None] = \
        [None] * (len(positional) - len(args.defaults)) \
        + list(args.defaults)
    for position, (arg, default) in enumerate(
            zip(positional, defaults)):
        part = _escape_code(arg.arg) + _annotation(arg.annotation)
        if default is not None:
            part += "=…"
        parts.append(part)
        if args.posonlyargs and position == len(args.posonlyargs) - 1:
            parts.append("/")
    if args.vararg is not None:
        parts.append("*" + _escape_code(args.vararg.arg)
                     + _annotation(args.vararg.annotation))
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        part = _escape_code(arg.arg) + _annotation(arg.annotation)
        if default is not None:
            part += "=…"
        parts.append(part)
    if args.kwarg is not None:
        parts.append("**" + _escape_code(args.kwarg.arg)
                     + _annotation(args.kwarg.annotation))
    text = f"{_escape_code(node.name)}({', '.join(parts)})"
    return text[:220]


def _generate_api_reference(
        root: Path,
        budget: _Budget | None = None) -> tuple[str, list[dict]]:
    """生成 API 参考并收集结构化模块问题（坏模块绝不 fail-open）。"""
    budget = budget if budget is not None else _Budget()
    problems: list[dict] = []
    package = root / "src" / "xg_platform"
    module_paths, diag, truncated = _list_py_files(
        package, root, _MAX_MODULE_FILES)
    modules = [p for p in module_paths
               if not p.name.startswith("_")]
    if diag is not None:
        problems.append({"module": "", "kind": diag,
                         "detail": "src/xg_platform "
                         + _DIAG_MESSAGES.get(diag, diag)})
        modules = []
    elif truncated:
        problems.append({"module": "", "kind": "too_many_files",
                         "detail": f"模块文件数超过上限 "
                                   f"{_MAX_MODULE_FILES}"})
    if diag is None and not modules:
        problems.append({"module": "", "kind": "no_modules",
                         "detail": "src/xg_platform 无公开模块"})
    present_stems = {path.stem for path in modules}
    for module_name, _tool in REQUIRED_MODULES:
        if diag is None and module_name not in present_stems:
            problems.append({
                "module": module_name, "kind": "missing",
                "detail": f"必需模块 xg_platform.{module_name} "
                          "缺失（能力宣称无实现，R9 C-H2）"})
    lines = [
        "# 轩哥AI智能体平台 · API 参考（自动生成）",
        "",
        f"> 平台版本 {__version__}；由 `py tools\\docs_check.py "
        "generate-api` 从源码 AST 生成，请勿手改。",
        "> 只收录顶层公开模块/类/函数；私有实现（下划线开头）不构成"
        "稳定 API。签名默认值一律渲染 =…，docstring 已转义脱敏。"
        "模型/工具输出永不构成授权，安全口径见"
        " [ARCHITECTURE.md](ARCHITECTURE.md) 与"
        " [USER_MANUAL.md](USER_MANUAL.md)。",
        "",
    ]
    total_classes = 0
    total_functions = 0
    body: list[str] = []
    for path in modules:
        stem = _escape_stem(path.stem)
        if budget.exceeded:
            problems.append({"module": path.stem, "kind": "budget",
                             "detail": _DIAG_MESSAGES["budget"]})
            body += [f"## xg_platform.{stem}", "",
                     "（读取预算超限，未生成。）", ""]
            continue
        source, read_diag, size = _read_diag(path, root)
        budget.charge(size)
        if read_diag is not None:
            problems.append({
                "module": path.stem, "kind": read_diag,
                "detail": _DIAG_MESSAGES.get(read_diag, read_diag)})
            body += [f"## xg_platform.{stem}", "",
                     f"（源码{_DIAG_MESSAGES.get(read_diag, read_diag)}"
                     "，生成器如实标注。）", ""]
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            problems.append({
                "module": path.stem, "kind": "parse_error",
                "detail": _DIAG_MESSAGES["parse_error"]})
            body += [f"## xg_platform.{stem}", "",
                     "（源码不可解析，生成器如实标注。）", ""]
            continue
        module_doc = _docstring_line(tree)
        body += [f"## xg_platform.{stem}", ""]
        if module_doc:
            body += [module_doc, ""]
        entries: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef) \
                    and not node.name.startswith("_"):
                total_classes += 1
                methods = [n.name for n in node.body
                           if isinstance(n, (ast.FunctionDef,
                                             ast.AsyncFunctionDef))
                           and not n.name.startswith("_")]
                detail = _docstring_line(node)
                entry = f"- `class {_escape_code(node.name)}`"
                if detail:
                    entry += f" — {detail}"
                if methods:
                    entry += "；公开方法：" + "、".join(
                        f"`{_escape_code(m)}`" for m in methods[:24])
                    if len(methods) > 24:
                        entry += f" 等 {len(methods)} 个"
                entries.append(entry)
            elif isinstance(node, (ast.FunctionDef,
                                   ast.AsyncFunctionDef)) \
                    and not node.name.startswith("_"):
                total_functions += 1
                detail = _docstring_line(node)
                entry = f"- `{_signature(node)}`"
                if detail:
                    entry += f" — {detail}"
                entries.append(entry)
        body += entries or ["（无顶层公开定义。）"]
        body.append("")
    lines += [
        f"覆盖 {len(modules)} 个公开模块、{total_classes} 个公开类、"
        f"{total_functions} 个公开函数。",
        "",
    ]
    return "\n".join(lines + body).rstrip() + "\n", problems


def generate_api_reference(root: Path | None = None) -> str:
    """由源码 AST 确定性生成 API 参考（公开模块/类/函数）。

    只收录顶层公开定义（不含下划线私有与测试）；类附公开方法名。
    生成结果无时间戳，同源码逐字可复现，供新鲜度校验。坏模块在
    正文如实标注，结构化问题经 check_documentation 计入。
    """
    root = Path(root) if root else ROOT
    text, _problems = _generate_api_reference(root)
    return text


def _check_write_parent(root: Path, docs: Path) -> None:
    """临写前复检父目录链接/junction 且 resolve 后仍在 root 内。"""
    diag = _component_diag(root, docs)
    if diag is not None:
        raise ValueError(
            f"API 参考父目录{_DIAG_MESSAGES.get(diag, diag)}，拒绝写入")
    try:
        info = docs.lstat()
    except OSError as exc:
        raise ValueError("API 参考父目录不可读，拒绝写入") from exc
    if _is_link(info) or not stat_module.S_ISDIR(info.st_mode):
        raise ValueError("API 参考父目录为链接或非目录，拒绝写入")
    try:
        resolved_root = root.resolve()
        resolved_docs = docs.resolve()
    except OSError as exc:
        raise ValueError("API 参考路径解析失败，拒绝写入") from exc
    if resolved_docs != resolved_root / "docs" \
            and resolved_root not in resolved_docs.parents:
        raise ValueError("API 参考父目录越出项目根，拒绝写入")


def write_api_reference(root: Path | None = None) -> dict:
    """原子生成 docs/API_REFERENCE.md（拒绝符号链接目标）。

    root 不存在/无 src/xg_platform/零公开模块时报错且不建目录树；
    先生成、临写前复检父目录链接/junction、写后校验 resolve
    仍在 root 内。坏模块仍落盘标注并在结果 problems 中报告，
    调用方须据此非零退出（不 fail-open）。
    """
    root = Path(root) if root else ROOT
    if not root.is_dir():
        raise ValueError("项目根不存在或非目录，拒绝生成 API 参考")
    content, problems = _generate_api_reference(root)
    # R9 C-M4：生成后扫描，命中密钥形态拒绝落盘。
    secret_hits = _secret_scan("API_REFERENCE（生成）", content)
    generic_hits = [
        match.group(0)[:40]
        for match in _GENERIC_SECRET_ASSIGN_RE.finditer(content)
        if "已脱敏" not in match.group(0)]
    if secret_hits or generic_hits:
        raise ValueError(
            "API 参考生成内容命中密钥形态，拒绝落盘："
            + "；".join(_clean_problem(hit)
                        for hit in secret_hits[:3]))
    fatal = [p for p in problems if p["kind"] in (
        "missing", "no_modules", "symlink", "non_regular",
        "outside", "unreadable") and not p["module"]]
    if fatal:
        raise ValueError(
            "无法生成 API 参考：" + "；".join(
                _clean_problem(p["detail"]) for p in fatal))
    docs = root / "docs"
    target = docs / "API_REFERENCE.md"
    if os.path.lexists(docs):
        _check_write_parent(root, docs)
    else:
        docs.mkdir()
        _check_write_parent(root, docs)
    if os.path.lexists(target):
        try:
            info = target.lstat()
        except OSError as exc:
            raise ValueError("API 参考目标不可读，拒绝写入") from exc
        if _is_link(info) or not stat_module.S_ISREG(info.st_mode):
            raise ValueError("API 参考目标为链接或非普通文件，拒绝写入")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(docs), prefix=".API_REFERENCE.", suffix=".tmp")
    try:
        try:
            os.chmod(tmp_name, 0o644)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        # 临写前复检：父目录/目标在生成期间被换成链接即拒绝。
        _check_write_parent(root, docs)
        if os.path.lexists(target):
            info = target.lstat()
            if _is_link(info) \
                    or not stat_module.S_ISREG(info.st_mode):
                raise ValueError(
                    "API 参考目标为链接或非普通文件，拒绝写入")
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    # 写后校验：目标仍为根内普通文件（竞态残余如实报错）。
    _check_write_parent(root, docs)
    info = target.lstat()
    if _is_link(info) or not stat_module.S_ISREG(info.st_mode):
        raise ValueError("API 参考写后校验失败：目标为链接或非普通文件")
    resolved_root = root.resolve()
    if resolved_root not in target.resolve().parents:
        raise ValueError("API 参考写后校验失败：目标越出项目根")
    return {"path": "docs/API_REFERENCE.md", "bytes": len(
        content.encode("utf-8")), "lines": content.count("\n"),
            "problems": [
                {"module": _clean_problem(p["module"], 120),
                 "kind": p["kind"],
                 "detail": _clean_problem(p["detail"])}
                for p in problems]}


def check_documentation(root: Path | None = None) -> dict:
    """文档全量校验：手册示例/链接/架构/API 新鲜度/迁移口径。"""
    root = Path(root) if root else ROOT
    budget = _Budget()
    problems: list[str] = []
    texts: dict[str, str] = {}
    for relative in REQUIRED_DOCS:
        text, diag, size = _read_diag(root / relative, root)
        budget.charge(size)
        texts[relative] = text
        if diag is not None:
            problems.append(
                f"{relative} {_DIAG_MESSAGES.get(diag, diag)}")
        elif not text.strip():
            problems.append(f"{relative} 为空文件")
    # README/CHANGELOG 非空已查；版本与 __version__ 一致。
    readme = texts.get("README.md", "")
    if readme.strip():
        match = re.search(r"当前版本：([0-9][0-9A-Za-z.\-]*)", readme)
        if not match:
            problems.append("README 未记录当前版本")
        elif match.group(1) != __version__:
            problems.append(
                f"README 当前版本 {_clean_problem(match.group(1), 60)}"
                f" 与平台版本 {__version__} 不一致")
    changelog = texts.get("CHANGELOG.md", "")
    if changelog.strip() and __version__ not in changelog:
        problems.append(f"CHANGELOG 未记录当前版本 {__version__}")
    for relative in REQUIRED_DOCS:
        if texts.get(relative):
            problems += _secret_scan(relative, texts[relative])
    manual_result = validate_manual_examples(
        root, texts.get("docs/USER_MANUAL.md", ""), budget)
    problems += manual_result["problems"]
    catalog_result = validate_catalog_commands(root, budget)
    problems += catalog_result["problems"]
    # R9 C-H2：必需模块/CLI 入口存在 + API 参考含模块节。
    api_text_for_modules = texts.get("docs/API_REFERENCE.md", "")
    for module_name, tool_relative in REQUIRED_MODULES:
        module_path = root / "src" / "xg_platform" \
            / f"{module_name}.py"
        module_diag = _component_diag(root, module_path)
        if module_diag is not None:
            problems.append(
                f"必需模块 src/xg_platform/{module_name}.py "
                f"{_DIAG_MESSAGES.get(module_diag, module_diag)}"
                "（能力宣称无实现）")
        tool_diag = _component_diag(root, root / tool_relative)
        if tool_diag is not None:
            problems.append(
                f"必需工具 {tool_relative} "
                f"{_DIAG_MESSAGES.get(tool_diag, tool_diag)}")
        if f"## xg_platform.{module_name}" \
                not in api_text_for_modules:
            problems.append(
                f"API_REFERENCE 缺必需模块节 "
                f"xg_platform.{module_name}")
    if manual_result["problems_truncated"]:
        problems.append(
            f"手册问题共 {manual_result['problems_total']} 条，"
            f"仅展示前 {_MAX_PROBLEMS_SHOWN} 条")
    problems += _validate_links(root, texts, budget)
    architecture = texts.get("docs/ARCHITECTURE.md", "")
    if architecture.strip():
        for marker in _ARCHITECTURE_MARKERS:
            if marker not in architecture:
                problems.append(f"ARCHITECTURE 未记录口径：{marker}")
        for stale in _ARCHITECTURE_STALE:
            if stale in architecture:
                problems.append(f"ARCHITECTURE 含过期口径：{stale}")
    migration = texts.get("docs/MIGRATION_GUIDE.md", "")
    if migration.strip():
        for version in _MIGRATION_VERSIONS:
            if not re.search(rf"(?m)^#{{2,3}} .*{re.escape(version)}\b",
                             migration):
                problems.append(f"MIGRATION_GUIDE 缺 {version} 迁移章节")
        for marker in _MIGRATION_MARKERS:
            if marker not in migration:
                problems.append(f"MIGRATION_GUIDE 未记录口径：{marker}")
        if __version__ not in migration:
            problems.append(
                f"MIGRATION_GUIDE 未记录当前版本 {__version__}")
    api_reference = texts.get("docs/API_REFERENCE.md", "")
    generated, api_problems = _generate_api_reference(root, budget)
    for problem in api_problems:
        where = (f"模块 xg_platform.{problem['module']}"
                 if problem["module"] else "API 生成")
        problems.append(f"{where} {problem['detail']}")
    api_fresh = api_reference == generated
    if api_reference and not api_fresh:
        problems.append(
            "API_REFERENCE 与源码不一致，运行 "
            "py tools\\docs_check.py generate-api 重新生成")
    if budget.exceeded:
        problems.append(
            f"文档校验读取预算超限（文件 {budget.files}/"
            f"{_MAX_FILES_READ}，字节 {budget.bytes}/"
            f"{_MAX_TOTAL_BYTES}），结果不完整")
    shown, total = _cap_problems(problems)
    return {"ok": total == 0, "problems": shown,
            "problems_total": total,
            "problems_truncated": total > len(shown),
            "manual": manual_result,
            "catalog": catalog_result, "api_fresh": api_fresh,
            "api_problems": [
                {"module": _clean_problem(p["module"], 120),
                 "kind": p["kind"],
                 "detail": _clean_problem(p["detail"])}
                for p in api_problems],
            "budget": budget.summary(),
            "docs_checked": len(REQUIRED_DOCS),
            "version": __version__}
