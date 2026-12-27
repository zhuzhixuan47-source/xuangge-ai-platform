"""日常实用化：快捷任务模板库 + 晨间简报（v1.1，离线零成本）。

三件事，全部本地只读/显式本地写，不发网络请求、不连真实
模型、不启动 Listener/SCM、不接实盘：

- **快捷任务模板库**：常用任务一键参数化。内置模板 + 用户
  自定义模板（存 ``data/task_templates.json``，显式 CLI 添加/
  删除，原子写、数量/大小有界、拒绝符号链接）。渲染只生成
  任务文本与路由预览（复用 ``agent_chat.route_task`` 只读
  分类），**永不派发执行**：``dispatch_ready`` 恒 False，
  真正执行仍走对话入口既有安全门（写意图拦截、审批门、
  ticket/审计不变）。参数严格校验：类型/范围/选项/长度、
  控制与双向字符拒绝、路径参数拒绝绝对路径/``..``/密钥类
  文件名，未知参数与缺必填一律 fail-closed。
- **晨间简报**：聚合健康/告警/待审批/队列/目标/任务/调度
  心跳，输出结构化数据（控制台展示）+ Markdown。数据源
  三态诚实标注：``ok``（有数据）/``uninitialized``（库或
  表不存在，尚无记录）/``unavailable``（损坏或不可读，
  数值给 None 不编造 0）。空状态明说「暂无」，不拿示例
  数据充数。简报只读聚合，不确认告警、不做审批决定、
  不推进队列/目标。
- 建议清单为确定性规则（critical 告警→待审批→失败任务→
  调度停滞→日常巡检），只提示不自动执行。
"""
from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import sqlite3
import stat as _stat
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MAX_TEMPLATES_CUSTOM = 100
MAX_TEMPLATE_FILE_BYTES = 256 * 1024
MAX_PROMPT_CHARS = 1000
MAX_TITLE_CHARS = 60
MAX_DESCRIPTION_CHARS = 200
MAX_PARAMS_PER_TEMPLATE = 8
MAX_PARAM_VALUE_CHARS = 200
CUSTOM_TEMPLATE_FILE = "task_templates.json"

_TEMPLATE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
# 路径参数禁区（R9 A-M5 组件级判定）：隐藏组件、密钥/凭据
# token、危险后缀、ADS 冒号、Windows 保留名一律拒绝。
_SECRET_PATH_TOKENS = frozenset({
    "key", "keys", "auth", "credential", "credentials", "secret",
    "secrets", "token", "tokens", "password", "passwd", "pwd",
    "wallet", "seed", "mnemonic", "private", "apikey", "keystore",
    "cert", "certificate", "passphrase",
})
_SECRET_PATH_NAMES = frozenset({
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    "authorized_keys", ".npmrc", ".netrc", ".env", "wallet.dat",
})
_SECRET_PATH_SUFFIXES = (
    ".pem", ".key", ".pfx", ".p12", ".keystore", ".jks",
    ".env", ".npmrc", ".netrc",
)
_WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)})
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]")
_ABS_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s'\"<>|]+|\\\\[^\s'\"<>|]+"
    r"|(?<![\w])/(?:home|Users|tmp|var|etc|root|opt|private|usr"
    r"|mnt|data)/[^\s'\"<>|]*)")
_URL_PARAM_RE = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.\-]*://|www\.)")
_INSTRUCTION_PREFIX_RE = re.compile(
    r"(?i)^(?:运行代码|执行代码|跑代码|run\s+code|删除|写文件"
    r"|写入|修改文件|改代码|改文件|创建文件|新建文件|覆盖"
    r"|编辑文件|生成报告|出报告|写报告|抓取|获取网页|打开网页"
    r"|fetch\b|字数统计|统计字数|提取关键词|关键词提取|情感分析"
    r"|文本摘要|数值统计|数学计算|格式转换|转换格式|跑测试"
    r"|运行测试|run\s+tests?\b|/[a-z][a-z0-9_-]*\b)")
# 路由预览纯只读工具集（R9 A-M4）：其余 execute/planned_only
# 一律标 requires_approval，不把 code.run/web.fetch 洗成只读。
_READONLY_ROUTE_TOOLS = frozenset({
    "project.git_status", "project.system_info",
    "project.read_test_result", "project.grep_files",
    "project.search_files", "project.read_text",
    "project.list_directory", "doc.parse", "data.analyze",
})


class DailyUtilityError(ValueError):
    """模板/简报参数或存储不合法（fail-closed）。"""


def _clean_text(value: object, limit: int) -> str:
    """展示文本清洗：先剥 ANSI 转义，再去控制/双向/零宽并截断。"""
    text = _ANSI_RE.sub("", str(value if value is not None else ""))
    text = "".join(
        ch for ch in text
        if ch == "\n" or (ch.isprintable()
                          and unicodedata.category(ch) != "Cf"))
    return text[:limit]


def _redact_text(value: object, limit: int,
                 roots: tuple = ()) -> str:
    """简报聚合层统一脱敏（R9 A-M2）：密钥形态 + 绝对路径。

    先清洗限长（防超长拖慢正则），再替换已知根路径变体、
    通用绝对路径与密钥赋值形态，最后再截断到 limit。
    """
    text = _clean_text(value, max(limit * 4, limit))
    for root in roots:
        for form in (str(root), str(root).replace("\\", "/"),
                     str(root).replace("/", "\\")):
            if len(form) > 1:
                text = text.replace(form, "<path>")
    text = _ABS_PATH_RE.sub("<path>", text)
    from .local_assistant import redact_secrets
    return redact_secrets(text)[:limit]


def _is_link_path(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    attrs = getattr(info, "st_file_attributes", 0)
    return _stat.S_ISLNK(info.st_mode) or bool(
        attrs & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT",
                        0x400))


def _validate_plain_text(value: object, *, label: str,
                         max_chars: int) -> str:
    if not isinstance(value, str):
        raise DailyUtilityError(f"{label} 必须是字符串")
    text = value.strip()
    if not text:
        raise DailyUtilityError(f"{label} 不能为空")
    if len(text) > max_chars:
        raise DailyUtilityError(f"{label} 超过 {max_chars} 字符上限")
    for ch in text:
        if not ch.isprintable() or unicodedata.category(ch) == "Cf":
            raise DailyUtilityError(
                f"{label} 含控制/双向字符，拒绝")
    return text


# ------------------------------------------------------------ 模板定义
@dataclass(frozen=True)
class TemplateParam:
    """模板参数规格：kind=text|path|keyword|int|choice。"""

    name: str
    label: str
    kind: str = "text"
    required: bool = False
    default: object = None
    choices: tuple = ()
    min_value: int | None = None
    max_value: int | None = None
    max_chars: int = MAX_PARAM_VALUE_CHARS

    def to_dict(self) -> dict:
        return {"name": self.name, "label": self.label,
                "kind": self.kind, "required": self.required,
                "default": self.default,
                "choices": list(self.choices),
                "min_value": self.min_value,
                "max_value": self.max_value,
                "max_chars": self.max_chars}


@dataclass(frozen=True)
class TaskTemplate:
    """快捷任务模板：参数化任务文本 + 风险口径（只渲染不派发）。"""

    template_id: str
    title: str
    category: str
    description: str
    prompt_template: str
    params: tuple = ()
    risk: str = "readonly"      # readonly | approval
    builtin: bool = True

    def to_dict(self) -> dict:
        return {"template_id": self.template_id, "title": self.title,
                "category": self.category,
                "description": self.description,
                "prompt_template": self.prompt_template,
                "params": [p.to_dict() for p in self.params],
                "risk": self.risk, "builtin": self.builtin}


def _p(name, label, **kwargs):
    return TemplateParam(name, label, **kwargs)


BUILTIN_TEMPLATES: tuple[TaskTemplate, ...] = (
    TaskTemplate(
        "morning_briefing", "晨间简报", "日常",
        "聚合健康/告警/待审批/队列/目标生成今日简报"
        "（tools/daily.py briefing 同口径）",
        "生成晨间简报"),
    TaskTemplate(
        "project_inspection", "项目巡检", "日常",
        "只读巡检项目状态并给出问题清单",
        "项目巡检（范围：{scope}）",
        (_p("scope", "巡检范围", kind="choice", default="全部",
            choices=("全部", "结构", "健康", "安全")),)),
    TaskTemplate(
        "health_check", "健康检查", "日常",
        "健康分与问题清单（磁盘/配置/数据库/审计链/告警）",
        "/health"),
    TaskTemplate(
        "status_overview", "状态总览", "日常",
        "平台运行状态总览",
        "/status"),
    TaskTemplate(
        "weekly_report", "生成周报", "报告",
        "汇总最近若干天任务/目标/健康生成周报",
        "生成最近{days}天周报",
        (_p("days", "天数", kind="int", default=7,
            min_value=1, max_value=31),)),
    TaskTemplate(
        "structure_overview", "查看目录结构", "查看",
        "只读查看项目内目录结构",
        "查看 {path} 目录结构",
        (_p("path", "目录", kind="path", default="src"),)),
    TaskTemplate(
        "code_search", "代码关键词搜索", "查看",
        "在项目内 grep 关键词（只读）",
        "grep 关键词「{keyword}」在 {path}",
        (_p("keyword", "关键词", kind="keyword", required=True),
         _p("path", "目录", kind="path", default="src"))),
    TaskTemplate(
        "document_summary", "文档摘要", "查看",
        "解析文档结构并摘要（只读，不改原文）",
        "解析 {path} 文档结构",
        (_p("path", "文档路径", kind="path",
            default="README.md"),)),
    TaskTemplate(
        "knowledge_search", "知识库检索", "查看",
        "在本地知识库检索资料并带引用回答",
        "知识库检索「{keyword}」",
        (_p("keyword", "关键词", kind="keyword", required=True),)),
    TaskTemplate(
        "goal_review", "目标进展", "查看",
        "查看自主目标进展与预算使用",
        "查看自主目标进展"),
    TaskTemplate(
        "queue_review", "队列状态", "查看",
        "查看任务队列排队/执行/失败状态",
        "查看任务队列状态"),
    TaskTemplate(
        "approvals_review", "待审批清单", "查看",
        "查看待审批写请求（只看不批，批准走审批门）",
        "查看待审批写请求"),
    TaskTemplate(
        "backup_check", "备份状态", "运维",
        "检查最近备份与签名状态（只读，不创建/不恢复）",
        "检查最近备份状态"),
    TaskTemplate(
        "report_generate", "生成平台报告", "报告",
        "汇总生成 Markdown 报告，落盘经写审批门",
        "生成报告", risk="approval"),
)


def _validate_param_value(spec: TemplateParam, value: object):
    """单参数校验并归一；不合法 fail-closed 抛错。"""
    if spec.kind == "int":
        if isinstance(value, bool):
            raise DailyUtilityError(
                f"参数 {spec.name} 必须是整数")
        if isinstance(value, str):
            text = value.strip()
            if not re.fullmatch(r"-?\d{1,10}", text):
                raise DailyUtilityError(
                    f"参数 {spec.name} 必须是整数")
            value = int(text)
        if not isinstance(value, int):
            raise DailyUtilityError(
                f"参数 {spec.name} 必须是整数")
        if spec.min_value is not None and value < spec.min_value:
            raise DailyUtilityError(
                f"参数 {spec.name} 不得小于 {spec.min_value}")
        if spec.max_value is not None and value > spec.max_value:
            raise DailyUtilityError(
                f"参数 {spec.name} 不得大于 {spec.max_value}")
        return value
    text = _validate_plain_text(
        value, label=f"参数 {spec.name}",
        max_chars=min(spec.max_chars, MAX_PARAM_VALUE_CHARS))
    # R9 A-M4：参数值禁花括号，杜绝占位符二次展开劫持路由。
    if "{" in text or "}" in text:
        raise DailyUtilityError(
            f"参数 {spec.name} 不得含花括号")
    if spec.kind == "choice":
        if text not in spec.choices:
            raise DailyUtilityError(
                f"参数 {spec.name} 只能是 "
                f"{'/'.join(spec.choices)}")
        return text
    if spec.kind == "path":
        normalized = text.replace("\\", "/")
        lowered = normalized.casefold()
        if lowered.startswith(("/", "~")):
            raise DailyUtilityError(
                f"参数 {spec.name} 只接受项目内相对路径")
        raw_parts = lowered.split("/")
        if any(part in ("", "..") for part in raw_parts):
            raise DailyUtilityError(
                f"参数 {spec.name} 不得含 ..、空段或尾斜杠")
        parts = [p for p in raw_parts if p != "."]
        if not parts:
            raise DailyUtilityError(
                f"参数 {spec.name} 不得为空")
        for part in parts:
            # ADS 冒号（任意段）、Windows 非法字符、尾点/尾空格、
            # 隐藏组件、保留名：组件级全拒绝（R9 A-M5）。
            if (":" in part or any(ch in part for ch in '<>"|?*')
                    or part != part.rstrip(". ")
                    or part.startswith(".")
                    or part.split(".")[0] in _WINDOWS_RESERVED
                    or part in _SECRET_PATH_NAMES
                    or part.endswith(_SECRET_PATH_SUFFIXES)):
                raise DailyUtilityError(
                    f"参数 {spec.name} 指向密钥/隐藏/非法路径，拒绝")
            tokens = [t for t in re.split(r"[-_.]", part) if t]
            if any(t in _SECRET_PATH_TOKENS for t in tokens):
                raise DailyUtilityError(
                    f"参数 {spec.name} 指向密钥/凭据类路径，拒绝")
        return normalized
    if spec.kind in ("keyword", "text"):
        if spec.kind == "keyword" and any(
                ch in text for ch in "「」\"'“”\n"):
            raise DailyUtilityError(
                f"参数 {spec.name} 不得含引号类字符")
        # R9 A-M4：keyword/text 不得塞 URL 或指令前缀劫持路由
        # （如抓取 https://…、运行代码：…、/health 冒充命令）。
        if _URL_PARAM_RE.search(text) \
                or _INSTRUCTION_PREFIX_RE.match(text.strip()):
            raise DailyUtilityError(
                f"参数 {spec.name} 不得含 URL 或指令前缀")
        return text
    return text


def _validate_template_shape(template: TaskTemplate) -> None:
    """模板结构校验（内置与自定义共用，fail-closed）。"""
    if not _TEMPLATE_ID_RE.fullmatch(template.template_id or ""):
        raise DailyUtilityError(
            "template_id 须为小写字母开头的标识符（2-48 字符）")
    _validate_plain_text(template.title, label="模板标题",
                         max_chars=MAX_TITLE_CHARS)
    _validate_plain_text(template.category, label="模板分类",
                         max_chars=20)
    # A-L5：description 与 title 同口径校验（控制/双向字符拒绝）。
    if template.description:
        _validate_plain_text(template.description,
                             label="模板描述",
                             max_chars=MAX_DESCRIPTION_CHARS)
    _validate_plain_text(template.prompt_template,
                         label="模板任务文本",
                         max_chars=MAX_PROMPT_CHARS)
    if template.risk not in ("readonly", "approval"):
        raise DailyUtilityError("模板 risk 只能是 readonly/approval")
    if len(template.params) > MAX_PARAMS_PER_TEMPLATE:
        raise DailyUtilityError("模板参数过多")
    names = [p.name for p in template.params]
    if len(set(names)) != len(names):
        raise DailyUtilityError("模板参数重名")
    for spec in template.params:
        if not _PARAM_NAME_RE.fullmatch(spec.name or ""):
            raise DailyUtilityError(f"参数名不合法：{spec.name}")
        if spec.kind not in ("text", "path", "keyword", "int",
                             "choice"):
            raise DailyUtilityError(f"参数类型不合法：{spec.kind}")
        _validate_plain_text(spec.label, label="参数标签",
                             max_chars=40)
        for choice in spec.choices:
            _validate_plain_text(choice, label="参数选项",
                                 max_chars=MAX_PARAM_VALUE_CHARS)
            if "{" in choice or "}" in choice \
                    or _URL_PARAM_RE.search(choice):
                raise DailyUtilityError("参数选项含花括号/URL，拒绝")
        if spec.default is not None:
            _validate_param_value(spec, spec.default)
    placeholders = set(_PLACEHOLDER_RE.findall(
        template.prompt_template))
    if placeholders != set(names):
        raise DailyUtilityError(
            "模板占位符与参数规格不一致："
            f"占位符 {sorted(placeholders)} / 参数 {sorted(names)}")
    # 残留花括号（未闭合/转义尝试）一律拒绝，避免渲染歧义。
    stripped = _PLACEHOLDER_RE.sub("", template.prompt_template)
    if "{" in stripped or "}" in stripped:
        raise DailyUtilityError("模板任务文本含不合法花括号")


for _builtin in BUILTIN_TEMPLATES:
    _validate_template_shape(_builtin)
del _builtin


# ------------------------------------------------------------ 自定义模板
def _custom_path(data_dir: Path) -> Path:
    return Path(data_dir) / CUSTOM_TEMPLATE_FILE


def _template_from_dict(raw: object) -> TaskTemplate:
    if not isinstance(raw, dict):
        raise DailyUtilityError("自定义模板条目必须是对象")
    allowed = {"template_id", "title", "category", "description",
               "prompt_template", "params", "risk"}
    if set(raw) - allowed:
        raise DailyUtilityError("自定义模板含未知字段")
    if raw.get("params") is not None \
            and not isinstance(raw.get("params"), list):
        raise DailyUtilityError("自定义模板 params 必须是数组")
    params = []
    for item in raw.get("params") or []:
        if not isinstance(item, dict):
            raise DailyUtilityError("自定义模板参数必须是对象")
        p_allowed = {"name", "label", "kind", "required",
                     "default", "choices", "min_value",
                     "max_value", "max_chars"}
        if set(item) - p_allowed:
            raise DailyUtilityError("自定义模板参数含未知字段")
        choices = item.get("choices") or ()
        if not isinstance(choices, (list, tuple)) or any(
                not isinstance(c, str) for c in choices):
            raise DailyUtilityError("自定义模板 choices 不合法")
        params.append(TemplateParam(
            name=str(item.get("name") or ""),
            label=_validate_plain_text(
                item.get("label") or item.get("name") or "",
                label="参数标签", max_chars=40),
            kind=str(item.get("kind") or "text"),
            required=item.get("required") is True,
            default=item.get("default"),
            choices=tuple(choices),
            min_value=item.get("min_value")
            if type(item.get("min_value")) is int else None,
            max_value=item.get("max_value")
            if type(item.get("max_value")) is int else None,
            max_chars=item.get("max_chars")
            if type(item.get("max_chars")) is int
            and 1 <= item["max_chars"] <= MAX_PARAM_VALUE_CHARS
            else MAX_PARAM_VALUE_CHARS))
    template = TaskTemplate(
        template_id=str(raw.get("template_id") or ""),
        title=str(raw.get("title") or ""),
        category=str(raw.get("category") or "自定义"),
        description=str(raw.get("description") or ""),
        prompt_template=str(raw.get("prompt_template") or ""),
        params=tuple(params),
        risk=str(raw.get("risk") or "readonly"),
        builtin=False)
    _validate_template_shape(template)
    return template


def load_custom_templates(data_dir: str | Path) -> list[TaskTemplate]:
    """读自定义模板；文件不存在返回空，损坏/链接 fail-closed。

    R9 A-M6/A-L1：先 stat 查大小再限长读（不全量读入内存），
    data_dir 本身为链接时拒绝，深嵌套 JSON 转 DailyUtilityError。
    """
    data_dir = Path(data_dir)
    if os.path.lexists(data_dir) and _is_link_path(data_dir):
        raise DailyUtilityError("自定义模板目录是链接，拒绝")
    path = _custom_path(data_dir)
    if not os.path.lexists(path):
        return []
    try:
        info = path.lstat()
    except OSError as exc:
        raise DailyUtilityError(
            f"自定义模板不可读 {type(exc).__name__}") from None
    if _is_link_path(path) or not _stat.S_ISREG(info.st_mode):
        raise DailyUtilityError("自定义模板文件是链接/非普通文件，拒绝")
    if info.st_size > MAX_TEMPLATE_FILE_BYTES:
        raise DailyUtilityError("自定义模板文件过大，拒绝")
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
            | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if not _stat.S_ISREG(opened.st_mode) \
                    or opened.st_size > MAX_TEMPLATE_FILE_BYTES:
                raise DailyUtilityError("自定义模板文件过大，拒绝")
            chunks: list[bytes] = []
            remaining = MAX_TEMPLATE_FILE_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65_536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw_bytes = b"".join(chunks)
        finally:
            os.close(fd)
    except DailyUtilityError:
        raise
    except OSError as exc:
        raise DailyUtilityError(
            f"自定义模板不可读 {type(exc).__name__}") from None
    if len(raw_bytes) > MAX_TEMPLATE_FILE_BYTES:
        raise DailyUtilityError("自定义模板文件过大，拒绝")
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise DailyUtilityError("自定义模板文件损坏（非 JSON）") \
            from None
    if not isinstance(payload, dict) \
            or set(payload) - {"version", "templates"} \
            or not isinstance(payload.get("templates"), list):
        raise DailyUtilityError("自定义模板文件结构不合法")
    if len(payload["templates"]) > MAX_TEMPLATES_CUSTOM:
        raise DailyUtilityError("自定义模板数量超上限")
    try:
        templates = [_template_from_dict(item)
                     for item in payload["templates"]]
    except RecursionError:
        raise DailyUtilityError(
            "自定义模板嵌套过深，拒绝") from None
    ids = [t.template_id for t in templates]
    if len(set(ids)) != len(ids):
        raise DailyUtilityError("自定义模板 id 重复")
    builtin_ids = {t.template_id for t in BUILTIN_TEMPLATES}
    if builtin_ids & set(ids):
        raise DailyUtilityError("自定义模板 id 与内置模板冲突")
    return templates


def _save_custom_templates(data_dir: Path,
                           templates: list[TaskTemplate]) -> None:
    if os.path.lexists(data_dir) and _is_link_path(data_dir):
        raise DailyUtilityError("自定义模板目录是链接，拒绝写")
    path = _custom_path(data_dir)
    if os.path.lexists(path) and (_is_link_path(path)
                                  or not path.is_file()):
        raise DailyUtilityError("自定义模板文件是链接/非普通文件，拒绝写")
    data_dir.mkdir(parents=True, exist_ok=True)
    if _is_link_path(data_dir):
        raise DailyUtilityError("自定义模板目录是链接，拒绝写")
    payload = {"version": 1,
               "templates": [{k: v for k, v in t.to_dict().items()
                              if k != "builtin"}
                             for t in templates]}
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(text.encode("utf-8")) > MAX_TEMPLATE_FILE_BYTES:
        raise DailyUtilityError("自定义模板文件过大，拒绝写")
    # A-L1：tmp 唯一名（不可预测），O_EXCL 创建防预置链接劫持。
    tmp = path.with_name(
        f".{path.name}.{_secrets.token_hex(8)}.tmp")
    try:
        with open(tmp, "x", encoding="utf-8") as handle:
            handle.write(text)
        if _is_link_path(data_dir) or (
                os.path.lexists(path) and _is_link_path(path)):
            raise DailyUtilityError(
                "自定义模板目标变为链接，拒绝写")
        os.replace(tmp, path)
    except DailyUtilityError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise DailyUtilityError(
            f"自定义模板写入失败 {type(exc).__name__}") from None


def add_custom_template(data_dir: str | Path,
                        template: TaskTemplate) -> TaskTemplate:
    """显式添加自定义模板（不覆盖内置/已有，fail-closed）。"""
    data_dir = Path(data_dir)
    template = TaskTemplate(
        template.template_id, template.title, template.category,
        template.description, template.prompt_template,
        tuple(template.params), template.risk, builtin=False)
    _validate_template_shape(template)
    if template.template_id in {t.template_id
                                for t in BUILTIN_TEMPLATES}:
        raise DailyUtilityError("template_id 与内置模板冲突")
    existing = load_custom_templates(data_dir)
    if template.template_id in {t.template_id for t in existing}:
        raise DailyUtilityError("template_id 已存在，先删除再添加")
    if len(existing) >= MAX_TEMPLATES_CUSTOM:
        raise DailyUtilityError("自定义模板数量已达上限")
    _save_custom_templates(data_dir, existing + [template])
    return template


def remove_custom_template(data_dir: str | Path,
                           template_id: str) -> bool:
    """删除自定义模板；内置模板不可删，不存在返回 False。"""
    data_dir = Path(data_dir)
    if template_id in {t.template_id for t in BUILTIN_TEMPLATES}:
        raise DailyUtilityError("内置模板不可删除")
    existing = load_custom_templates(data_dir)
    kept = [t for t in existing if t.template_id != template_id]
    if len(kept) == len(existing):
        return False
    _save_custom_templates(data_dir, kept)
    return True


def list_templates(data_dir: str | Path | None = None, *,
                   category: str | None = None) -> dict:
    """模板库列表：内置 + 自定义（自定义损坏如实报错不静默）。"""
    custom: list[TaskTemplate] = []
    custom_error = None
    if data_dir is not None:
        try:
            custom = load_custom_templates(Path(data_dir))
        except DailyUtilityError as exc:
            custom_error = str(exc)
    templates = list(BUILTIN_TEMPLATES) + custom
    if category:
        templates = [t for t in templates
                     if t.category == category]
    return {"templates": [t.to_dict() for t in templates],
            "builtin_count": len(BUILTIN_TEMPLATES),
            "custom_count": len(custom),
            "custom_error": custom_error,
            "categories": sorted({t.category for t in templates})}


def get_template(template_id: str,
                 data_dir: str | Path | None = None) -> TaskTemplate:
    for template in BUILTIN_TEMPLATES:
        if template.template_id == template_id:
            return template
    if data_dir is not None:
        for template in load_custom_templates(Path(data_dir)):
            if template.template_id == template_id:
                return template
    raise DailyUtilityError(f"模板不存在：{template_id}")


def render_template(template_id: str,
                    params: dict | None = None, *,
                    data_dir: str | Path | None = None) -> dict:
    """一键参数化渲染：只生成任务文本+路由预览，永不派发。

    路由预览复用对话入口只读分类；写意图/报告类标
    requires_approval，真正执行仍走对话入口安全门。
    """
    template = get_template(template_id, data_dir)
    supplied = dict(params or {})
    specs = {p.name: p for p in template.params}
    unknown = set(supplied) - set(specs)
    if unknown:
        raise DailyUtilityError(
            f"未知参数：{'、'.join(sorted(unknown))}")
    values: dict[str, object] = {}
    for name, spec in specs.items():
        if name in supplied and supplied[name] not in (None, ""):
            values[name] = _validate_param_value(spec,
                                                 supplied[name])
        elif spec.default is not None:
            values[name] = _validate_param_value(spec, spec.default)
        elif spec.required:
            raise DailyUtilityError(f"缺必填参数：{name}")
        else:
            values[name] = ""
    # R9 A-M4：单遍渲染，参数值永不被二次展开。
    prompt = _PLACEHOLDER_RE.sub(
        lambda match: str(values[match.group(1)]),
        template.prompt_template)
    prompt = re.sub(r"\s+", " ", prompt).strip()
    if len(prompt) > MAX_PROMPT_CHARS:
        raise DailyUtilityError("渲染后任务文本过长")
    route = {"action": "unknown", "tool_id": None,
             "domain": None, "routed_agent": None}
    try:
        from .agent_chat import route_task
        routed = route_task(prompt)
        route = {"action": routed.action,
                 "tool_id": routed.tool_id,
                 "domain": routed.domain,
                 "routed_agent": routed.routed_agent}
    except Exception as exc:  # 路由预览失败如实标注，不洗成只读
        route["error"] = type(exc).__name__
    # R9 A-M4：非纯只读路由（code.run/web.fetch/插件/规划/
    # 写意图/报告/未知/路由失败）一律标需审批，不洗成只读。
    requires_approval = (
        template.risk == "approval"
        or "error" in route
        or route["action"] in ("blocked_write", "report",
                               "planned_only", "unknown")
        or (route["action"] == "execute"
            and route["tool_id"] not in _READONLY_ROUTE_TOOLS))
    return {"template_id": template.template_id,
            "title": template.title,
            "category": template.category,
            "risk": template.risk,
            "builtin": template.builtin,
            "params": values,
            "prompt": prompt,
            "route_preview": route,
            "requires_approval": requires_approval,
            "dispatch_ready": False,
            "note": "仅渲染任务文本，未派发执行；执行请交对话入口，"
                    "写意图/报告仍走审批门。"}


# ------------------------------------------------------------ 晨间简报
def ro_rows_state(db_path: Path, query: str,
                   params: tuple = ()) -> tuple[list[dict] | None, str]:
    """只读查询三态：ok / uninitialized（缺库缺表）/ unavailable。

    A-L1/A-L4：链接库/链接父目录拒绝（unavailable），
    只读连接带 timeout 防锁死挂起。
    """
    db_path = Path(db_path)
    if _is_link_path(db_path) or _is_link_path(db_path.parent):
        return None, "unavailable"
    if not db_path.is_file():
        return None, ("unavailable" if os.path.lexists(db_path)
                      else "uninitialized")
    try:
        from .observability import readonly_uri
        with closing(sqlite3.connect(
                readonly_uri(db_path), uri=True,
                timeout=2.0)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(query, params)], "ok"
    except sqlite3.Error as exc:
        if "no such table" in str(exc).casefold():
            return None, "uninitialized"
        return None, "unavailable"


def _source_state(*states: str) -> str:
    if "unavailable" in states:
        return "unavailable"
    if all(s == "uninitialized" for s in states):
        return "uninitialized"
    return "ok"


def build_morning_briefing(root: Path | None = None,
                           data_dir: Path | None = None, *,
                           now: datetime | None = None,
                           precollected: dict | None = None) -> dict:
    """晨间简报聚合（只读）：健康/告警/审批/队列/目标/任务/调度。

    ``precollected`` 可注入控制台已聚合的 health/alerts/queue/
    approvals/scheduler 避免重复采集；缺项时自行只读采集。
    数据源三态诚实标注，unavailable 时数值 None 不编造。
    """
    root = Path(root) if root else ROOT
    data_dir = Path(data_dir) if data_dir else root / "data"
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.astimezone()
    today = moment.date()
    yesterday = today - timedelta(days=1)
    pre = precollected or {}

    def _safe(fn, fallback):
        try:
            return fn()
        except Exception as exc:
            result = dict(fallback)
            result["error"] = type(exc).__name__
            return result

    from .agent_chat import pending_approvals
    from .observability import collect_alerts, collect_health
    from .scheduler_setup import collect_scheduler_health
    from .task_queue import collect_queue

    # R9 A-M1：fallback 数值 None（不可读不编造 0）。
    health = pre.get("health") or _safe(
        lambda: collect_health(root, data_dir),
        {"score": None, "status": "unknown", "checks": [],
         "issues": []})
    alerts = pre.get("alerts") or _safe(
        lambda: collect_alerts(data_dir),
        {"alerts": [], "unacknowledged": None,
         "critical_unacknowledged": None, "state": "unavailable"})
    queue = pre.get("queue") or _safe(
        lambda: collect_queue(data_dir),
        {"available": False, "counts": {}, "tasks": []})
    approvals = pre.get("approvals") or _safe(
        lambda: pending_approvals(data_dir),
        {"queue_exists": False, "pending": None, "requests": []})
    scheduler = pre.get("scheduler") or _safe(
        lambda: collect_scheduler_health(data_dir, now=moment),
        {"available": False, "status": "unavailable",
         "last_tick_at": None, "stale": False})

    roots = (root, data_dir)

    def _rt(value, limit):
        return _redact_text(value, limit, roots)

    state_db = data_dir / "agent_state.sqlite3"
    task_counts_rows, task_counts_state = ro_rows_state(
        state_db,
        "SELECT substr(created_at, 1, 10) AS day, status, "
        "COUNT(*) AS n FROM agent_tasks "
        "WHERE substr(created_at, 1, 10) IN (?, ?) "
        "GROUP BY day, status",
        (yesterday.isoformat(), today.isoformat()))
    recent_tasks, recent_tasks_state = ro_rows_state(
        state_db,
        "SELECT substr(goal, 1, 160) AS goal, status, verdict, "
        "created_at FROM agent_tasks "
        "ORDER BY created_at DESC LIMIT 5")
    task_state = _source_state(task_counts_state,
                               recent_tasks_state)
    goal_rows, goal_rows_state = ro_rows_state(
        state_db,
        "SELECT substr(title, 1, 160) AS title, status, "
        "steps_used, max_steps, verdict, updated_at "
        "FROM agent_goals ORDER BY updated_at DESC LIMIT 10")
    goal_counts_rows, goal_counts_state = ro_rows_state(
        state_db,
        "SELECT status, COUNT(*) AS n FROM agent_goals "
        "GROUP BY status")
    goal_state = _source_state(goal_rows_state, goal_counts_state)

    def _day_counts(day) -> dict | None:
        if task_state == "unavailable":
            return None
        counts = {"completed": 0, "failed": 0, "total": 0}
        for row in task_counts_rows or []:
            if row["day"] != day.isoformat():
                continue
            counts["total"] += int(row["n"])
            if row["status"] in counts:
                counts[row["status"]] += int(row["n"])
        return counts

    goal_counts = None
    if goal_state != "unavailable":
        # A-L3：status 归并限长+脱敏， distinct 上限防撑爆简报。
        merged: dict[str, int] = {}
        for r in goal_counts_rows or []:
            key = _rt(r["status"], 40) or "unknown"
            merged[key] = merged.get(key, 0) + int(r["n"])
        if len(merged) > 20:
            ranked = sorted(merged.items(),
                            key=lambda item: -item[1])
            goal_counts = dict(ranked[:19])
            goal_counts["其他状态"] = sum(
                n for _k, n in ranked[19:])
        else:
            goal_counts = merged
    # --- 三态归一：error/None 数值一律 unavailable 且数值 None
    alerts_state = alerts.get("state")
    if alerts.get("error") or alerts.get("unacknowledged") is None:
        alerts_state = "unavailable"
    elif alerts_state not in ("ok", "uninitialized",
                              "unavailable"):
        alerts_state = "ok"
    alerts_unack = (None if alerts_state == "unavailable"
                    else alerts.get("unacknowledged"))
    alerts_critical = (None if alerts_state == "unavailable"
                       else alerts.get("critical_unacknowledged"))
    unack = ([] if alerts_state == "unavailable" else
             [a for a in alerts.get("alerts") or []
              if not a.get("acknowledged")])
    queue_counts = queue.get("counts") or {}
    queue_state = ("ok" if queue.get("available")
                   else "unavailable" if queue.get("error")
                   else "uninitialized")
    if approvals.get("error") or approvals.get("pending") is None:
        approvals_state = "unavailable"
        approvals_pending = None
    elif approvals.get("queue_exists"):
        approvals_state = "ok"
        approvals_pending = approvals.get("pending")
    else:
        approvals_state = "uninitialized"
        approvals_pending = 0
    approvals_recent = ([] if approvals_state == "unavailable"
                        else (approvals.get("requests") or [])[:5])
    approvals_truncated = bool(
        approvals.get("truncated")
        or (isinstance(approvals_pending, int)
            and approvals_pending > len(
                approvals.get("requests") or [])))
    if scheduler.get("error") \
            or scheduler.get("status") == "unavailable":
        scheduler_state = "unavailable"
    elif scheduler.get("available"):
        scheduler_state = "ok"
    else:
        scheduler_state = "uninitialized"
    health_state = "unavailable" if health.get("error") else "ok"

    suggestions: list[str] = []
    if alerts_critical:
        suggestions.append(
            f"先处理 {alerts_critical} 条 "
            "critical 未确认告警（消息页/告警中心）")
    elif alerts_unack:
        suggestions.append(
            f"确认 {alerts_unack} 条未确认告警")
    if approvals_pending:
        suggestions.append(
            f"审 {approvals_pending} 条待审批写请求"
            "（批准仅作决定，执行仍由智能体工具一次性完成）")
    today_counts = _day_counts(today)
    yesterday_counts = _day_counts(yesterday)
    if yesterday_counts and yesterday_counts["failed"]:
        suggestions.append(
            f"复盘昨日 {yesterday_counts['failed']} 个失败任务")
    if scheduler_state == "ok" and scheduler.get("stale"):
        suggestions.append("调度心跳已停滞，检查 Windows 计划任务")
    if health.get("status") in ("degraded", "critical"):
        suggestions.append("健康分偏低，先看健康检查问题清单")
    unavailable_sources = [
        name for name, state in (
            ("alerts", alerts_state),
            ("approvals", approvals_state),
            ("scheduler", scheduler_state),
            ("queue", queue_state), ("tasks", task_state),
            ("goals", goal_state), ("health", health_state))
        if state == "unavailable"]
    if unavailable_sources:
        suggestions.append(
            "部分数据源不可读（"
            + "、".join(unavailable_sources)
            + "），先跑 doctor 复查，不按 0 处理")
    if not suggestions:
        suggestions.append("状态平稳，可跑「项目巡检」模板开工")

    hour = moment.hour
    greeting = ("早上好" if 5 <= hour < 12 else
                "下午好" if 12 <= hour < 18 else "晚上好")
    # R9 A-M2：聚合层所有文本统一密钥/路径脱敏后再进
    # Markdown/JSON/落盘，status/severity/verdict 同口径。
    return {
        "generated_at": moment.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "date": today.isoformat(),
        "greeting": f"{greeting}，兄弟！",
        "health": {"score": (None if health_state == "unavailable"
                             else health.get("score")),
                   "status": _rt(health.get("status"), 40)
                   or "unknown",
                   "issues": [
                       {"name": _rt(i.get("name"), 80),
                        "status": _rt(i.get("status"), 40),
                        "detail": _rt(i.get("detail"), 200)}
                       for i in (health.get("issues") or [])[:5]]
                   if health_state != "unavailable" else []},
        "alerts": {"unacknowledged": alerts_unack,
                   "critical_unacknowledged": alerts_critical,
                   "truncated": bool(alerts.get("truncated"))
                   or (isinstance(alerts_unack, int)
                       and alerts_unack > len(unack)),
                   "recent": [
                       {"severity": _rt(a.get("severity"), 40),
                        "source": _rt(a.get("source"), 60),
                        "message": _rt(a.get("message"), 200),
                        "at": _rt(a.get("at"), 60)}
                       for a in unack[:5]]},
        "approvals": {"pending": approvals_pending,
                      "truncated": approvals_truncated,
                      "recent": [
                          {"path": _rt(r.get("path"), 160),
                           "summary": _rt(r.get("summary"), 200)}
                          for r in approvals_recent]},
        "queue": {"counts": queue_counts if queue_state !=
                  "unavailable" else None,
                  "next": [
                      {"title": _rt(t.get("title"), 160),
                       "status": _rt(t.get("status"), 40),
                       "priority": t.get("priority")}
                      for t in (queue.get("tasks") or [])
                      if t.get("status") in ("queued", "running")
                      ][:5]
                  if queue_state != "unavailable" else []},
        "goals": {"counts": goal_counts,
                  "running": (goal_counts or {}).get("running", 0)
                  if goal_counts is not None else None,
                  "recent": [
                      {"title": _rt(g.get("title"), 160),
                       "status": _rt(g.get("status"), 40),
                       "steps_used": g.get("steps_used"),
                       "max_steps": g.get("max_steps"),
                       "verdict": _rt(g.get("verdict"), 40)}
                      for g in (goal_rows or [])[:5]]
                  if goal_state != "unavailable" else []},
        "tasks": {"today": today_counts,
                  "yesterday": yesterday_counts,
                  "recent": [
                      {"goal": _rt(t.get("goal"), 160),
                       "status": _rt(t.get("status"), 40),
                       "verdict": _rt(t.get("verdict"), 40),
                       "created_at": _rt(t.get("created_at"), 60)}
                      for t in (recent_tasks or [])]
                  if task_state != "unavailable" else []},
        "scheduler": {
            "status": ("unavailable"
                       if scheduler_state == "unavailable"
                       else _rt(scheduler.get("status"), 40)
                       or "never"),
            "last_tick_at": (None
                             if scheduler_state == "unavailable"
                             else _rt(scheduler.get(
                                 "last_tick_at"), 60) or None),
            "stale": bool(scheduler.get("stale"))
            if scheduler_state == "ok" else False},
        "suggestions": [_rt(item, 300) for item in suggestions],
        "data_sources": {
            "tasks": task_state,
            "goals": goal_state,
            "queue": queue_state,
            "approvals": approvals_state,
            "scheduler": scheduler_state,
            "health": health_state,
            "alerts": alerts_state,
        },
        "note": "离线只读聚合，未确认告警/未做审批/未推进队列；"
                "uninitialized=尚无记录，unavailable=数据不可读"
                "（数值不编造）。",
    }


def _md_escape(text: object, limit: int = 200) -> str:
    """Markdown 转义（R9 A-M3）：ANSI/控制字符先剥，[]()! 等
    链接/图片/标题/强调语法全中和，<script> 转义不执行。"""
    cleaned = _clean_text(text, limit).replace("\n", " ")
    cleaned = cleaned.replace("\\", "\\\\")
    for ch in ("|", "`", "[", "]", "(", ")", "!", "#", "*", "_",
               "~"):
        cleaned = cleaned.replace(ch, "\\" + ch)
    return cleaned.replace("<", "&lt;").replace(">", "&gt;")


def render_briefing_markdown(briefing: dict) -> str:
    """简报 Markdown 渲染（所有插值转义，空/不可读状态诚实）。"""
    health = briefing["health"]
    alerts = briefing["alerts"]
    approvals = briefing["approvals"]
    queue = briefing["queue"]
    goals = briefing["goals"]
    tasks = briefing["tasks"]
    scheduler = briefing["scheduler"]
    sources = briefing["data_sources"]

    def _num(value) -> str:
        if value is None:
            return "-"
        if isinstance(value, bool) or not isinstance(
                value, (int, float)):
            return _md_escape(value, 40)
        return str(value)

    lines = [f"# 晨间简报 · {_md_escape(briefing['date'], 40)}",
             "",
             f"{_md_escape(briefing['greeting'], 40)}生成时间 "
             f"{_md_escape(briefing['generated_at'], 60)}"
             "（离线只读聚合）。",
             "",
             "## 健康",
             f"- 健康分：{_num(health['score'])}/100"
             f"（{_md_escape(health['status'] or 'unknown', 40)}）"]
    if sources.get("health") == "unavailable":
        lines.append("- 健康数据不可读（unavailable），不编造数字。")
    elif health["issues"]:
        for issue in health["issues"]:
            lines.append(
                f"- ⚠️ {_md_escape(issue['name'], 80)}："
                f"{_md_escape(issue['detail'])}")
    else:
        lines.append("- 无健康问题项。")
    lines += ["", "## 告警与审批"]
    if alerts["unacknowledged"] is None:
        lines.append("- 未确认告警：数据不可读（unavailable），"
                     "不编造数字。")
    else:
        lines.append(
            f"- 未确认告警：{_num(alerts['unacknowledged'])} 条"
            f"（critical "
            f"{_num(alerts['critical_unacknowledged'])}）"
            + ("（仅显示最近条目，总数为准）"
               if alerts.get("truncated") else ""))
        for alert in alerts["recent"]:
            lines.append(
                f"  - [{_md_escape(alert['severity'], 40)}] "
                f"{_md_escape(alert['source'], 60)}："
                f"{_md_escape(alert['message'])}")
        if not alerts["recent"] and not alerts["unacknowledged"]:
            lines.append("  - 暂无未确认告警。")
    if approvals["pending"] is None:
        lines.append("- 待审批写请求：数据不可读（unavailable），"
                     "不编造数字。")
    else:
        lines.append(
            f"- 待审批写请求：{_num(approvals['pending'])} 条"
            + ("（仅显示最近条目，总数为准）"
               if approvals.get("truncated") else ""))
        for request in approvals["recent"]:
            lines.append(
                f"  - {_md_escape(request['path'], 160)}："
                f"{_md_escape(request['summary'])}")
        if not approvals["recent"] and not approvals["pending"]:
            lines.append("  - 审批队列为空。")
    lines += ["", "## 队列与目标"]
    if queue["counts"] is None:
        lines.append("- 任务队列数据不可读（unavailable）。")
    else:
        counts = queue["counts"]
        lines.append(
            f"- 队列：排队 {_num(counts.get('queued', 0))} · "
            f"执行中 {_num(counts.get('running', 0))} · "
            f"已完成 {_num(counts.get('done', 0))} · "
            f"失败 {_num(counts.get('failed', 0))}")
        for item in queue["next"]:
            lines.append(
                f"  - [{_md_escape(item['status'], 40)}] "
                f"{_md_escape(item['title'], 160)}")
        if not queue["next"]:
            lines.append("  - 暂无排队/执行中任务。")
    if goals["counts"] is None:
        lines.append("- 自主目标数据不可读（unavailable）。")
    elif not goals["counts"]:
        lines.append("- 暂无自主目标。")
    else:
        summary = " · ".join(
            f"{_md_escape(status, 40)} {_num(count)}"
            for status, count in sorted(goals["counts"].items()))
        lines.append(f"- 目标：{summary}")
        for goal in goals["recent"]:
            lines.append(
                f"  - [{_md_escape(goal['status'], 40)}] "
                f"{_md_escape(goal['title'], 160)}"
                f"（{_num(goal['steps_used'])}/"
                f"{_num(goal['max_steps'])} 步）")
    lines += ["", "## 任务"]
    if tasks["today"] is None:
        lines.append("- 任务数据不可读（unavailable），不编造数字。")
    else:
        lines.append(
            f"- 今日：完成 {_num(tasks['today']['completed'])} · "
            f"失败 {_num(tasks['today']['failed'])} · "
            f"共 {_num(tasks['today']['total'])}")
        lines.append(
            f"- 昨日：完成 {_num(tasks['yesterday']['completed'])} · "
            f"失败 {_num(tasks['yesterday']['failed'])} · "
            f"共 {_num(tasks['yesterday']['total'])}")
        for task in tasks["recent"]:
            lines.append(
                f"  - [{_md_escape(task['status'], 40)}] "
                f"{_md_escape(task['goal'], 160)}")
        if not tasks["recent"]:
            lines.append("  - 暂无任务记录。")
    if sources.get("scheduler") == "unavailable":
        scheduler_line = "- 状态：数据不可读（unavailable），不编造。"
    else:
        scheduler_line = (
            f"- 状态：{_md_escape(scheduler['status'] or 'never', 40)}"
            + (f"，上次 tick "
               f"{_md_escape(scheduler['last_tick_at'], 60)}"
               if scheduler["last_tick_at"]
               else "（从未 tick，自动调度未挂载，可选）")
            + ("，⚠️ 已停滞" if scheduler["stale"] else ""))
    lines += ["", "## 调度", scheduler_line, "", "## 今日建议"]
    for suggestion in briefing["suggestions"]:
        lines.append(f"- {_md_escape(suggestion, 300)}")
    lines += ["", "---",
              "数据源状态：" + " · ".join(
                  f"{_md_escape(name, 40)}="
                  f"{_md_escape(state, 40)}"
                  for name, state in sources.items())
              + "。uninitialized=尚无记录，"
                "unavailable=不可读（数值不编造）。",
              "简报只读聚合：未确认告警、未做审批决定、"
              "未推进队列/目标。"]
    return "\n".join(lines) + "\n"

def daily_utility_status(data_dir: str | Path | None = None) -> dict:
    """日常实用化状态口径（doctor/验收只读复核用）。"""
    listing = list_templates(data_dir)
    return {"templates_builtin": listing["builtin_count"],
            "templates_custom": listing["custom_count"],
            "custom_error": listing["custom_error"],
            "categories": listing["categories"],
            "dispatch_ready": False,
            "briefing_readonly": True,
            "network": False}
