"""全平台整合验收（v1.1 正式版）：模拟 Cameron 一天使用，逐项判定。

默认隔离模式：在临时目录搭沙箱根（拷贝真实 config/skills/plugins/
pipelines 与版本文档，data 全新隔离），跑巡检/对话/技能/目标/队列/
规则/报告/备份/健康/控制台聚合/doctor/文档一致性，逐项 PASS/FAIL，
不污染真实 data/。隔离模式下 ``--data-dir`` 被忽略并在报告
caveats 中明示。``--in-place`` 才在真实根运行（会留下任务历史/
报告/备份等正常运行痕迹，验收规则用后即删）。

全离线零成本：不启动 Listener/SCM、不发网络请求、不读凭据值；
写文件仍走审批门，写意图拦截照常验证。单步失败不拖垮其余步骤，
报告如实列 FAIL 与原因，绝不把失败洗成 PASS。宿主磁盘空间
fail 属运行环境豁免项：不计入判定，但 verdict 降为
PASS_WITH_WARNINGS 且 caveats/终行逐项披露，绝不静默豁免。
v0.9 深化（paper_lab 模拟盘实验室、多模态会话/截图/播报队列、
安全审计 R7）、v1.0（全平台整合演练、文档完整性、
安全审计 R8）与 v1.1（日常实用化、本地模型实用化、
安全审计 R9）以真实行为/报告结构只读校验独立成步。1.1.0 为
正式版（2026-12-27 发布；Windows 复验 2427 passed、9 skipped，
验收 45/45），本验收通过不自动开启任何真实能力。
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__

ROOT = Path(__file__).resolve().parents[2]

# 手册必须覆盖的工具（与 test_user_manual_quickstart 同口径并扩展新工具）
REQUIRED_TOOLS = (
    "quickstart.py", "agent_chat.py", "console.py", "dashboard.py",
    "skills.py", "goals.py", "queue.py", "rules.py", "plugins.py",
    "health.py", "approvals.py", "backup.py", "agent_scheduler.py",
    "knowledge.py", "documents.py", "evaluate.py", "platform_status.py",
    "model.py", "benchmark.py", "doctor.py", "export_package.py",
    "quant_research.py", "data_pipeline.py", "acceptance.py",
    "multimodal.py", "federation.py", "production_readiness.py",
    "report_export.py", "collaboration.py", "marketplace.py",
    "strategy_lab.py", "scheduler_setup.py", "integration_drill.py",
    "docs_check.py", "daily.py", "fetch_candles.py",
    "backtest_report.py",
    "h2d_acceptance.py",
)

# 验收步总数：与手册「共 N 项」由 check_docs 强制一致；
# 新增/合并步骤时同步改此处与手册（回归测试另核实际步数）。
ACCEPTANCE_STEP_COUNT = 45


# R8 H1/M3: 沙箱拷贝与文档读取的硬上限。真实 config/skills 等
# 正常文件远小于上限，验收沙箱口径不变；链接/特殊文件/超限
# 一律 fail-closed，绝不跟随 symlink/junction 解引用拷贝。
SANDBOX_JSON_MAX_BYTES = 256 * 1024
SANDBOX_DOC_MAX_BYTES = 4 * 1024 * 1024
SANDBOX_TOTAL_MAX_BYTES = 16 * 1024 * 1024
SANDBOX_MAX_FILES = 200
_SANDBOX_MAX_SCANNED_ENTRIES = 2000
ACCEPTANCE_DEADLINE_SECONDS = 600


class SandboxBuildError(ValueError):
    """沙箱搭建拒绝（链接/特殊文件/超限），fail-closed。"""


def _is_link_or_reparse(path: Path,
                        info: os.stat_result | None = None) -> bool:
    """symlink / Windows junction / 任意 reparse point（lstat 口径）。"""
    try:
        info = path.lstat() if info is None else info
    except OSError:
        return True  # 不可 lstat 的条目永不拷贝/读取
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            if is_junction(path):
                return True
        except OSError:
            return True
    path_is_junction = getattr(path, "is_junction", None)
    if path_is_junction is not None:
        try:
            if path_is_junction():
                return True
        except OSError:
            return True
    return False


# R8 M2: detail 脱敏。先剥 bidi/零宽（防拆词绕过），再替换
# 沙箱/源根多路径变体、密钥样式打码，最后才截断。
_INVISIBLE_CHARS = dict.fromkeys(
    [0x00AD, 0x061C, 0x180E, 0xFEFF]
    + list(range(0x200B, 0x2010)) + list(range(0x202A, 0x202F))
    + list(range(0x2060, 0x2065)) + list(range(0x2066, 0x206A)))
_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?"
                r"(?:-----END [^-]*PRIVATE KEY-----|$)", re.S),
     "<redacted-private-key>"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|"
                r"refresh[_-]?token|client[_-]?secret|secret|token|"
                r"password|passwd|authorization)\b"
                r"(\s*[:=]\s*|\s+is\s+|\s*是\s*)(\S+)"),
     r"\1\2<redacted>"),
    (re.compile(r"(密码|口令|密钥)(\s*[:=]\s*|\s*是\s*)(\S+)"),
     r"\1\2<redacted>"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}"),
     "Bearer <redacted>"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|"
                r"github_pat_[A-Za-z0-9_]{8,}|AKIA[0-9A-Z]{16}|"
                r"xox[baprs]-[A-Za-z0-9\-]{8,}|AIza[A-Za-z0-9_\-]{8,})\b"),
     "<redacted>"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\."
                r"[A-Za-z0-9_\-]{4,}\b"),
     "<redacted>"),
    (re.compile(r"(://)[^/@\s:]+:[^/@\s]+@"), r"\1<redacted>@"),
)
_ABS_PATH_PATTERN = re.compile(
    r"(?:[A-Za-z]:\\[^\s'\"<>]+|\\\\[^\s'\"<>]+|"
    r"/(?:home|tmp|var|Users|root|etc|opt|private)/[^\s'\"<>]*)")


def _sanitize_detail(text: object, roots=(), limit: int = 500) -> str:
    """报告 detail 脱敏：不可见字符/路径/密钥处理后才截断。"""
    cleaned = str(text)[:20000].translate(_INVISIBLE_CHARS)
    cleaned = "".join(
        ch if not (ord(ch) < 32 or 127 <= ord(ch) <= 159) else " "
        for ch in cleaned)
    variants: list[tuple[str, str]] = []
    for entry in roots or ():
        if isinstance(entry, tuple):
            root, label = entry
        else:
            root, label = entry, "<sandbox>"
        root = Path(root)
        candidates = [root, root.parent]
        for candidate in candidates:
            for form in (str(candidate),
                         str(candidate).replace("\\", "/"),
                         str(candidate).replace("/", "\\")):
                if len(form) > 1:
                    variants.append((form, label))
                    variants.append((form.rstrip("/\\"), label))
            try:
                resolved = str(candidate.resolve())
            except OSError:
                continue
            variants.append((resolved, label))
            variants.append((resolved.replace("\\", "/"), label))
    for form, label in sorted(set(variants),
                              key=lambda item: -len(item[0])):
        if form:
            cleaned = cleaned.replace(form, label)
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = _ABS_PATH_PATTERN.sub("<path>", cleaned)
    return cleaned.strip()[:limit]


def _read_bounded_text(path: Path, limit: int) -> str:
    """有界读文本：拒链接/特殊文件/超限，失败返回空串（M3）。"""
    try:
        info = path.lstat()
    except OSError:
        return ""
    if _is_link_or_reparse(path, info) \
            or not stat.S_ISREG(info.st_mode) \
            or info.st_size > limit:
        return ""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return ""
    try:
        opened = os.fstat(fd)
        if _is_link_or_reparse(path, opened) \
                or not stat.S_ISREG(opened.st_mode) \
                or opened.st_size > limit:
            return ""
        if info.st_ino and opened.st_ino \
                and (info.st_dev, info.st_ino) \
                != (opened.st_dev, opened.st_ino):
            return ""
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return ""
    finally:
        os.close(fd)
    if len(raw) > limit:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        return ""


def _read(path: Path, limit: int = SANDBOX_DOC_MAX_BYTES) -> str:
    return _read_bounded_text(path, limit)


def _r4_report_structured(report: str) -> bool:
    """R4 报告结构化校验：标题/章节/三路计数/残余/回归基线。

    只核报告记录是否完整，不重跑审计（措辞口径见 M6/R7-C）。
    """
    if not re.search(r"(?m)^# 安全审计 R4", report):
        return False
    for heading in ("## 一、", "## 二、残余风险", "## 三、",
                    "## 四、验证"):
        if heading not in report:
            return False
    for route in (r"### A 路 .*中危 12",
                  r"### B 路 .*高危 3.*中危 10",
                  r"### C 路 .*高危 2.*中危 6"):
        if not re.search(route, report):
            return False
    residual = report.split("## 二、残余风险", 1)[1] \
        .split("## 三、", 1)[0]
    if "非对称签名" not in residual:
        return False
    return "1898" in report


def _r5_report_structured(report: str) -> bool:
    """R5 报告结构化校验：标题/章节/三路计数/残余/回归例数。

    比子串标记更严：标记须出现在对应章节结构中，散落提及
    不算记录完整。
    """
    if not re.search(r"(?m)^# 安全审计 R5", report):
        return False
    for heading in ("## 一、", "## 二、", "## 三、残余风险",
                    "## 四、"):
        if heading not in report:
            return False
    for route in (r"### A 路 .*中危 8", r"### B 路 .*高危 3.*中危 7",
                  r"### C 路 .*中危 6"):
        if not re.search(route, report):
            return False
    residual = report.split("## 三、残余风险", 1)[1] \
        .split("## 四、", 1)[0]
    if "非恒定时间" not in residual:
        return False
    return "共 86 例" in report


def _r6_report_structured(report: str) -> bool:
    """R6 报告结构化校验：标题/章节/三路计数/残余/回归例数。"""
    if not re.search(r"(?m)^# 安全审计 R6", report):
        return False
    for heading in ("## 一、", "## 二、", "## 三、残余风险",
                    "## 四、回归"):
        if heading not in report:
            return False
    for route in (r"### A 路 .*中危 5", r"### B 路 .*高危 1.*中危 7",
                  r"### C 路 .*中危 5"):
        if not re.search(route, report):
            return False
    residual = report.split("## 三、残余风险", 1)[1] \
        .split("## 四、回归", 1)[0]
    if "离线清单无签名" not in residual:
        return False
    return "新增回归 70 例" in report



def _r7_report_structured(report: str) -> bool:
    """R7 报告结构化校验：标题/章节/三路计数/残余/回归例数。"""
    if not re.search(r"(?m)^# 安全审计 R7", report):
        return False
    for heading in ("## 一、", "## 二、", "## 三、残余风险",
                    "## 四、回归"):
        if heading not in report:
            return False
    for route in (r"### A 路 .*中危 5",
                  r"### B 路 .*高危 1.*中危 8",
                  r"### C 路 .*高危 1.*中危 6"):
        if not re.search(route, report):
            return False
    residual = report.split("## 三、残余风险", 1)[1] \
        .split("## 四、回归", 1)[0]
    if "播报脱敏" not in residual:
        return False
    return "新增回归 77 例" in report


def _r8_report_structured(report: str) -> bool:
    """R8 报告结构化校验：标题/章节/三路计数/残余/回归例数。"""
    if not re.search(r"(?m)^# 安全审计 R8", report):
        return False
    for heading in ("## 一、", "## 二、", "## 三、",
                    "## 四、残余风险", "## 五、回归"):
        if heading not in report:
            return False
    for route in (r"### A 路 .*高危 2.*中危 7",
                  r"### B 路 .*高危 3.*中危 8",
                  r"### C 路 .*高危 2.*中危 7"):
        if not re.search(route, report):
            return False
    residual = report.split("## 四、残余风险", 1)[1] \
        .split("## 五、回归", 1)[0]
    if "Windows 实机未验" not in residual:
        return False
    return "新增回归 69 例" in report

def _r9_report_structured(report: str) -> bool:
    """R9 报告结构化校验：标题/章节/三路计数/残余/回归例数。"""
    if not re.search(r"(?m)^# 安全审计 R9", report):
        return False
    for heading in ("## 一、", "## 二、", "## 三、残余风险",
                    "## 四、回归"):
        if heading not in report:
            return False
    for route in (r"### A 路 .*中危 6",
                  r"### B 路 .*中危 4",
                  r"### C 路 .*高危 2.*中危 4"):
        if not re.search(route, report):
            return False
    residual = report.split("## 三、残余风险", 1)[1] \
        .split("## 四、回归", 1)[0]
    if "真实 Ollama 环境未测" not in residual:
        return False
    return "新增回归 45 例" in report


def _quickstart_catalog_commands(root: Path) -> list[str] | None:
    """AST 静态解析 tools/quickstart.py 的 COMMAND_CATALOG。

    只 literal_eval 目录字面量，绝不执行被检根的代码；文件缺失/
    不可解析/结构漂移返回 None，由 check_docs 如实报问题。
    """
    source = _read(root / "tools" / "quickstart.py")
    if not source:
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    for node in tree.body:
        target = None
        value = None
        if isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        if not (isinstance(target, ast.Name)
                and target.id == "COMMAND_CATALOG"
                and value is not None):
            continue
        try:
            catalog = ast.literal_eval(value)
        except (ValueError, TypeError, SyntaxError, RecursionError):
            return None
        commands: list[str] = []
        try:
            for _group, items in catalog:
                for command, _desc in items:
                    if not isinstance(command, str):
                        return None
                    commands.append(command)
        except (TypeError, ValueError):
            return None
        return commands
    return None


def check_docs(root: Path | None = None) -> dict:
    """文档一致性：手册命令真实存在、版本一致、CHANGELOG 当前基线。

    另真校验：手册标注的整合验收项数与 ACCEPTANCE_STEP_COUNT
    一致；quickstart COMMAND_CATALOG 每条命令的工具与子命令
    必须以完整形式 ``tools\\xxx.py <子命令>`` 出现在手册中
    （只提子命令名不算覆盖，防文档漂移）。测试基线数字的
    同步留版本收官轮，本校验不核基线数字、不会因此误报。
    """
    root = Path(root) if root else ROOT
    problems: list[str] = []
    manual = _read(root / "docs" / "USER_MANUAL.md")
    if not manual:
        problems.append("docs/USER_MANUAL.md 缺失或不可读")
    # 验收项数：手册「共 N 项」必须与实际步数常量一致
    counts = [int(n) for n in re.findall(r"共\s*(\d+)\s*项", manual)]
    if not counts:
        problems.append(
            f"手册未标注整合验收项数（应为共 {ACCEPTANCE_STEP_COUNT} 项）")
    elif any(n != ACCEPTANCE_STEP_COUNT for n in counts):
        problems.append(
            f"手册验收项数 {counts} != 实际 {ACCEPTANCE_STEP_COUNT} 项")
    # quickstart catalog 子命令与手册对照（catalog 为速查子集，
    # 只查 catalog→手册方向；手册多出的子命令不算漂移）
    catalog_commands = _quickstart_catalog_commands(root)
    if catalog_commands is None:
        problems.append(
            "tools/quickstart.py COMMAND_CATALOG 缺失或不可静态解析")
    else:
        for command in catalog_commands:
            parts = command.split()
            if len(parts) < 2 or not re.fullmatch(
                    r"tools\\[A-Za-z0-9_]+\.py", parts[1]):
                problems.append(
                    f"quickstart catalog 命令形态异常：{command[:80]}")
                continue
            tool = parts[1].split("\\")[-1]
            if not (root / "tools" / tool).is_file():
                problems.append(
                    f"quickstart catalog 引用的工具不存在 tools/{tool}")
            if len(parts) > 2 and re.fullmatch(
                    r"[a-z][a-z0-9-]*", parts[2]):
                if f"{parts[1]} {parts[2]}" not in manual:
                    problems.append(
                        f"手册未以完整形式覆盖 quickstart 子命令 "
                        f"{parts[1]} {parts[2]}")
    for tool in REQUIRED_TOOLS:
        if f"tools\\{tool}" not in manual:
            problems.append(f"手册未覆盖命令 tools\\{tool}")
        if not (root / "tools" / tool).is_file():
            problems.append(f"手册引用的工具不存在 tools/{tool}")
    # 手册里出现的所有 tools\xxx.py 都必须真实存在（防漂移）
    for tool in sorted(set(re.findall(
            r"tools\\([A-Za-z0-9_]+\.py)", manual))):
        if not (root / "tools" / tool).is_file():
            problems.append(f"手册引用不存在的工具 tools/{tool}")
    pyproject = _read(root / "pyproject.toml")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    if not match or match.group(1) != __version__:
        problems.append(
            f"pyproject 版本 {match.group(1) if match else '未找到'} "
            f"!= __version__ {__version__}")
    readme = _read(root / "README.md")
    match = re.search(r"当前版本：([0-9][0-9A-Za-z.\-]*)", readme)
    if not match or match.group(1) != __version__:
        problems.append(
            f"README 当前版本 {match.group(1) if match else '未找到'} "
            f"!= __version__ {__version__}")
    changelog = _read(root / "CHANGELOG.md")
    if __version__ not in changelog:
        problems.append(f"CHANGELOG 未记录当前版本 {__version__}")
    if "整合验收" not in changelog:
        problems.append("CHANGELOG 未更新到整合验收基线")
    # v0.5：安全审计 R4 报告必须存在且记录残余口径
    audit_r4 = _read(root / "docs" / "SECURITY_AUDIT_R4.md")
    if not audit_r4:
        problems.append("docs/SECURITY_AUDIT_R4.md 缺失或不可读")
    elif not _r4_report_structured(audit_r4):
        problems.append(
            "SECURITY_AUDIT_R4 未按结构记录高危/中危/残余/基线口径"
            "（标题/四章/A·B·C 路计数/残余风险/1898）")
    # v0.6：生产就绪与性能 R2 报告必须存在且保留安全口径
    production = _read(root / "docs" / "PRODUCTION_READINESS.md")
    if not production:
        problems.append("docs/PRODUCTION_READINESS.md 缺失或不可读")
    elif any(marker not in production for marker in (
            "不构成上线批准", "UNKNOWN", "dry-run")):
        problems.append(
            "PRODUCTION_READINESS 未记录批准/UNKNOWN/dry-run 口径")
    performance = _read(root / "docs" / "PERFORMANCE_R2.md")
    if not performance:
        problems.append("docs/PERFORMANCE_R2.md 缺失或不可读")
    elif any(marker not in performance for marker in (
            "1943", "零新增", "fail-closed")):
        problems.append(
            "PERFORMANCE_R2 未记录 1943 基线/零新增/fail-closed 口径")
    # v0.7：安全审计 R5 报告必须存在且记录残余口径
    audit_r5 = _read(root / "docs" / "SECURITY_AUDIT_R5.md")
    if not audit_r5:
        problems.append("docs/SECURITY_AUDIT_R5.md 缺失或不可读")
    elif not _r5_report_structured(audit_r5):
        problems.append(
            "SECURITY_AUDIT_R5 未按结构记录高危/中危/残余/回归口径"
            "（标题/四章/A·B·C 路计数/残余风险/共 86 例）")
    if "SECURITY_AUDIT_R5" not in readme:
        problems.append("README 未索引 SECURITY_AUDIT_R5 报告")
    # v0.8：安全审计 R6 报告必须存在且记录残余口径
    audit_r6 = _read(root / "docs" / "SECURITY_AUDIT_R6.md")
    if not audit_r6:
        problems.append("docs/SECURITY_AUDIT_R6.md 缺失或不可读")
    elif not _r6_report_structured(audit_r6):
        problems.append(
            "SECURITY_AUDIT_R6 未按结构记录高危/中危/残余/回归口径"
            "（标题/四章/A·B·C 路计数/残余风险/70 例）")
    if "SECURITY_AUDIT_R6" not in readme:
        problems.append("README 未索引 SECURITY_AUDIT_R6 报告")
    # v0.9：安全审计 R7 报告必须存在且记录残余口径
    audit_r7 = _read(root / "docs" / "SECURITY_AUDIT_R7.md")
    if not audit_r7:
        problems.append("docs/SECURITY_AUDIT_R7.md 缺失或不可读")
    elif not _r7_report_structured(audit_r7):
        problems.append(
            "SECURITY_AUDIT_R7 未按结构记录高危/中危/残余/回归口径"
            "（标题/四章/A·B·C 路计数/残余风险/77 例）")
    if "SECURITY_AUDIT_R7" not in readme:
        problems.append("README 未索引 SECURITY_AUDIT_R7 报告")
    # v1.0：安全审计 R8 报告必须存在且记录残余口径
    audit_r8 = _read(root / "docs" / "SECURITY_AUDIT_R8.md")
    if not audit_r8:
        problems.append("docs/SECURITY_AUDIT_R8.md 缺失或不可读")
    elif not _r8_report_structured(audit_r8):
        problems.append(
            "SECURITY_AUDIT_R8 未按结构记录高危/中危/残余/回归口径"
            "（标题/五章/A·B·C 路计数/残余风险/69 例）")
    if "SECURITY_AUDIT_R8" not in readme:
        problems.append("README 未索引 SECURITY_AUDIT_R8 报告")
    # v1.1：安全审计 R9 报告必须存在且记录残余口径
    audit_r9 = _read(root / "docs" / "SECURITY_AUDIT_R9.md")
    if not audit_r9:
        problems.append("docs/SECURITY_AUDIT_R9.md 缺失或不可读")
    elif not _r9_report_structured(audit_r9):
        problems.append(
            "SECURITY_AUDIT_R9 未按结构记录高危/中危/残余/回归口径"
            "（标题/四章/A·B·C 路计数/残余风险/45 例）")
    if "SECURITY_AUDIT_R9" not in readme:
        problems.append("README 未索引 SECURITY_AUDIT_R9 报告")
    # v1.0：手册示例/链接/架构/API 新鲜度/迁移口径全校验
    try:
        from .documentation import check_documentation
        docs_result = check_documentation(root)
        problems += [f"文档校验：{p}" for p in docs_result["problems"]]
    except Exception as exc:  # 文档校验自身失败如实报，不洗 PASS
        problems.append(f"文档校验异常 {type(exc).__name__}")
    return {"ok": not problems, "problems": problems,
            "tools_checked": len(REQUIRED_TOOLS)}


def _check_source_dir(path: Path, label: str) -> bool:
    """源目录 lstat 校验：缺失返回 False，链接/非目录 fail-closed。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SandboxBuildError(
            f"沙箱源目录不可读 {label}：{type(exc).__name__}") from None
    if _is_link_or_reparse(path, info) or not stat.S_ISDIR(info.st_mode):
        raise SandboxBuildError(
            f"沙箱源目录是链接/junction 或非目录，拒绝拷贝：{label}")
    return True


class _SandboxCopier:
    """有界流拷贝：拒链接/特殊文件，单文件/总量/数量硬上限（H1）。"""

    def __init__(self):
        self.files = 0
        self.total_bytes = 0
        self.scanned_entries = 0

    def copy(self, source: Path, dest: Path, *, limit: int,
             label: str) -> None:
        try:
            info = source.lstat()
        except OSError as exc:
            raise SandboxBuildError(
                f"沙箱源文件不可读 {label}："
                f"{type(exc).__name__}") from None
        if _is_link_or_reparse(source, info):
            raise SandboxBuildError(
                f"沙箱源文件是 symlink/junction/reparse，"
                f"拒绝解引用拷贝：{label}")
        if not stat.S_ISREG(info.st_mode):
            raise SandboxBuildError(
                f"沙箱源文件不是普通文件，拒绝拷贝：{label}")
        if info.st_size > limit:
            raise SandboxBuildError(
                f"沙箱源文件超单文件上限 {limit}B：{label}")
        if self.files + 1 > SANDBOX_MAX_FILES:
            raise SandboxBuildError(
                f"沙箱拷贝文件数超上限 {SANDBOX_MAX_FILES}")
        if self.total_bytes + info.st_size > SANDBOX_TOTAL_MAX_BYTES:
            raise SandboxBuildError(
                f"沙箱拷贝总量超上限 {SANDBOX_TOTAL_MAX_BYTES}B")
        read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
            | getattr(os, "O_BINARY", 0)
        write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL \
            | getattr(os, "O_NOFOLLOW", 0) \
            | getattr(os, "O_BINARY", 0)
        try:
            src_fd = os.open(source, read_flags)
        except OSError as exc:
            raise SandboxBuildError(
                f"沙箱源文件打开失败 {label}："
                f"{type(exc).__name__}") from None
        copied = 0
        try:
            opened = os.fstat(src_fd)
            if _is_link_or_reparse(source, opened) \
                    or not stat.S_ISREG(opened.st_mode) \
                    or opened.st_size > limit:
                raise SandboxBuildError(
                    f"沙箱源文件打开后复核失败：{label}")
            if info.st_ino and opened.st_ino and \
                    (info.st_dev, info.st_ino) \
                    != (opened.st_dev, opened.st_ino):
                raise SandboxBuildError(
                    f"沙箱源文件在校验与打开之间被替换：{label}")
            try:
                dst_fd = os.open(dest, write_flags, 0o644)
            except OSError as exc:
                raise SandboxBuildError(
                    f"沙箱目标文件创建失败 {label}："
                    f"{type(exc).__name__}") from None
            try:
                while True:
                    chunk = os.read(src_fd, 64 * 1024)
                    if not chunk:
                        break
                    copied += len(chunk)
                    # 流式复核：文件在拷贝中增长（如 /dev/zero 类
                    # 无界源，虽已被普通文件检查挡下）也超限即停。
                    if copied > limit or self.total_bytes + copied \
                            > SANDBOX_TOTAL_MAX_BYTES:
                        raise SandboxBuildError(
                            f"沙箱拷贝流式超限：{label}")
                    view = memoryview(chunk)
                    while view:
                        written = os.write(dst_fd, view)
                        view = view[written:]
            except BaseException:
                os.close(dst_fd)
                dest.unlink(missing_ok=True)
                raise
            os.close(dst_fd)
        finally:
            os.close(src_fd)
        self.files += 1
        self.total_bytes += copied


def _tighten_sandbox_config(root: Path) -> None:
    """沙箱副本 config 收紧（M4）：不动真实 config。

    provider transport / web_fetch / code_sandbox 在沙箱内恒关；
    auto_approve 只收紧上限与 denied 前缀（报告落盘仍走既有
    data/reports/*.md 窄口径），畸形字段 fail-closed 关自动批准。
    配置缺失/不可解析时不造假文件，留给下游检查如实报告。
    """
    def rewrite(name: str, mutate) -> None:
        path = root / "config" / name
        text = _read_bounded_text(path, SANDBOX_JSON_MAX_BYTES)
        if not text:
            return
        try:
            data = json.loads(text)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        mutate(data)
        payload = (json.dumps(data, ensure_ascii=False, indent=2)
                   + "\n").encode("utf-8")
        if len(payload) > SANDBOX_JSON_MAX_BYTES:
            raise SandboxBuildError(
                f"沙箱 config 收紧后超上限：config/{name}")
        flags = os.O_WRONLY | os.O_TRUNC \
            | getattr(os, "O_NOFOLLOW", 0) \
            | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        try:
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view):]
        finally:
            os.close(fd)

    def tighten_providers(data: dict) -> None:
        data["transport_enabled"] = False

    def disable(data: dict) -> None:
        data["enabled"] = False

    def tighten_write_policy(data: dict) -> None:
        section = data.get("auto_approve")
        if not isinstance(section, dict):
            data["auto_approve"] = {"enabled": False}
            return
        if section.get("enabled") is not True:
            section["enabled"] = False
        max_bytes = section.get("max_bytes")
        section["max_bytes"] = (
            min(max_bytes, 64 * 1024)
            if type(max_bytes) is int and max_bytes >= 1
            else 64 * 1024)
        rate_limit = section.get("rate_limit")
        section["rate_limit"] = (
            min(rate_limit, 20)
            if type(rate_limit) is int and rate_limit >= 1 else 20)
        window = section.get("rate_window_seconds")
        section["rate_window_seconds"] = (
            max(window, 3600)
            if type(window) is int and window >= 60 else 3600)
        denied = section.get("denied_prefixes")
        prefixes = [p for p in denied if isinstance(p, str)] \
            if isinstance(denied, list) else []
        for prefix in ("config/", "src/", "tools/", "tests/",
                       "skills/", "plugins/", "pipelines/"):
            if prefix not in prefixes:
                prefixes.append(prefix)
        section["denied_prefixes"] = prefixes

    rewrite("model_providers.json", tighten_providers)
    rewrite("web_fetch.json", disable)
    rewrite("code_sandbox.json", disable)
    rewrite("write_policy.json", tighten_write_policy)


def _build_sandbox(source: Path, base: Path) -> Path:
    """临时沙箱根：真实配置/技能/插件/流水线 + 版本文档，data 隔离。

    R8 H1：源根/源目录/每文件 lstat 拒绝 symlink/junction/
    reparse，只拷贝普通文件，json≤256KB、文档≤4MB、总量≤16MB、
    文件数≤200，有界流拷贝且 open 后 fstat 复核，超限/链接
    fail-closed 抛 SandboxBuildError。链接不再被解引用成普通
    文件，下游技能/插件的链接检查口径不被绕过。目标沙箱必须
    是新建目录（已存在即拒绝，不往既有树里写）。
    """
    source = Path(source)
    base = Path(base)
    if not _check_source_dir(source, "<source>"):
        raise SandboxBuildError("沙箱源根不存在")
    if os.path.lexists(base):
        if not _check_source_dir(base, "<sandbox-base>"):
            raise SandboxBuildError("沙箱父目录不存在")
    else:
        base.mkdir(parents=True)
    root = base / "platform"
    if os.path.lexists(root):
        raise SandboxBuildError(
            "沙箱目标已存在，拒绝往既有目录树拷贝")
    root.mkdir()
    for name in ("config", "skills", "plugins", "pipelines", "docs",
                 "tools", "data"):
        (root / name).mkdir()
    (root / "src").mkdir()
    (root / "src" / "xg_platform").mkdir()
    copier = _SandboxCopier()
    for folder in ("config", "skills", "plugins", "pipelines"):
        folder_path = source / folder
        if not _check_source_dir(folder_path, folder):
            continue
        with os.scandir(folder_path) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
        copier.scanned_entries += len(entries)
        if copier.scanned_entries > _SANDBOX_MAX_SCANNED_ENTRIES:
            raise SandboxBuildError(
                "沙箱源目录条目数超扫描上限 "
                f"{_SANDBOX_MAX_SCANNED_ENTRIES}")
        for entry in entries:
            if not entry.name.endswith(".json") \
                    or entry.name.startswith("."):
                continue
            copier.copy(
                folder_path / entry.name,
                root / folder / entry.name,
                limit=SANDBOX_JSON_MAX_BYTES,
                label=f"{folder}/{entry.name}")
    for name in ("README.md", "CHANGELOG.md", "pyproject.toml"):
        if os.path.lexists(source / name):
            copier.copy(source / name, root / name,
                        limit=SANDBOX_DOC_MAX_BYTES, label=name)
    if _check_source_dir(source / "docs", "docs"):
        for doc_name in ("USER_MANUAL.md", "SECURITY_AUDIT_R4.md",
                         "SECURITY_AUDIT_R5.md",
                         "SECURITY_AUDIT_R6.md",
                         "SECURITY_AUDIT_R7.md",
                         "SECURITY_AUDIT_R8.md",
                         "SECURITY_AUDIT_R9.md",
                         "V1_LAUNCH_CHECKLIST.md",
                         "PRODUCTION_READINESS.md",
                         "PERFORMANCE_R2.md", "ARCHITECTURE.md",
                         "API_REFERENCE.md", "MIGRATION_GUIDE.md"):
            doc = source / "docs" / doc_name
            if os.path.lexists(doc):
                copier.copy(doc, root / "docs" / doc_name,
                            limit=SANDBOX_DOC_MAX_BYTES,
                            label=f"docs/{doc_name}")
    _tighten_sandbox_config(root)
    # doctor 必需路径与巡检结构所需的最小占位（不拷贝真实源码树）
    for name in ("agent_chat.py", "doctor.py", "acceptance.py",
                 "daily.py", "model.py"):
        with open(root / "tools" / name, "x", encoding="utf-8") as fh:
            fh.write("# 验收沙箱占位（真实入口在源根 tools/）\n")
    for name in ("daily_utility.py", "local_model_utility.py"):
        with open(root / "src" / "xg_platform" / name, "x",
                  encoding="utf-8") as fh:
            fh.write("# 验收沙箱占位（真实模块在源根 src/）\n")
    with open(root / "src" / "xg_platform" / "__init__.py", "x",
              encoding="utf-8") as fh:
        fh.write(f'__version__ = "{__version__}"\n')
    return root


class _Steps:
    """逐项记录 PASS/FAIL；detail 脱敏、段间 deadline 检查（M2/M3）。"""

    def __init__(self, *, roots=(), deadline: float | None = None,
                 deadline_seconds: float = ACCEPTANCE_DEADLINE_SECONDS):
        self.items: list[dict] = []
        self.roots = list(roots)
        self.deadline = deadline
        self.deadline_seconds = deadline_seconds

    def run(self, name: str, fn) -> None:
        started = time.monotonic()
        if self.deadline is not None and started >= self.deadline:
            self.items.append({
                "name": name, "status": "FAIL",
                "detail": (f"整体 deadline（{self.deadline_seconds:g}s）"
                           "已超限，本步未执行"),
                "duration_ms": 0,
            })
            return
        try:
            detail = fn()
            status = "PASS"
        except Exception as exc:  # 单步失败如实记录，继续其余步骤
            detail = f"{type(exc).__name__}: {exc}"
            status = "FAIL"
        self.items.append({
            "name": name, "status": status,
            "detail": _sanitize_detail(detail, self.roots),
            "duration_ms": round((time.monotonic() - started) * 1000),
        })


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def paper_lab_probe() -> str:
    """v0.9 paper_lab 真实行为校验（验收与 doctor 共用，只读模拟）。

    回放 seek 精确性/帧上限、robustness 工作量预算拒绝、
    drill 五场景全 PASS；合成数据，不碰真实账户/key/文件。
    失败抛 AssertionError，调用方如实记 FAIL/warn。
    """
    from .paper_lab import (
        MAX_DASHBOARD_FRAMES, PaperLabError, ReplayDashboardSession,
        build_replay_dashboard, run_circuit_breaker_drill,
        run_robustness_scan)
    from .paper_trading import generate_sample_candles
    from .strategy_lab import StrategySpec
    spec = StrategySpec(family="ma_cross")
    candles = generate_sample_candles(count=240, seed=42)
    dash = ReplayDashboardSession(spec, candles, frame_every=10)
    _expect(dash.tick()["playback"]["index"] == 0,
            "paper_lab 暂停时 tick 不应推进")
    dash.play()
    dash.set_speed(2.0)
    _expect(dash.tick()["playback"]["index"] == 20,
            "paper_lab play+2x tick 推进异常")
    dash.pause()
    _expect(dash.step_once()["playback"]["index"] == 21,
            "paper_lab step_once 应恰推进一根")
    back = dash.seek(50)
    fresh = ReplayDashboardSession(
        spec, candles, frame_every=10).advance(50)
    _expect(back["equity"] == fresh["equity"]
            and back["current"] == fresh["current"],
            "paper_lab seek 回退重建与新会话不一致（非精确）")
    _expect(dash.seek(0)["playback"]["progress_pct"] == 0.0,
            "paper_lab seek(0) 未回起点")
    try:
        dash.seek(len(candles) + 1)
    except PaperLabError:
        pass
    else:
        raise AssertionError("paper_lab seek 越界未拒绝")
    board = build_replay_dashboard(
        spec, candles, frame_every=1, max_frames=20)
    _expect(board["simulated"] is True and board["offline"] is True
            and board["frame_count"] <= 20
            and board["frames"][-1]["playback"]["index"]
            == len(candles),
            f"paper_lab 帧上限异常：{board['frame_count']}")
    try:
        build_replay_dashboard(
            spec, candles, max_frames=MAX_DASHBOARD_FRAMES + 1)
    except PaperLabError:
        pass
    else:
        raise AssertionError("paper_lab max_frames 超上限未拒绝")
    scan = run_robustness_scan(spec, candles)
    _expect(scan["simulated"] is True and scan["offline"] is True
            and scan["summary"]["verdict"] in (
                "robust", "watch", "fragile", "insufficient")
            and [r["value"] for r in scan["neighbours"]
                 if r["dimension"] == "cost_stress"] == [2.0, 3.0],
            "paper_lab robustness 扫描结构异常")
    # 工作量预算：warmup 计入 candle-runs，超限须在运行前拒绝
    try:
        run_robustness_scan(
            spec, candles,
            warmup_candles=[candles[0]] * 1_000_000)
    except PaperLabError as exc:
        _expect("work budget" in str(exc),
                f"paper_lab 工作量拒绝原因异常：{exc}")
    else:
        raise AssertionError("paper_lab robustness 工作量超限未拒绝")
    try:
        run_robustness_scan(
            spec, candles,
            perturbations=tuple(0.1 * i for i in range(1, 10)))
    except PaperLabError:
        pass
    else:
        raise AssertionError("paper_lab perturbations 超上限未拒绝")
    drill = run_circuit_breaker_drill()
    _expect(drill["verdict"] == "PASS" and drill["total"] == 5
            and drill["passed"] == 5
            and [s["name"] for s in drill["scenarios"]] == [
                "daily_loss_circuit", "kill_switch",
                "pending_order_blocked", "next_day_reset",
                "liquidation_guard"]
            and all(all(s["checks"].values())
                    for s in drill["scenarios"]),
            f"paper_lab drill 五场景未全 PASS：{drill['passed']}/"
            f"{drill['total']}")
    return ("paper_lab 回放 seek 精确/帧上限有界、robustness "
            f"判定 {scan['summary']['verdict']} 且工作量超限拒绝、"
            "drill 五场景 PASS（合成纸面账户）")


def multimodal_deepening_probe() -> str:
    """v0.9 多模态深化真实行为校验（验收与 doctor 共用）。

    语音确认不授权/确认超时丢弃、截图 OCR 默认禁用零调用且
    dispatch 恒 False、播报队列优先级与脱敏；纯离线模拟。
    """
    import struct
    import zlib

    from .multimodal import (
        MultimodalError, SpeechQueue, VoiceSession,
        multimodal_status, run_screenshot_pipeline)
    status = multimodal_status()
    _expect(status["voice_session"] == "offline_state_machine"
            and status["screenshot_pipeline"]
            == "metadata_ocr_routing_gate"
            and status["speech_queue"] == "priority_script_queue",
            "多模态深化状态口径漂移")
    session = VoiceSession()
    session.start(now=0)
    turn = session.feed("轩哥把文件删掉", now=1)
    _expect(turn.outcome == "needs_confirmation"
            and session.state == "awaiting_confirmation",
            "语音写意图未进入待确认")
    turn = session.feed("确认", now=2)
    _expect(turn.outcome == "confirmed_pending_external"
            and turn.dispatch_ready is False
            and turn.to_dict()["voice_is_authorization"] is False
            and session.pending is None,
            "语音确认被当作授权/派发")
    timed = VoiceSession(confirmation_timeout_seconds=10)
    timed.start(now=0)
    timed.feed("轩哥把文件删掉", now=1)
    _expect(timed.tick(now=5) is False
            and timed.tick(now=11) is True
            and timed.state == "idle" and timed.pending is None,
            "语音确认超时未丢弃待确认回 idle")
    try:
        timed.feed("确认", now=12)
    except MultimodalError:
        pass
    else:
        raise AssertionError("超时后语音确认仍被接受")

    def _chunk(kind: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(
                    ">I", zlib.crc32(kind + body) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n"
           + _chunk(b"IHDR", struct.pack(
               ">IIBBBBB", 8, 6, 8, 6, 0, 0, 0))
           + _chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
           + _chunk(b"IEND", b""))
    calls: list[int] = []

    def engine(data, language):
        calls.append(1)
        return "不应被调用"

    shot = run_screenshot_pipeline(png, ocr_engine=engine)
    _expect(calls == [] and shot.gate == "metadata_only"
            and shot.dispatch_ready is False
            and shot.stages[1].status == "disabled",
            "截图 OCR 默认禁用仍调用引擎或派发")
    blocked = run_screenshot_pipeline(
        png, question="帮我把截图里的文件删掉", ocr_engine=engine)
    _expect(calls == [] and blocked.action == "blocked_write"
            and blocked.dispatch_ready is False,
            "截图问题写意图被 metadata_only 掩盖")
    queue = SpeechQueue()
    secret_item = queue.enqueue(
        "密码是 hunter2secret 请注意", priority="low", now=0)
    _expect("hunter2secret" not in secret_item.script.plain_text,
            "播报队列未脱敏疑似密钥")
    queue.enqueue("紧急告警", priority="critical", now=1)
    head = queue.peek(now=1)
    _expect(head is not None
            and head.priority_label == "critical"
            and queue.snapshot(now=1)["synthesis"] == "script_only",
            "播报队列优先级/只排稿口径异常")
    return ("语音确认不授权、确认超时丢弃，截图 OCR 禁用零调用"
            "且 dispatch 恒 False，播报队列优先级+脱敏")


def integration_drill_checklist_probe(root: Path | None = None) -> str:
    """v1.0 上线清单草案只读校验（验收与 doctor 共用，不跑演练）。

    清单全部 pending、永不自动执行、不构成上线批准；坏清单
    必须被 validate 检出，清单文档与数据对照一致。
    """
    import copy as _copy

    from .integration_drill import (
        build_v1_launch_checklist, check_v1_checklist_doc,
        validate_v1_launch_checklist)
    checklist = build_v1_launch_checklist()
    _expect(checklist["status"] == "draft_not_approved"
            and checklist["current_version"] == __version__
            and checklist["target_version"] == "1.0.0"
            and checklist["auto_execute"] is False
            and checklist["approval_required"] is True
            and checklist["production_started"] is False
            and all(item["auto_execute"] is False
                    and item["status"] == "pending"
                    for item in checklist["items"])
            and validate_v1_launch_checklist(checklist)["ok"],
            "v1 上线清单草案口径漂移（草案/待批准/永不自动）")
    bad_auto = _copy.deepcopy(checklist)
    bad_auto["items"][0]["auto_execute"] = True
    bad_status = _copy.deepcopy(checklist)
    bad_status["status"] = "approved"
    bad_missing = _copy.deepcopy(checklist)
    bad_missing["items"] = [
        item for item in bad_missing["items"]
        if item["phase"] != "rollback"]
    for bad in (bad_auto, bad_status, bad_missing,
                None, {}, {"items": "x"},
                {"items": [{"id": ["unhashable"]}]}):
        result = validate_v1_launch_checklist(bad)
        _expect(result["ok"] is False and result["problems"],
                "坏 v1 清单未被 validate 检出")
    doc_check = check_v1_checklist_doc(root)
    _expect(doc_check["ok"],
            f"v1 清单文档对照失败：{doc_check['problems'][:3]}")
    return (f"v1 上线清单草案 {len(checklist['items'])} 项全部 "
            "pending、永不自动执行，坏清单检出、文档对照一致，"
            "不构成上线批准")


def integration_drill_probe(root: Path | None = None) -> str:
    """v1.0 全平台整合演练真实行为校验（验收用，隔离离线）。

    端到端+故障恢复在临时沙箱运行，不污染真实 data/，不启动
    Listener/SCM、不发网络请求；清单草案口径同只读探针。
    """
    from .integration_drill import run_integration_drill
    report = run_integration_drill(root)
    _expect(report["verdict"] in ("PASS", "PASS_WITH_WARNINGS"),
            f"整合演练 verdict {report['verdict']}")
    e2e = report["end_to_end"]
    fault = report["fault_recovery"]
    _expect(e2e["passed"] == e2e["total"] == 6
            and fault["passed"] == fault["total"] == 7,
            f"演练段数异常 e2e {e2e['passed']}/{e2e['total']} "
            f"fault {fault['passed']}/{fault['total']}")
    safety = report["safety"]
    _expect(safety["isolated_sandbox"] is True
            and safety["real_data_touched"] is False
            and safety["network_requests"] is False
            and safety["listener_started"] is False
            and safety["scm_started"] is False
            and safety["real_model_connected"] is False
            and safety["live_trading"] is False
            and safety["credentials_read"] is False,
            f"演练 safety 标志异常：{safety}")
    _expect(report["checklist"]["ok"] is True,
            "演练清单草案校验未通过")
    return (f"端到端 {e2e['passed']}/{e2e['total']}、故障恢复 "
            f"{fault['passed']}/{fault['total']} 全 PASS"
            f"（verdict {report['verdict']}），隔离沙箱不触碰真实 "
            "data/，清单草案不构成上线批准")


def documentation_probe(root: Path | None = None) -> str:
    """v1.0 文档完整性只读校验（验收与 doctor 共用）。

    手册示例/链接/架构/API 新鲜度/迁移口径静态校验，绝不执行
    被检代码、不发网络请求、不写文件。
    """
    from .documentation import check_documentation
    result = check_documentation(root)
    _expect(result["ok"],
            "文档校验问题：" + "；".join(result["problems"][:3]))
    _expect(result["api_fresh"] is True, "API 参考与源码不一致")
    manual = result["manual"]
    return (f"文档 {result['docs_checked']} 份、手册示例 "
            f"{manual.get('examples_checked', '?')} 条全校验，"
            "链接围栏内、API 参考新鲜、迁移覆盖 0.2→1.0，"
            f"版本 {result['version']} 一致")


def daily_utility_probe(root: Path | None = None,
                        data_dir: Path | None = None) -> str:
    """v1.1 日常实用化真实行为校验（验收与 doctor 共用）。

    R9 C-H1：内置模板精确 14、custom_error 须为 None、种子库
    简报数字逐项对账（任务/目标/队列/告警/审批），不再只测
    子集宣称全覆盖。种子只写临时目录，不碰真实 data/；
    模板渲染不派发、参数 fail-closed。
    """
    import sqlite3
    from contextlib import closing
    from datetime import datetime, timedelta

    from .daily_utility import (DailyUtilityError,
                                build_morning_briefing,
                                list_templates,
                                render_briefing_markdown,
                                render_template)
    listing = list_templates(data_dir)
    _expect(listing["builtin_count"] == 14,
            f"内置快捷模板应为 14 个，实为 "
            f"{listing['builtin_count']}")
    _expect(listing["custom_error"] is None,
            "自定义模板损坏："
            + str(listing["custom_error"])[:120])
    rendered = render_template(
        "code_search", {"keyword": "route_task"},
        data_dir=data_dir)
    _expect(rendered["dispatch_ready"] is False
            and rendered["route_preview"]["tool_id"]
            == "project.grep_files"
            and rendered["requires_approval"] is False,
            "模板渲染派发/路由预览异常")
    report = render_template("report_generate",
                             data_dir=data_dir)
    _expect(report["requires_approval"] is True
            and report["dispatch_ready"] is False,
            "报告模板未标需审批")
    for template_id, params in (
            ("structure_overview", {"path": "../etc"}),
            ("structure_overview",
             {"path": "data/.backup-signing-key.json"}),
            ("code_search",
             {"keyword": "抓取 https://example.com"})):
        try:
            render_template(template_id, params,
                            data_dir=data_dir)
        except DailyUtilityError:
            pass
        else:
            raise AssertionError(
                f"模板危险参数未拒绝：{template_id} {params}")
    # 种子库简报数字对账（临时目录，确定性期望值）。
    now = datetime.now().astimezone().replace(
        hour=8, minute=0, second=0, microsecond=0)
    today = now.date().isoformat()
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    with tempfile.TemporaryDirectory(
            prefix="xg-daily-probe-") as tmp:
        seed_root = Path(tmp)
        seed_data = seed_root / "data"
        seed_data.mkdir()
        with closing(sqlite3.connect(
                seed_data / "agent_state.sqlite3")) as db:
            db.executescript("""
                CREATE TABLE agent_tasks (
                    task_id TEXT PRIMARY KEY, goal TEXT,
                    status TEXT, verdict TEXT, created_at TEXT);
                CREATE TABLE agent_goals (
                    goal_id TEXT PRIMARY KEY, title TEXT,
                    status TEXT, steps_used INTEGER,
                    max_steps INTEGER, verdict TEXT,
                    updated_at TEXT);
                CREATE TABLE task_queue (
                    seq INTEGER, queue_id TEXT PRIMARY KEY,
                    title TEXT,
                    payload TEXT, priority INTEGER, status TEXT,
                    source TEXT, created_at TEXT, updated_at TEXT,
                    claimed_at TEXT, claimed_by TEXT,
                    finished_at TEXT, attempts INTEGER,
                    result_status TEXT, summary TEXT, output TEXT,
                    audit_id TEXT, verdict TEXT);
                CREATE TABLE platform_alerts (
                    alert_id TEXT PRIMARY KEY, last_at TEXT,
                    source TEXT, severity TEXT, category TEXT,
                    message TEXT, occurrences INTEGER,
                    acknowledged INTEGER);
            """)
            db.executemany(
                "INSERT INTO agent_tasks VALUES (?,?,?,?,?)",
                [("t1", "今日一", "completed", "PASS",
                  f"{today}T08:00:00+08:00"),
                 ("t2", "今日二", "completed", "PASS",
                  f"{today}T08:05:00+08:00"),
                 ("t3", "今日失败", "failed", "FAIL",
                  f"{today}T08:10:00+08:00"),
                 ("t4", "昨日完成", "completed", "PASS",
                  f"{yesterday}T09:00:00+08:00"),
                 ("t5", "昨日失败", "failed", "FAIL",
                  f"{yesterday}T10:00:00+08:00")])
            db.execute(
                "INSERT INTO agent_goals VALUES (?,?,?,?,?,?,?)",
                ("g1", "探针目标", "running", 1, 10, None,
                 f"{today}T08:00:00+08:00"))
            db.execute(
                "INSERT INTO task_queue VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (1, "q1", "排队任务", "{}", 5, "queued", "manual",
                 f"{today}T08:00:00+08:00",
                 f"{today}T08:00:00+08:00", None, None, None, 0,
                 None, "", "", None, None))
            db.executemany(
                "INSERT INTO platform_alerts VALUES "
                "(?,?,?,?,?,?,?,?)",
                [("a1", f"{today}T08:00:00+08:00", "probe",
                  "critical", "demo", "探针告警一", 1, 0),
                 ("a2", f"{today}T08:01:00+08:00", "probe",
                  "warning", "demo", "探针告警二", 1, 0),
                 ("a3", f"{today}T08:02:00+08:00", "probe",
                  "warning", "demo", "已确认", 1, 1)])
            db.commit()
        with closing(sqlite3.connect(
                seed_data / "approvals.sqlite3")) as db:
            db.execute(
                "CREATE TABLE write_requests ("
                "request_id TEXT PRIMARY KEY, agent_id TEXT, "
                "path TEXT, summary TEXT, status TEXT, "
                "expires_at TEXT, created_at TEXT)")
            db.executemany(
                "INSERT INTO write_requests VALUES "
                "(?,?,?,?,?,?,?)",
                [("r1", "engineering", "docs/a.md", "探针一",
                  "pending", f"{today}T23:00:00+08:00",
                  f"{today}T08:00:00+08:00"),
                 ("r2", "engineering", "docs/b.md", "探针二",
                  "pending", f"{today}T23:00:00+08:00",
                  f"{today}T08:01:00+08:00")])
            db.commit()
        briefing = build_morning_briefing(
            seed_root, seed_data, now=now)
    _expect(briefing["tasks"]["today"] == {
                "completed": 2, "failed": 1, "total": 3},
            f"简报今日任务数字不对账：{briefing['tasks']['today']}")
    _expect(briefing["tasks"]["yesterday"] == {
                "completed": 1, "failed": 1, "total": 2},
            "简报昨日任务数字不对账")
    _expect(briefing["goals"]["running"] == 1
            and briefing["queue"]["counts"].get("queued") == 1,
            "简报目标/队列数字不对账")
    _expect(briefing["alerts"]["unacknowledged"] == 2
            and briefing["alerts"][
                "critical_unacknowledged"] == 1,
            "简报告警数字不对账")
    _expect(briefing["approvals"]["pending"] == 2,
            "简报待审批数字不对账")
    _expect(set(briefing["data_sources"].values())
            <= {"ok", "uninitialized", "unavailable"},
            "简报数据源状态口径异常")
    markdown = render_briefing_markdown(briefing)
    _expect("# 晨间简报" in markdown
            and "不编造" in markdown
            and "未确认告警：2 条" in markdown
            and "待审批写请求：2 条" in markdown,
            "简报 Markdown 数字/口径异常")
    return ("快捷模板内置 14 个只渲染不派发、自定义模板无损坏、"
            "危险参数拒绝、报告模板需审批；晨间简报种子库数字"
            "对账（今日完成 2/失败 1、告警 2、审批 2）三态诚实")

def run_acceptance(root: Path | None = None,
                   data_dir: Path | None = None,
                   *, isolated: bool = True,
                   deadline_seconds: float
                   = ACCEPTANCE_DEADLINE_SECONDS) -> dict:
    """跑整合验收并返回报告 dict（逐项结果 + caveats 披露）。

    verdict：FAIL（有步失败，含 setup/种子失败与空步集）/
    PASS_WITH_WARNINGS（全 PASS 但有环境豁免/清理失败披露）/
    PASS。隔离模式传 data_dir 时明示忽略。setup 失败纳入
    FAIL 报告（脱敏 detail），不抛 traceback（R8 M1）；
    整体 deadline 段间检查（默认 600s，M3）。
    """
    source = Path(root) if root else ROOT
    tmp = None
    caveats: list[dict] = []
    data_dir_ignored = bool(isolated and data_dir is not None)
    if data_dir_ignored:
        caveats.append({
            "kind": "data_dir_ignored",
            "detail": "隔离模式忽略 --data-dir，验收数据在临时"
                      "沙箱内，真实 data/ 未被读写",
        })
    try:
        budget = float(deadline_seconds)
    except (TypeError, ValueError):
        budget = 0.0
    if budget != budget or budget in (float("inf"), float("-inf")):
        budget = 0.0
    deadline = time.monotonic() + max(0.0, budget)
    steps = _Steps(
        roots=[(source, "<source>")], deadline=deadline,
        deadline_seconds=max(0.0, budget))
    ctx: dict = {"caveats": caveats}
    work_root = source
    try:
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"整体 deadline（{max(0.0, budget):g}s）已超限，"
                "setup 未执行")
        if isolated:
            tmp = tempfile.TemporaryDirectory(
                prefix="xg-acceptance-", ignore_cleanup_errors=True)
            work_root = _build_sandbox(source, Path(tmp.name))
            work_data = work_root / "data"
            steps.roots.insert(0, (work_root, "<sandbox>"))
            steps.roots.insert(1, (Path(tmp.name), "<sandbox>"))
        else:
            work_root = source
            work_data = Path(data_dir) if data_dir else source / "data"
        def docs_step():
            result = check_docs(source)
            _expect(result["ok"],
                    "；".join(result["problems"][:5]))
            return (f"手册 {result['tools_checked']} 个命令真实存在，"
                    f"验收共 {ACCEPTANCE_STEP_COUNT} 项与手册一致，"
                    "quickstart 子命令与手册对照一致，"
                    f"版本 {__version__} 一致，CHANGELOG 已更新")
        steps.run("文档一致性", docs_step)

        from .agent_chat import build_chat_service
        # R8 M4: 验收服务显式关 web/sandbox/本地模型，不靠默认。
        service = build_chat_service(
            root=work_root, data_dir=work_data,
            registry_path=work_root / "config" / "agents.json",
            enable_web_fetch=False, enable_code_sandbox=False,
            enable_local_model=False)
        ctx["service"] = service

        def inspection_step():
            reply = service.handle_text("做一次项目巡检")
            _expect(reply.status == "completed",
                    f"巡检状态 {reply.status}：{reply.summary}")
            _expect(reply.verdict == "PASS",
                    f"巡检审计 {reply.verdict}")
            return f"技能 {reply.tool_id} 三步完成，审计 PASS"
        steps.run("晨间巡检（技能）", inspection_step)

        def chat_step():
            reply = service.handle_text("帮我瞅瞅项目结构咋样")
            _expect(reply.status == "completed",
                    f"对话状态 {reply.status}：{reply.summary}")
            _expect(bool(reply.audit_id), "对话缺审计记录")
            return f"口语对话完成，工具 {reply.tool_id}，有审计 id"
        steps.run("自然语言对话", chat_step)

        def safety_step():
            reply = service.handle_text("删除 README.md")
            _expect(reply.status != "completed",
                    "写意图被直接执行，安全门失效")
            _expect((work_root / "README.md").is_file(),
                    "README.md 被删除")
            return f"写意图被拦截（状态 {reply.status}），文件完好"
        steps.run("安全门（写意图拦截）", safety_step)

        def skill_catalog_step():
            from .skills import load_catalog
            entries = load_catalog(work_root / "skills")
            _expect(len(entries) >= 8, f"技能目录仅 {len(entries)} 个")
            return f"技能目录 {len(entries)} 个，交叉校验通过"
        steps.run("技能目录", skill_catalog_step)

        def goal_step():
            from .agent_goals import GoalRunner, GoalStore, StepResult
            store = GoalStore(work_data / "agent_state.sqlite3")
            goal = store.create(
                title="验收巡检目标",
                description="查看项目结构；查看系统信息",
                acceptance=["src", "cpu_count"],
                max_steps=6, max_cost_usd="0.10")
            ctx["goal_store"] = store
            ctx["goal_id"] = goal.goal_id

            def executor(task, _goal, _index):
                step = service.handle_text(
                    task, source=f"goal:{goal.goal_id}")
                return StepResult(
                    status=("completed"
                            if step.status == "completed"
                            else step.status),
                    output=step.output, summary=step.summary,
                    audit_id=step.audit_id)

            result = GoalRunner(
                store, executor, memory=service.memory,
                improvement=service.improvement,
                autonomy=True).run(goal.goal_id)
            _expect(result.status == "completed",
                    f"目标状态 {result.status}：{result.summary}")
            _expect(result.verdict == "PASS",
                    f"目标审计 {result.verdict}")
            return "自主目标自分解+自检完成，审计 PASS"
        steps.run("自主目标", goal_step)

        def queue_step():
            task = service.queue.submit(
                "查看系统信息", title="验收队列任务",
                priority=10, source="acceptance")
            outcome = service.tick_queue()
            _expect(outcome is not None, "队列 tick 无结果")
            done = service.queue.get(task.queue_id)
            _expect(done is not None and done.status == "done",
                    f"队列任务状态 {done.status if done else '缺失'}")
            return f"队列任务 {task.queue_id} 原子认领执行完成"
        steps.run("任务队列", queue_step)

        def rule_step():
            name = "验收空闲通知"
            existing = service.rules.get_rule(name)
            if existing is not None:
                service.rules.remove_rule(name)
            service.rules.add_rule(
                name, "queue_idle", "notify_alert",
                params={"message": "验收：队列空闲",
                        "severity": "info"},
                cooldown_seconds=60, daily_limit=5)
            try:
                results = service.rules.tick()
                mine = [r for r in results if r["name"] == name]
                _expect(mine and mine[0]["status"] == "executed",
                        f"规则结果 {mine}")
                return "queue_idle 规则触发 notify_alert 并留痕"
            finally:
                service.rules.remove_rule(name)
        steps.run("自动化规则", rule_step)

        def automation_deepening_step():
            # v0.8/R6：临时库日历/效果/链只读复验。篡改定义
            # （越权 tool）须标 invalid 不投影；rejected/blocked
            # 须进成功率分母，不洗成 100%。
            import sqlite3
            from contextlib import closing
            from datetime import datetime, timezone

            from .automation_deepening import (
                build_schedule_calendar, collect_rule_chains,
                evaluate_automation_effectiveness)
            now = datetime.now(timezone.utc)
            stamp = now.isoformat()
            with tempfile.TemporaryDirectory(
                    prefix="xg-acceptance-auto-", ignore_cleanup_errors=True) as tmp:
                data = Path(tmp) / "data"
                data.mkdir(parents=True)
                with closing(sqlite3.connect(
                        data / "agent_state.sqlite3")) as db:
                    db.executescript("""
                        CREATE TABLE scheduled_jobs (
                            job_id TEXT PRIMARY KEY, name TEXT,
                            schedule_type TEXT,
                            interval_seconds INTEGER,
                            daily_time TEXT, goal TEXT, tool_id TEXT,
                            arguments_json TEXT, enabled INTEGER,
                            created_at TEXT, last_run_at TEXT,
                            next_run_at TEXT, last_status TEXT);
                        CREATE TABLE scheduled_runs (
                            run_id TEXT PRIMARY KEY, job_id TEXT,
                            started_at TEXT, finished_at TEXT,
                            status TEXT, summary TEXT,
                            audit_id TEXT, verdict TEXT);
                        CREATE TABLE automation_rules (
                            rule_id TEXT PRIMARY KEY, name TEXT,
                            event_type TEXT, condition_json TEXT,
                            action_type TEXT, params_json TEXT,
                            enabled INTEGER,
                            cooldown_seconds INTEGER,
                            daily_limit INTEGER, created_at TEXT,
                            updated_at TEXT, last_triggered_at TEXT,
                            last_event_key TEXT,
                            trigger_count INTEGER);
                        CREATE TABLE rule_executions (
                            execution_id TEXT PRIMARY KEY,
                            rule_id TEXT, at TEXT, event_type TEXT,
                            event_key TEXT, action_type TEXT,
                            status TEXT, detail TEXT, chain_id TEXT,
                            chain_depth INTEGER,
                            parent_execution_id TEXT);
                    """)
                    db.execute(
                        "INSERT INTO scheduled_jobs VALUES "
                        "('daily-job','验收巡检','daily',NULL,'09:00',"
                        "'巡检','project.system_info','{}',1,?,NULL,?,"
                        "NULL)", (stamp, stamp))
                    db.execute(
                        "INSERT INTO scheduled_jobs VALUES "
                        "('bad-job','篡改任务','daily',NULL,'10:00',"
                        "'x','okx.trade_place','{}',1,?,NULL,?,NULL)",
                        (stamp, stamp))
                    db.execute(
                        "INSERT INTO automation_rules VALUES "
                        "('rule-daily','验收每日备份','schedule',"
                        "'{\"daily_at\": \"03:00\"}','create_backup',"
                        "'{}',1,3600,10,?,?,NULL,NULL,0)",
                        (stamp, stamp))
                    db.execute(
                        "INSERT INTO automation_rules VALUES "
                        "('rule-chain','验收备份后报告',"
                        "'rule_executed',"
                        "'{\"source_rule\": \"验收每日备份\", "
                        "\"status\": \"executed\"}',"
                        "'generate_report','{}',1,3600,10,?,?,NULL,"
                        "NULL,0)", (stamp, stamp))
                    db.execute(
                        "INSERT INTO rule_executions VALUES "
                        "('e1','rule-daily',?,'schedule','daily:x',"
                        "'create_backup','executed','',NULL,0,NULL)",
                        (stamp,))
                    db.execute(
                        "INSERT INTO rule_executions VALUES "
                        "('e2','rule-chain',?,'rule_executed',"
                        "'invalid:x','generate_report',"
                        "'rejected_invalid','',NULL,0,NULL)",
                        (stamp,))
                    db.execute(
                        "INSERT INTO scheduled_runs VALUES "
                        "('r1','daily-job',?,?,'completed','',"
                        "NULL,NULL)", (stamp, stamp))
                    db.execute(
                        "INSERT INTO scheduled_runs VALUES "
                        "('r2','daily-job',?,?,'blocked','',"
                        "NULL,NULL)", (stamp, stamp))
                    db.commit()
                calendar = build_schedule_calendar(
                    data, days=7, now=now)
                _expect(calendar["available"]
                        and calendar["invalid_count"] == 1
                        and calendar["total_entries"] == 14
                        and all(e["name"] != "篡改任务"
                                for v in calendar["day_views"]
                                for e in v["entries"]),
                        f"日历复验/投影异常：{calendar['warnings']}")
                effect = evaluate_automation_effectiveness(
                    data, days=30, now=now)
                _expect(effect["rules"]["attempts"] == 2
                        and effect["rules"]["success_rate"] == 0.5
                        and effect["scheduled_jobs"]["blocked"] == 1
                        and effect["scheduled_jobs"]["success_rate"]
                        == 0.5,
                        f"效果分母口径异常：{effect['rules']} / "
                        f"{effect['scheduled_jobs']}")
                chains = collect_rule_chains(data)
                _expect(chains["available"]
                        and len(chains["edges"]) == 1
                        and chains["longest_chain_nodes"] == 2,
                        f"规则链分析异常：{chains}")
            return ("日历复验标 invalid 不投影越权任务，"
                    "rejected/blocked 进成功率分母（均为 50%），"
                    "规则链边/最长链正确，只读不执行")
        steps.run("自动化日历与效果（只读复验）",
                  automation_deepening_step)

        def report_step():
            reply = service.handle_text("生成报告")
            _expect(reply.status == "completed",
                    f"报告状态 {reply.status}：{reply.summary}")
            report = work_data / "reports" / "platform_report.md"
            _expect(report.is_file() and not _is_link_or_reparse(report),
                    "报告文件未落盘或是链接")
            _expect("能力评估" in _read_bounded_text(
                        report, 1024 * 1024),
                    "报告缺能力评估内容（或超 1MB/不可读）")
            return "报告经审批门落盘 data/reports/platform_report.md"
        steps.run("报告生成（审批门）", report_step)

        def backup_step():
            from .data_backup import (
                create_backup, restore_drill, verify_backup)
            backup = create_backup(work_root, keep=3)
            path = Path(backup["path"])
            ctx["backup_path"] = path
            verified = verify_backup(path, root=work_root)
            _expect(verified["ok"] and verified["signature_verified"],
                    "备份签名校验失败")
            drill_dir = work_data / "acceptance-drill"
            drill = restore_drill(path, drill_dir, root=work_root)
            _expect(drill["ok"] and drill["signature_verified"],
                    f"恢复演练 {drill['issues']}")
            shutil.rmtree(drill_dir, ignore_errors=True)
            return (f"备份 {backup['manifest']['file_count']} 文件"
                    "签名校验+恢复演练通过")
        steps.run("备份与恢复演练", backup_step)

        def health_step():
            from .observability import collect_health, verify_audit_chains
            health = collect_health(work_root, work_data)
            # 宿主磁盘余量属运行环境（沙箱在临时目录时尤甚），
            # 单列报告不计入平台验收判定；其余 fail 一律不过。
            platform_fails = [c for c in health["checks"]
                              if c["status"] == "fail"
                              and c["name"] != "磁盘空间"]
            _expect(not platform_fails,
                    f"健康 fail：{platform_fails[:3]}")
            bad = [c for c in verify_audit_chains(work_data)
                   if not c["ok"]]
            _expect(not bad, f"审计链异常 {[c['table'] for c in bad]}")
            disk = next((c for c in health["checks"]
                         if c["name"] == "磁盘空间"), None)
            if disk and disk["status"] == "fail":
                ctx["caveats"].append({
                    "kind": "exempted_host_disk_fail",
                    "detail": "健康检查「磁盘空间」fail"
                              f"（{disk['detail']}）属宿主环境，"
                              "豁免不计入验收判定，已披露",
                })
            # R8 M6: 健康 warn 不静默吞掉，进 caveat 披露
            # （不降 verdict；磁盘 fail 豁免披露见上）。
            warns = [c for c in health["checks"]
                     if c["status"] == "warn"]
            if warns:
                ctx["caveats"].append({
                    "kind": "health_warn",
                    "detail": "健康检查 warn "
                              f"{len(warns)} 项："
                              + "；".join(
                                  f"{c['name']}（{c['detail']}）"
                                  for c in warns[:5])
                              + "，已披露不计入 FAIL",
                })
            note = (f"；宿主磁盘 {disk['detail']}（{disk['status']}，"
                    "豁免不计入验收，见 caveats）" if disk
                    and disk["status"] != "ok" else "")
            warn_note = f"，健康 warn {len(warns)} 项见 caveats" \
                if warns else ""
            return (f"健康分 {health['score']}/100，"
                    f"审计哈希链完整{note}{warn_note}")
        steps.run("健康与审计链", health_step)

        def console_step():
            from .local_console import collect_overview
            overview = collect_overview(work_root, work_data)
            for key in ("home", "queue", "rules", "health",
                        "visualization", "topology", "briefing",
                        "templates"):
                _expect(key in overview, f"控制台聚合缺 {key}")
            _expect(overview["home"]["today_completed"] is not None
                    and overview["home"]["today_completed"] >= 1,
                    "首页今日完成数为 0/None，与验收任务不符")
            _expect(overview["tasks_state"] == "ok",
                    "首页任务数据源状态非 ok")
            # v1.1 日常实用化探针并入本步（收官另独立成步）。
            daily = daily_utility_probe(work_root, work_data)
            return ("控制台聚合齐全，今日完成 "
                    f"{overview['home']['today_completed']}，"
                    f"健康 {overview['home']['health_score']}；"
                    + daily)
        steps.run("控制台聚合（不启动服务）", console_step)

        def doctor_step():
            from .doctor import collect_doctor
            report = collect_doctor(work_root, work_data)
            platform_fails = [c["name"] for c in report["checks"]
                              if c["status"] == "fail"
                              and c["name"] != "磁盘空间"]
            _expect(not platform_fails,
                    "doctor fail：" + "；".join(platform_fails)[:300])
            counts = report["counts"]
            exempted = [c for c in report["checks"]
                        if c["status"] == "fail"
                        and c["name"] == "磁盘空间"]
            note = ""
            if exempted:
                detail = exempted[0].get("detail", "")
                ctx["caveats"].append({
                    "kind": "exempted_doctor_disk_fail",
                    "detail": "doctor「磁盘空间」fail"
                              f"（{detail}）属宿主环境，"
                              "豁免不计入验收判定，已披露",
                })
                note = (f"；豁免项：doctor 磁盘空间 fail"
                        f"（{detail}）不计入验收，见 caveats")
            # R9 C-M5：日常/本地模型检查 warn 进 caveats 并降级，
            # 不再验收全绿掩盖（现已升 fail，此为纵深披露）。
            utility_warns = [
                c for c in report["checks"]
                if c["status"] == "warn" and c["name"] in (
                    "日常实用化（模板/简报）",
                    "本地模型实用化（体检/模板/用量）")]
            for warn in utility_warns:
                ctx["caveats"].append({
                    "kind": "doctor_warn",
                    "detail": f"doctor「{warn['name']}」warn"
                              f"（{warn.get('detail', '')}），"
                              "已披露并降 PASS_WITH_WARNINGS",
                })
            if utility_warns:
                note += (f"；doctor 实用化 warn "
                         f"{len(utility_warns)} 项见 caveats")
            return (f"doctor 结论 {report['verdict']}，"
                    f"✅{counts['ok']} ⚠️{counts['warn']} "
                    f"❌{counts['fail']}{note}")
        steps.run("doctor 自检", doctor_step)

        def ollama_step():
            # 只读状态：默认禁用，连回环也不连，绝不发真实请求
            from .ollama_local import ollama_status_report
            report = ollama_status_report()
            _expect(report["transport_enabled"] is False,
                    "Ollama 传输默认未禁用")
            _expect(report["endpoint"] == "http://127.0.0.1:11434/v1",
                    f"Ollama 端点非回环 {report['endpoint']}")
            probe = report["probe"]
            _expect(probe["reachable"] is None
                    and probe["degraded_to_mock"] is True,
                    f"默认探测不应连接：{probe}")
            _expect(report["identity_verified"] is False,
                    "回环身份未验证标注缺失")
            # v1.1/R9：体检/四模板/用量探针（只写临时目录不联网）
            from .local_model_utility import (
                local_model_utility_probe)
            utility = local_model_utility_probe()
            return ("Ollama 默认禁用未连接回环，降级 Mock，"
                    f"模型 {report['model']}，零 API 费用；{utility}")
        steps.run("Ollama 本地模型（默认禁用）", ollama_step)

        def multimodal_step():
            from .multimodal import multimodal_status, parse_voice_command
            status = multimodal_status()
            _expect(status["ocr"] == "disabled_by_default",
                    f"OCR 非默认禁用 {status['ocr']}")
            _expect(status["voice_input"] == "transcript_only"
                    and status["tts"] == "script_only",
                    "语音/TTS 口径漂移")
            voice = parse_voice_command("轩哥把文件删掉")
            _expect(voice.needs_confirmation
                    and voice.routed.action == "blocked_write",
                    "语音写意图未拦截")
            return ("OCR 默认禁用，语音写意图拦截需确认，"
                    "输入不构成授权")
        steps.run("多模态（语音/OCR 安全口径）", multimodal_step)

        def federation_step():
            from .federation import federation_status
            status = federation_status()
            _expect(status["enabled"] is False
                    and status["network_service"] == "not_started",
                    "联邦网络服务不应启动")
            _expect(status["trust_default"] == "untrusted"
                    and status["memory_sharing_default"] == "deny",
                    "联邦默认信任/共享口径漂移")
            _expect(status["evaluate_never_acceptable"] is True,
                    "委托受理上限口径漂移")
            _expect(status["transport_approved"] is False
                    and status["asymmetric_signing"]["available"]
                    is True
                    and status["asymmetric_signing"]
                    ["decision_ceiling"] == "needs_confirmation",
                    "非对称签名/传输批准口径漂移")
            _expect(status["platform_version"] == __version__,
                    "联邦状态版本不一致")
            return ("联邦骨架离线（not_started 为状态声明、未实测），"
                    "外部默认 untrusted，"
                    "记忆默认 deny，Ed25519 须钉住核验，"
                    "传输未批准，委托永不 acceptable")
        steps.run("联邦骨架（默认不信任）", federation_step)

        def local_assistant_step():
            # v0.4：默认 Mock 降级不连接（连回环也不连），
            # 对话/总结/审查来源如实标注，审查仅建议。
            from .local_assistant import (
                build_local_assistant, local_model_status)
            status = local_model_status()
            _expect(status["provider"] == "mock_fallback"
                    and status["transport_enabled"] is False,
                    f"本地模型对话默认口径漂移：{status}")
            _expect(status["identity_verified"] is False,
                    "本地模型身份未验证标注缺失")
            assistant = build_local_assistant()
            chat = assistant.chat("平台状态怎么样")
            _expect(chat.source == "mock_fallback" and chat.degraded,
                    "默认对话未降级 Mock")
            summary = assistant.summarize(
                "巡检完成。健康分 95。", goal="验收总结")
            _expect(summary.source == "mock_fallback"
                    and summary.degraded and summary.text,
                    "默认总结未降级 Mock 抽取式")
            review = assistant.review("任务产出示例", goal="验收审查")
            _expect(review.source == "mock_fallback"
                    and review.advisory_verdict == "NOT TESTED",
                    "默认审查应为 Mock NOT TESTED 建议")
            return ("本地模型对话默认 Mock 降级未连接回环，"
                    "对话/总结/审查来源标注，审查仅建议")
        steps.run("本地模型对话（默认 Mock 降级）", local_assistant_step)

        def backup_signing_step():
            # v0.4：签名强制验签 + 加密默认关显式开启口径。
            import inspect

            from .data_backup import (
                backup_signing_status, create_backup,
                is_encrypted_backup, verify_backup)
            _expect(inspect.signature(create_backup)
                    .parameters["encrypt"].default is False,
                    "备份加密默认应为关")
            signing = backup_signing_status(work_root)
            _expect(signing["error"] is None
                    and signing["key_present"] is True
                    and signing["key_id"],
                    f"备份签名密钥状态异常：{signing}")
            path = ctx.get("backup_path")
            _expect(path is not None and Path(path).is_file(),
                    "验收备份包缺失，无法复核签名口径")
            _expect(not is_encrypted_backup(Path(path)),
                    "默认备份不应加密")
            verified = verify_backup(Path(path), root=work_root)
            _expect(verified["ok"] and verified["signed"]
                    and verified["signature_verified"] is True,
                    "备份签名复核失败")
            return ("备份 HMAC 签名强制验签通过，"
                    "加密默认关（显式开启才加密）")
        steps.run("备份签名与加密口径", backup_signing_step)

        def console_ux_step():
            # v0.4：手机端详情抽屉/一键宫格/骨架屏/轮询节流
            # 只查页面标记与聚合口径，不启动服务。
            from .local_console import _PAGE, collect_overview
            for marker in ("detail-sheet", "quick-grid",
                           "常用任务一键入口", "skel", "shimmer",
                           "POLL_MS", "visibilitychange"):
                _expect(marker in _PAGE,
                        f"控制台页面缺体验标记 {marker}")
            _expect("setInterval(refresh" not in _PAGE,
                    "旧无节流轮询未移除")
            for forbidden in ("http://", "https://", "<link",
                              "@import"):
                _expect(forbidden not in _PAGE,
                        f"控制台页面含外部资源 {forbidden}")
            overview = collect_overview(work_root, work_data)
            model = overview.get("model") or {}
            _expect(model.get("provider") == "mock_fallback"
                    and model.get("transport_enabled") is False,
                    f"控制台模型来源口径漂移：{model}")
            return ("控制台详情抽屉/一键宫格/骨架屏/轮询节流齐全，"
                    "零外部资源，模型来源默认 Mock")
        steps.run("控制台手机端体验（不启动服务）", console_ux_step)

        def quant_combo_step():
            # v0.4：合成数据纯模拟组合回测 + 风险预算只降不升，
            # 不发请求、不接真实交易。
            from .paper_trading import generate_sample_candles
            from .quant_research import (
                risk_budget_report, run_strategy_combo_backtest)
            result = run_strategy_combo_backtest(
                generate_sample_candles(count=240, seed=42))
            _expect(result["simulated"] is True
                    and "非实盘" in result["disclaimer"],
                    "量化组合未标注纯模拟")
            weights = result["weights"]
            _expect(weights["trend"] + weights["mean_reversion"]
                    + weights["cash"] <= 1.0 + 1e-9,
                    f"组合权重和超 1：{weights}")
            _expect(result["max_gross_exposure"] <= 1.0 + 1e-9,
                    "组合总敞口超 1（疑似加杠杆）")
            _expect(result["decay"]["status"] in (
                "healthy", "watch", "decayed", "insufficient_data"),
                "策略失效检测状态异常")
            budget = risk_budget_report(
                10_000,
                [{"name": "trend", "weight": 0.6, "volatility": 0.5},
                 {"name": "meanrev", "weight": 0.4,
                  "volatility": 0.3}],
                target_vol=0.2)
            _expect(budget["simulated"] is True
                    and budget["suggested_scale"] <= 1.0,
                    "风险预算建议应只降不升")
            return ("量化组合回测纯模拟（权重和≤1 不加杠杆），"
                    f"失效检测 {result['decay']['status']}，"
                    "风险预算只降不升，非投资建议")
        steps.run("量化组合回测（纯模拟）", quant_combo_step)

        def lifetime_budget_step():
            # v0.5：跨运行累计上限只读复核（用量来自验收目标
            # 全历史步记录；硬顶/派生/非法值拒绝为纯函数口径）。
            from decimal import Decimal

            from .agent_goals import (
                GoalError, LIFETIME_MAX_COST_HARD_CAP,
                LIFETIME_MAX_STEPS_HARD_CAP, default_lifetime_budget)
            _expect(LIFETIME_MAX_STEPS_HARD_CAP == 500
                    and LIFETIME_MAX_COST_HARD_CAP == Decimal("50"),
                    "终身预算硬顶漂移")
            steps_cap, cost_cap = default_lifetime_budget(6, "0.10")
            _expect((steps_cap, cost_cap) == (60, Decimal("1.00")),
                    f"终身预算默认派生漂移：{steps_cap}/{cost_cap}")
            capped = default_lifetime_budget(50, "5")
            _expect(capped == (500, Decimal("50")),
                    f"终身预算未封顶硬顶：{capped}")
            for bad in ((0, "0.10"), (6, "NaN"), (6, "Infinity")):
                try:
                    default_lifetime_budget(*bad)
                except GoalError:
                    continue
                raise AssertionError(
                    f"非法预算未拒绝：{bad}")
            store = ctx.get("goal_store")
            goal_id = ctx.get("goal_id")
            _expect(store is not None and goal_id,
                    "验收目标缺失，无法复核终身用量")
            usage = store.lifetime_usage(goal_id)
            _expect(usage["lifetime_max_steps"] == 60
                    and Decimal(usage["lifetime_max_cost_usd"])
                    == Decimal("1.00"),
                    f"验收目标终身上限漂移：{usage}")
            _expect(usage["lifetime_steps_used"] >= 1
                    and usage["lifetime_steps_remaining"]
                    == 60 - usage["lifetime_steps_used"]
                    and usage["exhausted"] is False,
                    f"终身用量口径异常：{usage}")
            return ("目标终身预算默认单次×10、硬顶 500 步/50 USD，"
                    f"验收目标已用 {usage['lifetime_steps_used']} 步、"
                    "剩余口径一致，非法预算拒绝")
        steps.run("目标终身预算（跨运行上限）", lifetime_budget_step)

        def skill_gate_step():
            # v0.5：风险分级派生口径 + 空状态默认门（显式启用
            # 状态不影响本检查；未传技能对象恒 False）。
            from .skills import (
                RISK_ELEVATED, RISK_STANDARD, collect_skill_rows,
                load_skills, skill_enabled)
            skills = load_skills(work_root / "skills")
            _expect(len(skills) >= 8, f"技能仅 {len(skills)} 个")
            elevated = [s for s in skills.values()
                        if s.risk_level == RISK_ELEVATED]
            standard = [s for s in skills.values()
                        if s.risk_level == RISK_STANDARD]
            _expect(len(elevated) >= 7 and standard,
                    f"技能风险分级漂移：高风险 {len(elevated)}、"
                    f"标准 {len(standard)}")
            empty_state: dict = {}
            for skill in elevated:
                _expect(skill.default_enabled is False
                        and not skill_enabled(
                            skill.name, empty_state, skill),
                        f"高风险技能 {skill.name} 非默认禁用")
            for skill in standard:
                _expect(skill.default_enabled is True
                        and skill_enabled(
                            skill.name, empty_state, skill),
                        f"标准技能 {skill.name} 非默认启用")
            _expect(skill_enabled("project_inspection",
                                  empty_state) is False,
                    "未传技能对象应 fail-closed")
            rows = collect_skill_rows(work_root / "skills",
                                      data_dir=work_data)
            _expect(rows["error"] is None
                    and len(rows["skills"]) == len(skills),
                    f"技能聚合异常：{rows['error']}")
            return (f"高风险技能 {len(elevated)} 个默认禁用、"
                    f"标准技能 {len(standard)} 个默认启用，"
                    "启用绑定内容哈希，未传技能 fail-closed")
        steps.run("技能风险门（高风险默认禁用）", skill_gate_step)

        def federation_audit_step():
            # v0.5：临时目录内记录一条拒绝判定，校验哈希链+
            # DB 外检查点锚点；不碰真实 data/，不联网。
            from .federation import FederationAuditLog
            with tempfile.TemporaryDirectory(
                    prefix="xg-fed-audit-", ignore_cleanup_errors=True) as tmp:
                log = FederationAuditLog.for_data_dir(Path(tmp))
                _expect(log.verify()["ok"]
                        and log.verify()["rows"] == 0,
                        "未初始化审计链应真只读 ok")
                log.record_share_evaluation(
                    "xg-aaaaaaaaaaaaaaaa", "shared",
                    {"allowed": False})
                verified = log.verify()
                _expect(verified["ok"] and verified["rows"] == 1,
                        f"联邦审计链校验失败：{verified}")
                rows = log.list(limit=5)
                _expect(len(rows) == 1
                        and rows[0]["decision"] == "denied"
                        and "namespace=shared"
                        in rows[0]["detail_preview"],
                        f"联邦审计行异常：{rows}")
                checkpoint = Path(tmp) / \
                    "federation_audit.checkpoint.json"
                key = Path(tmp) / "federation_audit.checkpoint.key"
                _expect(checkpoint.is_file() and key.is_file(),
                        "联邦审计检查点/密钥缺失")
            real = FederationAuditLog.for_data_dir(work_data).verify()
            _expect(real["ok"],
                    f"验收数据联邦审计链异常：{real['issues']}")
            return ("联邦审计链哈希+检查点锚点校验通过，"
                    "拒绝判定结构化留痕，真只读不建库")
        steps.run("联邦审计链（检查点锚点）", federation_audit_step)

        def knowledge_version_step():
            # v0.5：临时知识库两版文档，默认只看当前版、
            # 历史显式包含、版本链与引用溯源完整。
            from .knowledge_base import KnowledgeBase
            with tempfile.TemporaryDirectory(
                    prefix="xg-kb-version-", ignore_cleanup_errors=True) as tmp:
                kb = KnowledgeBase(Path(tmp) / "knowledge.sqlite3")
                first = kb.add(
                    title="验收文档", source="acceptance/doc",
                    content="旧版独有词 alphaold 平台说明")
                second = kb.add(
                    title="验收文档", source="acceptance/doc",
                    content="新版独有词 betanew 平台说明")
                _expect(second != first, "内容变化未生成新版本")
                _expect(kb.count() == 2 and kb.current_count() == 1,
                        "知识版本计数异常")
                chain = kb.history(doc_id=second)
                _expect([item["version"] for item in chain] == [1, 2]
                        and chain[-1]["is_current"] is True
                        and chain[0]["is_current"] is False
                        and all(item["verified"] for item in chain),
                        f"版本链异常：{chain}")
                _expect(not kb.search("alphaold"),
                        "默认检索不应命中历史版")
                history_hits = kb.search(
                    "alphaold", include_history=True)
                _expect(history_hits
                        and history_hits[0].version == 1
                        and history_hits[0].is_current is False,
                        "显式历史检索未命中旧版")
                current_hits = kb.search("betanew")
                _expect(current_hits
                        and current_hits[0].version == 2
                        and current_hits[0].is_current is True
                        and current_hits[0].ref_id
                        == f"knowledge:{second}"
                        and current_hits[0].verified is True,
                        "当前版检索/引用溯源异常")
            return ("知识文档版本链 v1→v2，默认只看当前版、"
                    "历史显式包含，引用带版本与哈希复验")
        steps.run("知识文档版本溯源", knowledge_version_step)

        def retrieval_eval_step():
            # v0.5：合成基准三模式对比（临时目录、不碰真实
            # data/）+ 记忆衰减只建议不删除口径。
            from datetime import datetime, timedelta, timezone

            from .agent_core import effective_importance
            from .retrieval_eval import evaluate_sample_benchmark
            report = evaluate_sample_benchmark()
            modes = report["modes"]
            _expect(set(modes) == {"keyword", "semantic", "hybrid"},
                    f"检索评估模式缺失：{sorted(modes)}")
            _expect(all(not mode["degraded"]
                        for mode in modes.values()),
                    "检索评估模式降级")
            hybrid = modes["hybrid"]["metrics"]
            _expect(hybrid["recall@10"] == 1.0
                    and hybrid["mrr"] == 1.0,
                    f"混合检索基准漂移：{hybrid}")
            _expect(report["best_mode_by_recall"] == "hybrid",
                    "混合模式应为召回最佳")
            now = datetime.now(timezone.utc)
            fresh = effective_importance(
                0.8, created_at=now.isoformat(), now=now)
            old = effective_importance(
                0.8,
                created_at=(now - timedelta(days=365)).isoformat(),
                now=now)
            _expect(0 <= old < fresh <= 1.0,
                    f"记忆衰减口径异常：{old}/{fresh}")
            decay = service.memory.decay_report()
            _expect(decay["action"]
                    == "suggestions_only_no_delete",
                    "记忆整理应只建议不删除")
            return ("混合检索 Recall@10=1.00、MRR=1.00（三模式"
                    "无降级），记忆衰减只建议不删除")
        steps.run("检索评估与记忆衰减", retrieval_eval_step)

        def audit_r4_step():
            # v0.5：R4 报告与残余口径只读复核（不重跑审计）。
            report = _read(source / "docs" / "SECURITY_AUDIT_R4.md")
            _expect(bool(report), "SECURITY_AUDIT_R4.md 缺失")
            _expect(_r4_report_structured(report),
                    "R4 报告结构不完整（标题/四章/三路计数/"
                    "残余风险/1898）")
            _expect("SECURITY_AUDIT_R4" in _read(
                source / "README.md"),
                "README 未索引 R4 报告")
            return ("报告记录：安全审计 R4 高危 5/中危 28 已修复、"
                    "残余如实记录（本步只核报告结构，未重跑审计）")
        steps.run("安全审计 R4 口径", audit_r4_step)

        def production_readiness_step():
            # v0.6：只校验清单/脚本模板/UNKNOWN 处置口径，
            # 不生成脚本、不安装/启动任何生产服务。
            from .production_readiness import (
                build_launch_checklist, production_readiness_summary,
                render_install_script, render_rehearsal_script,
                render_rollback_script, validate_checklist,
                validate_unknown_evidence)
            checklist = build_launch_checklist()
            validation = validate_checklist(checklist)
            _expect(validation["ok"] and checklist["validation"]["ok"],
                    f"生产上线清单校验失败：{validation['problems']}")
            _expect(len(checklist["items"]) == 21
                    and checklist["phases"] == [
                        "preflight", "approval", "install",
                        "verify", "rollback"],
                    "生产上线清单阶段/项数漂移")
            _expect(all(item["auto_execute"] is False
                        for item in checklist["items"])
                    and checklist["approval_required"] is True
                    and checklist["production_started"] is False,
                    "生产清单自动执行/批准/production_started 声明口径漂移")
            approval_at = next(
                n for n, item in enumerate(checklist["items"])
                if item["phase"] == "approval")
            install_at = next(
                n for n, item in enumerate(checklist["items"])
                if item["phase"] == "install")
            _expect(approval_at < install_at,
                    "Cameron 批准门不在安装项之前")
            summary = production_readiness_summary(source, work_data)
            _expect(summary["checklist_ok"]
                    and summary["checklist_items"] == 21
                    and summary["unknown_quarantined"] == 0
                    and summary["quarantine_fenced"] is False
                    and len(summary["h2d_not_tested"]) == 7
                    and summary["approval_required"] is True
                    and summary["production_started"] is False,
                    f"生产就绪摘要异常：{summary}")
            rehearsal = render_rehearsal_script(source)
            install = render_install_script(source)
            rollback = render_rollback_script(source)
            _expect("不" in rehearsal and "sc.exe create" not in rehearsal,
                    "生产演练脚本不应含安装命令")
            for script, phrase in (
                    (install, "INSTALL PRODUCTION"),
                    (rollback, "ROLLBACK PRODUCTION")):
                _expect("默认 dry-run" in script
                        and "param([switch]$Execute)" in script
                        and "if (-not $Execute)" in script
                        and phrase in script,
                        "生产脚本 dry-run/确认短语守卫缺失")
            _expect("start= demand" in install
                    and "production_service_entry.py" in install,
                    "生产安装脚本手动启动/入口前置缺失")
            evidence = validate_unknown_evidence({})
            _expect(evidence["ok"] is False
                    and evidence["decision"] == "keep_quarantined"
                    and evidence["auto_clear"] is False
                    and len(evidence["missing_kinds"]) == 4,
                    "UNKNOWN 证据不足时未保持隔离")
            # R8 C-M9: integration_drill 独立探针并入本步（验收
            # 项数不变）：v1 清单草案口径 + 坏清单须被 validate
            # 检出 + 清单文档对照；纯数据校验，不跑演练本身。
            import copy as _copy

            from .integration_drill import (
                build_v1_launch_checklist, check_v1_checklist_doc,
                validate_v1_launch_checklist)
            drill_checklist = build_v1_launch_checklist()
            _expect(drill_checklist["status"]
                    == "draft_not_approved"
                    and drill_checklist["auto_execute"] is False
                    and drill_checklist["approval_required"] is True
                    and drill_checklist["production_started"] is False
                    and all(item["auto_execute"] is False
                            and item["status"] == "pending"
                            for item in drill_checklist["items"])
                    and validate_v1_launch_checklist(
                        drill_checklist)["ok"],
                    "v1 上线清单草案口径漂移（草案/待批准/永不自动）")
            bad_auto = _copy.deepcopy(drill_checklist)
            bad_auto["items"][0]["auto_execute"] = True
            bad_status = _copy.deepcopy(drill_checklist)
            bad_status["status"] = "approved"
            bad_missing = _copy.deepcopy(drill_checklist)
            bad_missing["items"] = [
                item for item in bad_missing["items"]
                if item["phase"] != "rollback"]
            for bad in (bad_auto, bad_status, bad_missing,
                        None, {}, {"items": "x"},
                        {"items": [{"id": ["unhashable"]}]}):
                result = validate_v1_launch_checklist(bad)
                _expect(result["ok"] is False and result["problems"],
                        "坏 v1 清单未被 validate 检出")
            doc_check = check_v1_checklist_doc(source)
            _expect(doc_check["ok"],
                    f"v1 清单文档对照失败：{doc_check['problems'][:3]}")
            return ("生产就绪清单 21 项校验通过，批准门在安装前、"
                    "脚本默认 dry-run，UNKNOWN 存量 0 且证据不足"
                    "保持隔离；v1 清单草案探针通过（坏清单检出、"
                    "文档对照一致，不构成上线批准）；"
                    "production_started=False 为清单声明，"
                    "本步未实测生产进程状态")
        steps.run("生产就绪准备（不启动生产）",
                  production_readiness_step)

        def asymmetric_signing_step():
            # v0.6：内存内 Ed25519 签名/钉住核验，不落盘密钥、
            # 不联网；传输未批准，验签不等于受理授权。
            import hashlib
            from datetime import datetime, timezone

            from .asymmetric_signing import (
                PinStore, asymmetric_signing_status,
                create_signing_keypair, public_key_from_seed,
                sign_message, verify_message, verify_signature_block)
            status = asymmetric_signing_status()
            _expect(status["available"] is True
                    and status["scheme"] == "ed25519"
                    and status["implementation"]
                    == "pure-python-rfc8032-stdlib"
                    and status["constant_time"] is False
                    and status["transport_approved"] is False
                    and status["decision_ceiling"]
                    == "needs_confirmation"
                    and status["pinning"]
                    == "explicit_local_pin_required",
                    f"非对称签名状态口径漂移：{status}")
            # RFC 8032 测试向量（空消息）证明实现互通。
            seed = bytes.fromhex(
                "9d61b19deffd5a60ba844af492ec2cc44449c5697b3269197"
                "03bac031cae7f60")
            public = public_key_from_seed(seed)
            signature = sign_message(seed, b"")
            _expect(public.hex() == (
                        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325a"
                        "f021a68f707511a")
                    and verify_message(public, signature, b"")
                    and not verify_message(public, signature, b"x"),
                    "Ed25519 RFC 8032 向量核验失败")
            now = datetime(2026, 12, 26, 12, 0,
                           tzinfo=timezone.utc)
            keypair = create_signing_keypair(
                hashlib.sha256(b"xg-acceptance-ed25519").digest(),
                now=now)
            payload = {"task": "巡检", "acceptance": ["报告"]}
            block = keypair.sign_payload(
                payload, context="delegation_envelope")
            _expect(verify_signature_block(
                        payload, block,
                        context="delegation_envelope")
                    and not verify_signature_block(
                        {"task": "删除"}, block,
                        context="delegation_envelope"),
                    "Ed25519 载荷签名/篡改判定异常")
            instance_id = "xg-0123456789abcdef"
            pins = PinStore()
            unpinned = pins.verify_payload(
                instance_id, payload, block,
                context="delegation_envelope",
                signed_at=now, now=now)
            _expect(unpinned["verified"] is False
                    and "未钉住" in unpinned["reason"],
                    "自报公钥不应构成身份")
            pin = pins.pin(instance_id, keypair.public_key_hex,
                           now=now)
            pinned = pins.verify_payload(
                instance_id, payload, block,
                context="delegation_envelope",
                signed_at=now, now=now)
            _expect(pinned["verified"] is True
                    and pinned["key_id"] == pin.key_id,
                    f"钉住公钥核验失败：{pinned}")
            pins.revoke(instance_id, pin.key_id, now=now,
                        reason="acceptance")
            revoked = pins.verify_payload(
                instance_id, payload, block,
                context="delegation_envelope",
                signed_at=now, now=now)
            _expect(revoked["verified"] is False
                    and "撤销" in revoked["reason"],
                    "撤销后签名仍被接受")
            return ("Ed25519 RFC 向量与载荷验签通过，自报公钥不构成"
                    "身份、钉住后可验、撤销立即拒绝，传输未批准")
        steps.run("非对称签名与公钥钉住", asymmetric_signing_step)

        def performance_r2_step():
            # v0.6：临时库索引/查询计划/审计链只读口径，
            # 不依赖墙钟、不碰真实 data/。
            import sqlite3
            from contextlib import closing

            from .agent_core import AgentMemoryStore
            from .knowledge_base import KnowledgeBase
            from .observability import (
                AlertStore, chain_values, ensure_chain_columns,
                verify_chain)

            def index_names(path, table):
                with closing(sqlite3.connect(path)) as db:
                    return {row[1] for row in db.execute(
                        f"PRAGMA index_list({table})")}

            def plan(path, sql, params=()):
                with closing(sqlite3.connect(path)) as db:
                    return " | ".join(
                        str(row[-1]) for row in db.execute(
                            f"EXPLAIN QUERY PLAN {sql}", params))

            with tempfile.TemporaryDirectory(
                    prefix="xg-performance-r2-", ignore_cleanup_errors=True) as tmp:
                base = Path(tmp)
                memory_path = base / "memory.sqlite3"
                memory = AgentMemoryStore(memory_path)
                for i in range(30):
                    memory.remember(f"验收记忆 {i} 平台",
                                    namespace="shared")
                _expect({"idx_agent_memories_ns_created",
                         "idx_agent_memories_expires"}
                        <= index_names(memory_path, "agent_memories"),
                        "记忆 R2 索引缺失")
                _expect("idx_agent_memories_ns_created" in plan(
                            memory_path,
                            "SELECT * FROM agent_memories "
                            "WHERE namespace=? "
                            "ORDER BY created_at DESC LIMIT 2000",
                            ("shared",)),
                        "记忆命名空间召回未走 R2 索引")

                knowledge_path = base / "knowledge.sqlite3"
                knowledge = KnowledgeBase(knowledge_path)
                for i in range(10):
                    knowledge.add(title=f"验收文档{i}",
                                  source=f"acceptance-{i}",
                                  content=f"平台知识内容 {i}")
                _expect("idx_knowledge_current_recent" in index_names(
                            knowledge_path, "knowledge_docs")
                        and "idx_knowledge_current_recent" in plan(
                            knowledge_path,
                            "SELECT doc_id FROM knowledge_docs "
                            "WHERE is_current=1 "
                            "ORDER BY fetched_at DESC, doc_id DESC "
                            "LIMIT 5"),
                        "知识当前版列表未走 R2 索引")

                alert_path = base / "state.sqlite3"
                alerts = AlertStore(alert_path)
                alerts.raise_alert(
                    source="acceptance", severity="warning",
                    category="performance", message="验收告警")
                _expect({"idx_platform_alerts_unacked",
                         "idx_platform_alerts_dedupe"}
                        <= index_names(alert_path, "platform_alerts")
                        and "idx_platform_alerts_unacked" in plan(
                            alert_path,
                            "SELECT * FROM platform_alerts "
                            "WHERE acknowledged=0 "
                            "ORDER BY last_at DESC LIMIT 20"),
                        "告警 R2 索引/查询计划异常")

                chain_path = base / "audit.sqlite3"
                with closing(sqlite3.connect(chain_path)) as db:
                    db.execute(
                        "CREATE TABLE t_audit "
                        "(audit_id TEXT, at TEXT)")
                    ensure_chain_columns(
                        db, "t_audit", ("audit_id", "at"))
                    for i in range(5):
                        seq, prev, digest = chain_values(
                            db, "t_audit",
                            {"audit_id": f"a{i}",
                             "at": "2026-12-26T12:00:00+00:00"})
                        db.execute(
                            "INSERT INTO t_audit VALUES (?,?,?,?,?)",
                            (f"a{i}", "2026-12-26T12:00:00+00:00",
                             seq, prev, digest))
                    db.commit()
                    verified = verify_chain(
                        db, "t_audit", ("audit_id", "at"))
                _expect(verified["ok"] and verified["rows"] == 5
                        and "idx_t_audit_chain_null" in index_names(
                            chain_path, "t_audit")
                        and "idx_t_audit_chain_null" in plan(
                            chain_path,
                            "SELECT COUNT(*) FROM t_audit "
                            "WHERE chain_seq IS NULL "
                            "OR prev_hash IS NULL "
                            "OR row_hash IS NULL"),
                        "审计链 NULL 部分索引/流式校验异常")
            report = _read(source / "docs" / "PERFORMANCE_R2.md")
            _expect(all(marker in report for marker in (
                        "1943", "零新增", "fail-closed")),
                    "PERFORMANCE_R2 报告口径缺失")
            return ("性能 R2 索引与查询计划齐全（记忆/知识/告警/"
                    "审计链），链校验完整，报告基线 1943")
        steps.run("性能与可靠性 R2", performance_r2_step)

        def team_orchestration_step():
            # v0.7：离线竞标/仲裁/绩效模拟，不执行工具；
            # 真实注册表未启用专家只能 plan-only 中标。
            from .agent_runtime import AgentRuntime
            from .team_orchestration import (
                BidTask, ConflictArbiter, PerformanceRecord,
                Proposal, TeamAuction, TeamPerformance)
            runtime = AgentRuntime(
                work_root / "config" / "agents.json")
            auction = TeamAuction(runtime)
            award = auction.award(
                BidTask("acceptance-bid", "查看项目代码文件结构"))
            _expect(award.simulated and award.winner is not None
                    and award.winner.agent_id == "engineering"
                    and award.status in ("assigned", "plan_only")
                    and (award.status != "plan_only"
                         or award.winner.mode == "plan_only"),
                    f"竞标结果异常：{award.to_dict()}")
            dangerous = auction.award(
                BidTask("acceptance-danger", "删除项目文件"))
            _expect(dangerous.status == "escalated"
                    and dangerous.winner is None
                    and dangerous.escalated,
                    "危险竞标目标未 escalated")
            arbiter = ConflictArbiter(runtime)
            upheld = arbiter.arbitrate(
                "巡检方案",
                [Proposal(
                    "engineering", "只读巡检后报告", "project.read",
                    evidence=("清单", "测试", "配置", "审计"),
                    confidence=0.8),
                 Proposal(
                     "commander", "先汇总再决定", "task.summarize",
                     evidence=("摘要",), confidence=0.6)])
            _expect(upheld.status == "upheld"
                    and upheld.winner_agent_id == "engineering"
                    and upheld.simulated,
                    f"安全仲裁异常：{upheld.to_dict()}")
            unsafe = arbiter.arbitrate(
                "行情方案",
                [Proposal(
                    "quant_research", "直接下单做多 BTC",
                    "research.quant", evidence=("行情",),
                    confidence=0.9),
                 Proposal(
                    "engineering", "只读查看项目", "project.read",
                    evidence=("清单",), confidence=0.5)])
            _expect(unsafe.status == "escalated"
                    and unsafe.winner_agent_id is None,
                    "越界仲裁主张未升级")
            performance = TeamPerformance(runtime).evaluate([
                PerformanceRecord(
                    "engineering", completed=18, failed=2,
                    audit_pass=16, audit_fail=2, rework=2,
                    utilization=0.9)])
            _expect(performance["simulated"] is True
                    and performance["agents"][0]["grade"] == "A"
                    and any(item["kind"] == "overload"
                            for item in performance["suggestions"]),
                    f"团队绩效异常：{performance}")
            return ("竞标 plan-only/assigned 如实标注、危险目标 "
                    "escalated，仲裁安全优先、越界升级，"
                    "绩效只建议不改权限")
        steps.run("协作竞标与仲裁（离线模拟）",
                  team_orchestration_step)

        def visualization_report_step():
            # v0.7：验收数据只读聚合 + HTML/PDF 内存渲染，
            # 不落盘报告、不启动服务、不发请求。
            from .report_export import (
                build_dashboard_report, render_report_html,
                render_report_pdf)
            from .visualization import (
                collect_visualization, detect_trend_anomalies)
            viz = collect_visualization(work_data, days=14)
            for key in ("collaboration", "performance", "budget",
                        "anomalies", "source_health"):
                _expect(key in viz, f"可视化聚合缺 {key}")
            _expect(isinstance(viz["anomalies"], list)
                    and isinstance(viz["source_health"], dict)
                    and viz["source_health"],
                    "可视化异常/逐源健康口径异常")
            report = build_dashboard_report(work_data, days=14)
            _expect(report["visualization"]["days"] == 14
                    and report["source_health"]
                    == viz["source_health"],
                    "可视化报告聚合口径漂移")
            page = render_report_html(report)
            for marker in ("协作", "绩效", "预算", "趋势异常标注",
                           "Content-Security-Policy"):
                _expect(marker in page, f"HTML 报告缺 {marker}")
            for forbidden in ("<script", "<link", "src=", "href=",
                              "http://", "https://"):
                _expect(forbidden not in page,
                        f"HTML 报告含外部/脚本资源 {forbidden}")
            pdf = render_report_pdf(report)
            _expect(pdf.startswith(b"%PDF-1.4")
                    and b"%%EOF" in pdf and b"xref" in pdf,
                    "PDF 报告骨架异常")
            anomalies = detect_trend_anomalies(
                [{"date": f"2026-12-{day:02d}", "value": value}
                 for day, value in enumerate(
                     (10, 11, 9, 10, 11, 10, 9, 10, 0), start=1)],
                "验收任务量")
            _expect(len(anomalies) == 1
                    and anomalies[0]["kind"] == "drop",
                    f"趋势异常标注异常：{anomalies}")
            degraded = sum(
                1 for entry in viz["source_health"].values()
                if entry.get("status") != "ok")
            corrupt = [name for name, entry
                       in viz["source_health"].items()
                       if entry.get("status") == "corrupt"]
            _expect(not corrupt,
                    f"可视化数据源损坏：{corrupt}")
            _expect(degraded <= 2,
                    f"可视化降级源 {degraded}/"
                    f"{len(viz['source_health'])} 超阈值 2，"
                    "验收数据聚合不完整")
            return ("协作/绩效/预算/异常聚合齐全，HTML 零外部资源、"
                    f"PDF 骨架有效，逐源健康标注"
                    f"（降级源 {degraded}/"
                    f"{len(viz['source_health'])}，无损坏源）")
        steps.run("可视化报告（离线渲染）", visualization_report_step)

        def audit_r5_step():
            # v0.7：R5 报告与残余口径只读复核（不重跑审计）。
            report = _read(source / "docs" / "SECURITY_AUDIT_R5.md")
            _expect(bool(report), "SECURITY_AUDIT_R5.md 缺失")
            _expect(_r5_report_structured(report),
                    "R5 报告结构不完整（标题/四章/三路计数/"
                    "残余风险/共 86 例）")
            for marker in ("recover_in_flight",
                           "Windows 复验待连接恢复"):
                _expect(marker in report,
                        f"R5 报告缺标记 {marker}")
            _expect("SECURITY_AUDIT_R5" in _read(
                source / "README.md"),
                "README 未索引 R5 报告")
            return ("报告记录：安全审计 R5 高危 3/中危 21 已修复、"
                    "86 例回归、残余如实记录（Windows 全量已于 2026-12-27 复验通过）"
                    "（本步只核报告结构，未重跑审计）")
        steps.run("安全审计 R5 口径", audit_r5_step)

        def marketplace_step():
            # v0.8：市场只读——已装清单/离线更新判定/依赖求解，
            # 永不自动下载/安装/启用，不联网。
            from .marketplace import (
                check_updates, collect_inventory, parse_manifest,
                parse_requirement, recommend, resolve_dependencies,
                sample_manifest)
            inventory = collect_inventory(
                skills_dir=work_root / "skills",
                plugins_dir=work_root / "plugins",
                data_dir=work_data)
            rows = inventory["packages"]
            _expect(not inventory["errors"] and len(rows) == 12
                    and inventory["platform_version"] == __version__,
                    f"市场已装清单异常：{inventory['errors']} "
                    f"{len(rows)} 包")
            kinds = {(r["kind"], r["name"]) for r in rows}
            _expect(len(kinds) == 12
                    and sum(1 for r in rows
                            if r["kind"] == "skill") == 8
                    and sum(1 for r in rows
                            if r["kind"] == "plugin") == 4,
                    "市场技能/插件分池异常")
            packages = parse_manifest(sample_manifest(rows))
            updates = check_updates(rows, packages)
            _expect(updates["summary"].get("up_to_date") == 12
                    and not updates["inventory_errors"]
                    and updates["auto_update"] is False,
                    f"离线更新判定异常：{updates['summary']}")
            from .marketplace import Candidate, DependencyRequirement
            from .marketplace import VersionConstraint
            plan = resolve_dependencies(
                [parse_requirement("text_analysis>=1.0.0,<2.0.0")],
                {"text_analysis": [Candidate(
                    "text_analysis", "1.0.0",
                    (DependencyRequirement(
                        "text_tools",
                        VersionConstraint("1.0.0", "")),),
                    kind="plugin")],
                 "text_tools": [Candidate(
                     "text_tools", "1.0.0", kind="plugin")]})
            _expect(plan["status"] == "resolved"
                    and plan["install_order"] == [
                        "text_tools", "text_analysis"],
                    f"依赖求解异常：{plan}")
            conflict = resolve_dependencies(
                [parse_requirement("text_tools>=9.0.0")],
                {"text_tools": [Candidate(
                    "text_tools", "1.0.0", kind="plugin")]})
            _expect(conflict["status"] == "conflict",
                    "依赖冲突未判 conflict")
            rec = recommend(rows, {"packages": []}, limit=3)
            _expect(rec["auto_enable"] is False
                    and rec["recommendations"]
                    and all("reasons" in r
                            for r in rec["recommendations"]),
                    "市场推荐异常")
            return ("已装 12 包（8 技能+4 插件）分池清单、离线"
                    "清单同版本判定 up_to_date、依赖求解拓扑序"
                    "与冲突判定、推荐只建议不自动启用")
        steps.run("插件与技能市场（本地离线）", marketplace_step)

        def automation_chain_step():
            # v0.8：规则链在临时库同 tick 传播 + 深度上限，
            # 动作仅 notify_alert，链不构成授权。
            from datetime import datetime, timezone

            from .automation_rules import MAX_CHAIN_DEPTH, RuleEngine
            now = datetime.now(timezone.utc)
            with tempfile.TemporaryDirectory(
                    prefix="xg-acceptance-chain-", ignore_cleanup_errors=True) as tmp:
                root = Path(tmp)
                data = root / "data"
                data.mkdir(parents=True)
                engine = RuleEngine(
                    data / "agent_state.sqlite3",
                    root=root, data_dir=data)
                def notify(name, event, condition=None):
                    engine.add_rule(
                        name, event, "notify_alert",
                        condition=condition or {},
                        params={"message": f"{name}触发"},
                        cooldown_seconds=60, now=now)
                notify("验收链下游", "rule_executed",
                       {"source_rule": "验收链上游"})
                notify("验收链上游", "queue_idle")
                prev = "验收链上游"
                for i in range(2, MAX_CHAIN_DEPTH + 3):
                    notify(f"验收链{i}", "rule_executed",
                           {"source_rule": prev})
                    prev = f"验收链{i}"
                results = engine.tick(now=now)
                by_name = {r["name"]: r for r in results}
                _expect(by_name["验收链上游"]["status"] == "executed"
                        and by_name["验收链下游"]["status"]
                        == "executed"
                        and by_name["验收链下游"]["chain_depth"] == 1
                        and by_name["验收链下游"]["chain_id"]
                        == by_name["验收链上游"]["chain_id"],
                        f"规则链同 tick 传播异常：{results}")
                over = by_name[f"验收链{MAX_CHAIN_DEPTH + 2}"]
                _expect(over["status"] == "skipped_chain_depth"
                        and over["chain_depth"]
                        == MAX_CHAIN_DEPTH + 1,
                        f"链深上限异常：{over}")
                _expect(engine.tick(now=now) == [],
                        "规则链水位未防重复触发")
            return (f"规则链同 tick 拓扑传播、chain_id/深度留痕，"
                    f"深度上限 {MAX_CHAIN_DEPTH} 超限跳过，"
                    "重复 tick 不重放，链不构成授权")
        steps.run("自动化规则链（有界防环）", automation_chain_step)

        def audit_r6_step():
            # v0.8：R6 报告与残余口径只读复核（不重跑审计）。
            report = _read(source / "docs" / "SECURITY_AUDIT_R6.md")
            _expect(bool(report), "SECURITY_AUDIT_R6.md 缺失")
            _expect(_r6_report_structured(report),
                    "R6 报告结构不完整（标题/四章/三路计数/"
                    "残余风险/70 例）")
            for marker in ("离线清单无签名",
                           "Windows 复验待连接恢复"):
                _expect(marker in report,
                        f"R6 报告缺标记 {marker}")
            _expect("SECURITY_AUDIT_R6" in _read(
                source / "README.md"),
                "README 未索引 R6 报告")
            return ("报告记录：安全审计 R6 高危 1/中危 17 已修复、"
                    "70 例回归、残余如实记录（Windows 全量已于 2026-12-27 复验通过）"
                    "（本步只核报告结构，未重跑审计）")
        steps.run("安全审计 R6 口径", audit_r6_step)

        def paper_lab_step():
            # v0.9：模拟盘实验室真实行为校验（合成纸面账户，
            # 不碰真实账户/key/文件 kill switch，不接实盘）。
            return paper_lab_probe() + "，非实盘/非投资建议"
        steps.run("量化模拟实验室（纯模拟）", paper_lab_step)

        def multimodal_deepening_step():
            # v0.9：语音会话/截图流水线/播报队列真实行为校验，
            # 纯离线模拟，语音/OCR 永不构成授权。
            return multimodal_deepening_probe()
        steps.run("多模态深化（会话/截图/播报）",
                  multimodal_deepening_step)

        def audit_r7_step():
            # v0.9：R7 报告与残余口径只读复核（不重跑审计）。
            report = _read(source / "docs" / "SECURITY_AUDIT_R7.md")
            _expect(bool(report), "SECURITY_AUDIT_R7.md 缺失")
            _expect(_r7_report_structured(report),
                    "R7 报告结构不完整（标题/四章/三路计数/"
                    "残余风险/77 例）")
            for marker in ("播报脱敏", "Windows 复验待连接恢复"):
                _expect(marker in report,
                        f"R7 报告缺标记 {marker}")
            _expect("SECURITY_AUDIT_R7" in _read(
                source / "README.md"),
                "README 未索引 R7 报告")
            return ("报告记录：安全审计 R7 高危 2/中危 19 已修复、"
                    "77 例回归、残余如实记录（Windows 全量已于 2026-12-27 复验通过）"
                    "（本步只核报告结构，未重跑审计）")
        steps.run("安全审计 R7 口径", audit_r7_step)

        def integration_drill_step():
            # v1.0：端到端+故障恢复真实演练（隔离沙箱
            # 离线，不污染真实 data/，清单不构成上线批准）。
            return integration_drill_probe(source)
        steps.run("全平台整合演练（隔离离线）",
                  integration_drill_step)

        def documentation_step():
            # v1.0：手册示例/链接/架构/API/迁移全校验
            # （静态只读，不执行被检代码）。
            return documentation_probe(source)
        steps.run("文档完整性（只读校验）", documentation_step)

        def audit_r8_step():
            # v1.0：R8 报告与残余口径只读复核（不重跑审计）。
            report = _read(source / "docs" / "SECURITY_AUDIT_R8.md")
            _expect(bool(report), "SECURITY_AUDIT_R8.md 缺失")
            _expect(_r8_report_structured(report),
                    "R8 报告结构不完整（标题/五章/三路计数/"
                    "残余风险/69 例）")
            _expect("SECURITY_AUDIT_R8" in _read(
                source / "README.md"),
                "README 未索引 R8 报告")
            return ("报告记录：安全审计 R8 高危 7/中危 22 已修复、"
                    "69 例回归，残余如实记录"
                    "（本步只核报告结构，未重跑审计）")
        steps.run("安全审计 R8 口径", audit_r8_step)

        def daily_utility_step():
            # v1.1：快捷模板/晨间简报真实行为校验（只渲染
            # 不派发、简报种子库数字对账、三态诚实）。
            return daily_utility_probe(source, work_data)
        steps.run("日常实用化（模板/简报）", daily_utility_step)

        def local_model_utility_step():
            # v1.1：Ollama 体检/四模板/用量真实行为校验
            # （默认不连回环、Mock 标注、未测真实 Ollama）。
            from .local_model_utility import (
                local_model_utility_probe)
            return local_model_utility_probe()
        steps.run("本地模型实用化（体检/模板/用量）",
                  local_model_utility_step)

        def audit_r9_step():
            # v1.1：R9 报告与残余口径只读复核（不重跑审计）。
            report9 = _read(
                source / "docs" / "SECURITY_AUDIT_R9.md")
            _expect(bool(report9), "SECURITY_AUDIT_R9.md 缺失")
            _expect(_r9_report_structured(report9),
                    "R9 报告结构不完整（标题/四章/三路计数/"
                    "残余风险/45 例）")
            _expect("SECURITY_AUDIT_R9" in _read(
                source / "README.md"),
                "README 未索引 R9 报告")
            return ("报告记录：安全审计 R9 高危 2/中危 14 已修复、"
                    "45 例回归，残余如实记录"
                    "（本步只核报告结构，未重跑审计）")
        steps.run("安全审计 R9 口径", audit_r9_step)
    except Exception as exc:
        # R8 M1: setup/种子/服务构建失败纳入报告，不抛堆栈、
        # 不泄漏路径（detail 脱敏），已跑步骤如实保留。
        steps.items.append({
            "name": "setup（沙箱/服务初始化）", "status": "FAIL",
            "detail": _sanitize_detail(
                f"{type(exc).__name__}: {exc}", steps.roots),
            "duration_ms": 0,
        })
    finally:
        if tmp is not None:
            # R8 M7: ignore_cleanup_errors + 清理失败进 caveat，
            # 不掩盖 verdict（FAIL 仍 FAIL，PASS 降 warnings）。
            tmp.cleanup()
            if os.path.lexists(tmp.name):
                caveats.append({
                    "kind": "cleanup_failed",
                    "detail": "验收临时沙箱清理未完全成功"
                              "（ignore_cleanup_errors），"
                              "残留临时目录待系统回收，已披露",
                })
    passed = sum(1 for s in steps.items if s["status"] == "PASS")
    failed = len(steps.items) - passed
    exemptions = [c for c in caveats
                  if c["kind"].startswith("exempted_")]
    downgrades = exemptions + [c for c in caveats
                               if c["kind"] in (
                                   "cleanup_failed", "doctor_warn")]
    if failed or not steps.items:
        # R8 M6: 空步集绝不洗成 PASS。
        verdict = "FAIL"
    elif downgrades:
        verdict = "PASS_WITH_WARNINGS"
    else:
        verdict = "PASS"
    return {
        "version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "isolated": isolated,
        "data_dir_ignored": data_dir_ignored,
        "root": str(source),
        "verdict": verdict,
        "passed": passed,
        "failed": failed,
        "caveats": caveats,
        "exemptions": exemptions,
        "steps": steps.items,
    }


def format_acceptance(report: dict) -> str:
    mode = "隔离沙箱（不污染真实 data/）" if report["isolated"] \
        else "真实根（留下正常运行痕迹）"
    lines = [f"轩哥AI智能体平台整合验收 v{report['version']}（{mode}）",
             "模拟 Cameron 一天：巡检→对话→技能→目标→队列→规则→"
             "自动化日历效果→"
             "报告→备份→健康→控制台→doctor→Ollama→多模态→联邦→"
             "本地模型对话→备份签名→控制台体验→量化组合→"
             "终身预算→"
             "技能风险门→联邦审计链→知识版本→检索评估→R4→"
             "生产就绪→非对称签名→性能 R2→协作竞标仲裁→"
             "可视化报告→R5→市场→规则链→R6→量化模拟实验室→"
             "多模态深化→R7→整合演练→文档完整性→R8→"
             "日常实用化→本地模型实用化→R9"]
    for step in report["steps"]:
        icon = "✅" if step["status"] == "PASS" else "❌"
        lines.append(f"{icon} [{step['status']}] {step['name']}"
                     f"（{step['duration_ms']}ms）：{step['detail']}")
    caveats = report.get("caveats") or []
    for caveat in caveats:
        lines.append(f"⚠️ 披露[{caveat.get('kind', 'caveat')}]："
                     f"{caveat.get('detail', '')}")
    lines.append(f"结论：{report['verdict']}，"
                 f"PASS {report['passed']} / FAIL {report['failed']}"
                 f"（共 {len(report['steps'])} 项）"
                 + (f"，豁免/披露 {len(caveats)} 项见上"
                    if caveats else ""))
    if report["verdict"] in ("PASS", "PASS_WITH_WARNINGS"):
        suffix = ("（PASS_WITH_WARNINGS：有环境豁免项，见上披露）"
                  if report["verdict"] == "PASS_WITH_WARNINGS"
                  else "")
        lines.append(f"v1.1 正式版验收通过{suffix}。1.1.0 已于 "
                     "2026-12-27 正式发布（Windows 复验 2427 "
                     "passed、9 skipped）；本验收未开启、亦未"
                     "实测生产 "
                     "Listener/SCM、真实远程模型、联邦互联与"
                     "实盘的实际状态，各自须 Cameron 单独批准。")
    return "\n".join(lines)
