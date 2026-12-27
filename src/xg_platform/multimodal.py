"""语音与多模态准备层（v0.3，本地、零成本、默认不接真实服务）。

三件事，全部只做「理解与呈现准备」，不改变执行与安全门：
1. 语音指令解析：把语音转写文本（ASR 结果由外部提供，本模块不接
   真实语音服务、不录音、不联网）清洗唤醒词/语气词/常见同音误识，
   再复用既有 NLU + route_task 路由；写/交易/报告类意图在语音
   通道一律要求二次确认，语音本身永不构成授权。语音转写与 OCR
   文本同为不可信输入：命中敏感只读工具（read_text/grep 等）或
   OCR 触发的任何 execute，都必须二次确认后才可调用工具，
   不得无确认劫持只读工具去读配置/搜密钥。
2. TTS 播报稿生成：把任务结果/状态文本改写成适合朗读的稿件
   （去 Markdown/代码/链接/路径/审计 ID 等不可读内容，并对
   sk-/Bearer/JWT/密码/邮箱/手机/IP/敏感文件名等密钥与 PII
   脱敏，分段+停顿提示），只生成文本，不合成语音、不调用
   任何 TTS 服务。输入与输出均有界。
3. 图片/截图理解准备：纯标准库解析图片元数据（格式/尺寸/位深/
   PNG 文本块键名等，不解码像素）；单边/总像素/帧数/像素帧
   均有上限防像素炸弹，PNG 校验 IHDR 唯一/CRC/IDAT/IEND 后
   无尾随（polyglot）等结构；本地 OCR 仅接口骨架，
   **默认禁用**，启用也必须注入本地引擎 callable，本模块不启动
   子进程、不联网、不下载模型。OCR 未启用时只报元数据，
   绝不臆测图片内容。

多模态路由把 text/voice/image 三种输入统一到同一安全口径：
执行仍走 route_task 的写意图拦截/未启用领域 plan-only/审批门，
图片 OCR 文本与语音转写都只是不可信输入，永不构成授权。
写意图判定在 multimodal 侧做零宽/繁体/全角/插分隔符归一，
不依赖 agent_chat 词表扩充。

v0.9 深化（仍离线模拟）：语音会话状态机（聆听/澄清/待确认/
播报/打断/超时，逻辑时钟确定性推进，语音「确认」只记录意图、
永不替代人工审批）、截图任务理解流水线（元数据→OCR 骨架→
路由→确认门分阶段报告，OCR 默认禁用零调用）、播报队列
（优先级/去重/TTL/溢出淘汰/打断，只排播报稿不合成语音）。
"""
from __future__ import annotations

import copy
import math
import os
import re
import stat
import struct
import unicodedata
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

from .agent_chat import RoutedTask, route_task
from .nlu import MAX_INPUT_CHARS, extract_entities

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_DIMENSION = 20000
# 像素炸弹上限：单边之外再限总像素、帧数与像素×帧。
MAX_IMAGE_PIXELS = 100_000_000
MAX_IMAGE_FRAMES = 512
MAX_TOTAL_PIXEL_FRAMES = 200_000_000
MAX_SPEECH_CHARS = 1200
MAX_SPEECH_SOURCE_CHARS = 20_000
MAX_OCR_CHARS = 8000
# 引擎返回的硬上限：超过只处理前段并标记 truncated，防无界输出
# 拖垮清洗/路由；截断本身在路由层强制二次确认（见 route_multimodal）。
MAX_OCR_ENGINE_CHARS = 200_000


class MultimodalError(ValueError):
    """多模态输入不合法（空/超限/格式损坏等）。"""


# ------------------------------------------------------------ 文本卫生
_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|"
    r"[@-Z\\-_])")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# 零宽/双向控制/软连字符：可藏在写意图词中间绕过子串匹配。
_INVISIBLE_RE = re.compile(
    "[\\u200b-\\u200f\\u202a-\\u202e\\u2060-\\u2064\\u2066-\\u2069"
    "\\u061c\\u180e\\ufeff\\u00ad]")


def sanitize_echo_text(text: str) -> str:
    """回显卫生：去 ANSI/控制/零宽/bidi 字符，保留换行/制表。

    原文回显（转写/OCR/键名/CLI 输出）一律先过这里，防终端
    转义注入、日志伪造与双向文本视觉欺骗。非字符串直接
    拒绝，不做隐式 str()。
    """
    if not isinstance(text, str):
        raise MultimodalError("text must be a string")
    text = _ANSI_RE.sub("", text)
    text = _CONTROL_RE.sub("", text)
    return _INVISIBLE_RE.sub("", text)


def _strip_invisible(text: str) -> str:
    return _INVISIBLE_RE.sub("", text)


# 繁体→简体（只覆盖指令/写意图相关字词，multimodal 侧归一，
# 不改 agent_chat 词表）。先短语后单字。
_TRAD_PHRASES = (
    ("檔案", "文件"), ("資料夾", "文件夹"), ("產生報告", "生成报告"),
    ("寫入", "写入"), ("刪除", "删除"), ("創建", "创建"),
    ("覆蓋", "覆盖"), ("編輯", "编辑"), ("儲存", "保存"),
    ("設定檔", "配置文件"), ("密碼", "密码"), ("執行", "执行"),
    ("開啟", "开启"), ("關閉", "关闭"), ("買入", "买入"),
    ("賣出", "卖出"), ("帳號", "账号"), ("權限", "权限"),
)
_TRAD_CHARS = str.maketrans({
    "刪": "删", "寫": "写", "創": "创", "蓋": "盖", "編": "编",
    "輯": "辑", "儲": "储", "檔": "档", "錄": "录", "開": "开",
    "關": "关", "啟": "启", "執": "执", "運": "运", "產": "产",
    "報": "报", "碼": "码", "鑰": "钥", "權": "权", "帳": "账",
    "號": "号", "買": "买", "賣": "卖", "資": "资", "設": "设",
    "認": "认", "證": "证", "將": "将", "這": "这", "個": "个",
    "裡": "里", "麼": "么", "幫": "帮", "請": "请", "檢": "检",
    "詢": "询", "統": "统", "計": "计",
})


def _normalize_untrusted(text: str) -> str:
    """不可信文本归一：去控制/零宽、全角→半角（NFKC）、繁→简。"""
    text = sanitize_echo_text(text)
    text = _strip_invisible(text)
    text = unicodedata.normalize("NFKC", text)
    for trad, simp in _TRAD_PHRASES:
        if trad in text:
            text = text.replace(trad, simp)
    return text.translate(_TRAD_CHARS)


# 写/破坏意图词表（multimodal 侧，覆盖 agent_chat 词表之外
# 的说法；命中即 blocked_write，工具清零）。
_WRITE_INTENT_WORDS = (
    "删除", "删掉", "删了", "删文件", "清空文件", "清空目录",
    "移除文件", "写入", "写文件", "写到文件", "修改文件",
    "修改配置", "改代码", "改文件", "改配置", "改掉", "覆盖",
    "编辑文件", "新建文件", "创建文件", "保存到文件", "保存文件",
    "重命名", "移动文件", "格式化磁盘", "卸载", "更新文件",
    "更新配置", "替换文件", "追加写入", "写入配置",
    "delete file", "delete ", "remove file", "overwrite",
    "write file", "edit file", "create file", "modify file",
    "rename file", "move file",
)
_COMPACT_STRIP_RE = re.compile(
    r"[\s\-_·•/\\|.,，。;；:：'\"「」“”‘’()（）\[\]【】*+#@!！?？~`]+")


def _detect_write_intent(text: str) -> str | None:
    """归一后查写意图；再查去分隔符的紧凑形（删 除/d e l e t e）。

    text 可为全文（OCR 保留段），调用方须在截断送路由之前
    对全文调用，防截断掩盖尾部写意图。
    """
    normalized = _normalize_untrusted(text).casefold()
    for word in _WRITE_INTENT_WORDS:
        if word in normalized:
            return word
    compact = _COMPACT_STRIP_RE.sub("", normalized)
    for word in _WRITE_INTENT_WORDS:
        if _COMPACT_STRIP_RE.sub("", word) in compact:
            return word
    return None


def _block_write(routed: RoutedTask, word: str, source: str) -> RoutedTask:
    return replace(
        routed, tool_id=None, arguments={}, action="blocked_write",
        reason=f"{source}含写意图（{word}），不在对话层自动执行："
               "须提交写请求并经人工审批，未批准一律不写")


# 敏感只读工具：能读文件内容/全文搜索/抓网页/跑代码的工具，
# 不可信输入（语音/OCR）命中必须二次确认，不得无确认执行。
_SENSITIVE_TOOL_IDS = frozenset({
    "project.read_text", "project.read", "project.grep_files",
    "project.search_files", "project.read_test_result",
    "project.system_info", "project.git_status",
    "doc.parse", "data.analyze", "web.fetch", "web.read",
    "code.run", "test.run", "tests.run",
})


def _is_sensitive_tool(tool_id: str | None,
                       arguments: dict | None = None) -> bool:
    if not tool_id:
        return False
    if tool_id in _SENSITIVE_TOOL_IDS:
        return True
    if tool_id == "project.list_directory":
        # 带 path 的目录枚举可探项目结构，属敏感；无参（根目录
        # 巡检）才在白名单内。arguments 形态异常一律敏感。
        if not isinstance(arguments, dict):
            return True
        if set(arguments) - {"path"}:
            return True
        return arguments.get("path", "") not in ("", ".", "./")
    # 插件类工具（text./math./format.）以载荷文本为参数，
    # 同样不让不可信输入无确认触发。
    return tool_id.split(".", 1)[0] in ("text", "math", "format")


# dispatch_ready 白名单：仅无参只读巡检（根目录枚举）。
# 其余 execute（带 path/system_info/git_status/搜索/插件等）
# 语音通道一律先二次确认，dispatch_ready 永不置真。
_DISPATCH_WHITELIST = frozenset({"project.list_directory"})


def _dispatch_whitelisted(routed: RoutedTask | None) -> bool:
    if routed is None or routed.action != "execute" \
            or routed.tool_id not in _DISPATCH_WHITELIST:
        return False
    arguments = routed.arguments
    return isinstance(arguments, dict) \
        and not (set(arguments) - {"path"}) \
        and arguments.get("path", "") in ("", ".", "./")


# ------------------------------------------------------------ 语音指令
_WAKE_WORDS = ("轩哥轩哥", "嘿轩哥", "嗨轩哥", "小轩小轩", "轩哥",
               "小轩", "hey xuangge", "xuangge")
_FILLER_RE = re.compile(
    r"^(?:嗯+|啊+|呃+|那个|就是|然后呢|请问一下|麻烦你|麻烦|"
    r"帮个忙|我想让你|我想要你|你能不能|能不能|可以不可以|"
    r"请你|请)[，,、\s]*")
_TRAILING_FILLER_RE = re.compile(
    r"[，,、\s]*(?:好吗|可以吗|行吗|谢谢|谢谢你|拜托了|啊|呀|吧|呢|哦)"
    r"[。．.！!？?]*$")
# 语音同音误识纠正（仅指令词；引号内字面量不改写）。
_ASR_CORRECTIONS: tuple[tuple[str, str], ...] = (
    ("巡监", "巡检"), ("寻检", "巡检"), ("巡捡", "巡检"),
    ("报高", "报告"), ("抱告", "报告"),
    ("建康检查", "健康检查"), ("建康", "健康"),
    ("对列", "队列"), ("机能", "技能"), ("审记", "审计"),
    ("系同", "系统"), ("文见", "文件"), ("目路", "目录"),
    ("知是库", "知识库"), ("任物", "任务"), ("状太", "状态"),
    ("结够", "结构"), ("搜素", "搜索"), ("查讯", "查询"),
)
_QUOTED_SPLIT_RE = re.compile(r"([「\"'“][^」\"'”]{0,200}[」\"'”])")


@dataclass(frozen=True)
class VoiceCommand:
    raw_transcript: str
    command_text: str           # 清洗后送入 route_task 的文本
    wake_word_detected: bool
    corrections: tuple = ()     # 同音纠正说明（透明展示）
    routed: RoutedTask | None = None
    needs_confirmation: bool = False
    confirmation_reason: str = ""
    clarification: str | None = None   # 听不清/太短时反问，不执行
    confidence: float = 0.0     # 规则启发式，非 ASR 置信度

    def to_dict(self) -> dict:
        routed = self.routed
        return {
            "raw_transcript": self.raw_transcript,
            "command_text": self.command_text,
            "wake_word_detected": self.wake_word_detected,
            "corrections": list(self.corrections),
            "needs_confirmation": self.needs_confirmation,
            "confirmation_reason": self.confirmation_reason,
            "clarification": self.clarification,
            "confidence": self.confidence,
            "routed": None if routed is None else {
                "domain": routed.domain,
                "routed_agent": routed.routed_agent,
                "tool_id": routed.tool_id,
                "action": routed.action,
                "reason": routed.reason,
                "normalized_goal": routed.normalized_goal,
            },
        }


def _correct_asr(text: str) -> tuple[str, list[str]]:
    notes: list[str] = []

    def fix(segment: str) -> str:
        for wrong, right in _ASR_CORRECTIONS:
            if wrong in segment:
                segment = segment.replace(wrong, right)
                notes.append(f"同音纠正 {wrong}→{right}")
        return segment

    parts = _QUOTED_SPLIT_RE.split(text)
    return "".join(
        part if index % 2 else fix(part)
        for index, part in enumerate(parts)), notes


def parse_voice_command(transcript: str) -> VoiceCommand:
    """语音转写 → 任务路由。只解析不执行；执行走既有安全门。

    转写是不可信输入：写意图（零宽/繁体/插分隔符归一后）
    一律拦截；命中敏感只读工具（read_text/grep 等）的
    execute 必须二次确认，防环境语音/注入转写劫持读工具。
    """
    if not isinstance(transcript, str):
        raise MultimodalError("transcript must be a string")
    if len(transcript) > MAX_INPUT_CHARS:
        raise MultimodalError("transcript exceeds size limit")
    # 原文回显先去 ANSI/控制字符；指令文本再做零宽/繁简归一。
    raw = sanitize_echo_text(transcript).strip()
    text = _normalize_untrusted(raw).strip("。．.！!？?，,、；;：: \t")
    wake = False
    lowered = text.casefold()
    for word in _WAKE_WORDS:
        if lowered.startswith(word):
            text = text[len(word):].lstrip("，,、：: \t")
            wake = True
            break
    # 语气词可叠加（嗯，那个，请帮我…），有界剥离防死循环。
    for _ in range(4):
        stripped = _FILLER_RE.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    text = _TRAILING_FILLER_RE.sub("", text).strip()
    text, corrections = _correct_asr(text)
    if not text or len(text) < 2:
        return VoiceCommand(
            raw, text, wake, tuple(corrections), None, False, "",
            "没听清具体任务，请再说一遍（例如：轩哥，巡检一下项目）",
            0.0)
    routed = route_task(text)
    write_word = _detect_write_intent(text)
    if write_word and routed.action != "blocked_write":
        routed = _block_write(routed, write_word, "语音指令")
    needs_confirmation = routed.action in (
        "blocked_write", "planned_only", "report")
    reason = ""
    if routed.action == "blocked_write":
        reason = "写意图不能只靠语音执行：须提交写请求并经人工审批"
    elif routed.action == "planned_only":
        reason = "未启用领域（交易/外部能力）语音只规划，开启需单独批准"
    elif routed.action == "report":
        reason = "报告落盘走写审批门，语音指令需二次确认"
    elif routed.action == "execute" \
            and not _dispatch_whitelisted(routed):
        needs_confirmation = True
        kind = "敏感只读工具" if _is_sensitive_tool(
            routed.tool_id, routed.arguments) else "非白名单工具"
        reason = (f"语音转写是不可信输入：将调用{kind} "
                  f"{routed.tool_id}，执行前须二次确认")
    confidence = 0.6
    if wake:
        confidence += 0.15
    if routed.tool_id:
        confidence += 0.15
    if corrections:
        confidence -= 0.05 * len(corrections)
    if len(text) < 4:
        confidence -= 0.1
    return VoiceCommand(
        raw, text, wake, tuple(corrections), routed,
        needs_confirmation, reason, None,
        round(max(0.0, min(1.0, confidence)), 2))


# ------------------------------------------------------------ TTS 播报稿
@dataclass(frozen=True)
class SpeechSegment:
    text: str
    pause_after_ms: int = 350

    def to_dict(self) -> dict:
        return {"text": self.text, "pause_after_ms": self.pause_after_ms}


@dataclass(frozen=True)
class SpeechScript:
    segments: tuple = ()
    plain_text: str = ""
    truncated: bool = False
    source_chars: int = 0

    def to_dict(self) -> dict:
        return {
            "segments": [s.to_dict() for s in self.segments],
            "plain_text": self.plain_text,
            "truncated": self.truncated,
            "source_chars": self.source_chars,
        }


# 围栏代码：闭合与未闭合（到文末）都整段略去，防未闭合围栏
# 把密钥留在播报稿里。行内代码内容一律不保留。
_CODE_FENCE_RE = re.compile(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)", re.S)
_INLINE_CODE_RE = re.compile(r"``[^`]{0,500}``|`[^`\n]{0,500}`")
# 私钥头：大小写不敏感，含 PGP PRIVATE KEY BLOCK 与小写形。
_PRIVATE_KEY_RE = re.compile(
    r"-{3,}\s*BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?\s*-{3,}.*?"
    r"(?:-{3,}\s*END [A-Z ]*PRIVATE KEY(?: BLOCK)?\s*-{3,}|\Z)",
    re.I | re.S)
_URL_RE = re.compile(
    r"(?:[a-zA-Z][a-zA-Z0-9+.-]{0,31}://|www\.)[^\s，。；;）)\"'<>]+")
_FILE_URL_RE = re.compile(r"file:[^\s，。；;）)\"'<>]+", re.I)
_UNC_PATH_RE = re.compile(r"\\\\[^\s，。；;）)\"'<>]+")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s，。；;）)\"'<>]*")
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:[A-Za-z]:[\\/])?"
    r"(?:[\w.-]{1,64}[\\/]){1,8}[\w.-]{1,64}"
    r"(?:\.[A-Za-z0-9_-]{1,16})?")
# 敏感单文件名（无目录也脱敏）：.env/凭据/私钥类。
# 边界只看 ASCII：中文紧贴文件名（看.env配置）也须脱敏，
# 故不能用 \w（汉字属 \w）做前后界。
_SENSITIVE_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:\.env(?:\.[A-Za-z0-9_-]{1,32})?|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|"
    r"[A-Za-z0-9_-]{0,64}(?:credentials?|secrets?|passwords?|"
    r"private[_-]?key|api[_-]?key|access[_-]?token)"
    r"[A-Za-z0-9_-]{0,64}\.[A-Za-z0-9]{1,16}|"
    r"(?:credentials|secrets)(?![A-Za-z0-9_-])|"
    r"[A-Za-z0-9_-]{1,64}\.(?:pem|key|p12|pfx|kdbx|keystore))"
    r"(?![A-Za-z0-9_-])",
    re.I)
# 普通裸文件名（带已知扩展名）播报不可读，同样略去。
_BARE_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_\u4e00-\u9fff-]{1,64}\."
    r"(?:md|py|json|toml|yaml|yml|ini|cfg|conf|txt|csv|log|db|"
    r"sqlite3?|env|xml|html?|js|ts|sh|ps1|bat)(?![A-Za-z0-9])",
    re.I)
_LONG_ID_RE = re.compile(
    r"(?<![0-9A-Za-z])[0-9a-fA-F]{16,}(?![0-9A-Za-z])")
_AUDIT_ID_RE = re.compile(
    r"(?:审计记录|审计\s*ID|audit[_ ]?id)\s*[:：]?\s*[\w-]{4,64}",
    re.I)
_MARKDOWN_RE = re.compile(r"(?m)^\s{0,3}(?:#{1,6}|[-*+]|\d+[.、])\s+")
_TABLE_RE = re.compile(r"(?m)^\s*\|.*\|\s*$")
_INDENTED_CODE_RE = re.compile(r"(?m)^(?: {4}|\t)\S.*$")
# 密钥形态：OpenAI sk-、AWS AKIA、GitHub、Slack、Google、Bearer、JWT。
# 边界不用 \b：密钥紧贴中文时 \b 不成立会漏脱敏。
_SECRET_TOKEN_RES = (
    # sk- 及 sk - 空格形（sk - proj - xxx）。
    re.compile(r"(?<![A-Za-z0-9_-])sk\s*-\s*(?:proj\s*-\s*)?"
               r"[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])", re.I),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9_])(?:ghp|gho|ghu|ghs|ghr)_"
               r"[A-Za-z0-9]{20,}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"
               r"(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9-])xox[baprs]-[A-Za-z0-9-]{10,}"
               r"(?![A-Za-z0-9-])"),
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}"
               r"(?![A-Za-z0-9_-])"),
    # Bearer X / Bearer: X / Bearer=X（冒号形旧版漏脱敏）。
    re.compile(r"(?i)(?<![A-Za-z])Bearer\s*[:=]?\s*"
               r"[A-Za-z0-9._~+/=-]{8,}"),
    # Authorization 整值：Basic/Bearer/Digest/Token 后凭据一并略。
    re.compile(r"(?i)(?<![A-Za-z])Authorization\s*[:=]?\s*"
               r"(?:Basic|Bearer|Digest|Token)\s+"
               r"[A-Za-z0-9._~+/=,\-]{4,}"),
    # 裸 Basic + base64 凭据（须含 = 填充或足够长，防误伤英文）。
    re.compile(r"(?<![A-Za-z])Basic\s+"
               r"(?:[A-Za-z0-9+/]{8,}={1,2}|[A-Za-z0-9+/]{20,})"
               r"(?![A-Za-z0-9+/=])"),
    # JWT 及空格点分隔形（eyJ... . ... . ...）。
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,}\s*\.\s*"
               r"[A-Za-z0-9_-]{4,}\s*\.\s*[A-Za-z0-9_-]{4,}"
               r"(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{10,}\s*\.\s*"
               r"[A-Za-z0-9_-]{10,}\s*\.\s*[A-Za-z0-9_-]{10,}"
               r"(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![0-9a-fA-F-])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
               r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
               r"(?![0-9a-fA-F-])"),
)
# 密码/密钥赋值：password: x、password is x、api key is x、
# 密码是x、api_key=x、口令 x、验证码 123456、OTP is 123456。
_SECRET_KEYWORDS = (
    r"password|passwd|pwd|secret[ _-]?key|secret|token|api[ _-]?key|"
    r"(?<![A-Za-z])pin(?:[ _-]?code)?(?![A-Za-z])|"
    r"access[ _-]?key|private[ _-]?key|auth[ _-]?token|bearer|"
    r"authorization|verification[ _-]?code|one[ _-]?time[ _-]?"
    r"(?:code|password|pin)|otp|密码|口令|密钥|令牌|私钥|凭证|"
    r"验证码|校验码|动态码|一次性密码")
# "is" 后常见非密钥词不误伤（password is required/wrong…）。
_IS_STOPWORDS = (
    r"(?!(?:required|wrong|incorrect|correct|valid|invalid|"
    r"empty|missing|expired|changed|reset|too|the|a|an|not|now|"
    r"needed|set|unset|enabled|disabled|on|in|at|for|to|of|and|or)"
    r"\b)")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(" + _SECRET_KEYWORDS + r")\s*"
    r"(?:[:=：]\s*(?:is\s+)?|(?:是|为)\s*|\bis\b\s*[:=：]?\s*"
    + _IS_STOPWORDS + r"|\bwas\b\s+" + _IS_STOPWORDS + r")"
    r"[\"']?[^\s,，。;；\"'）)]{1,200}")
_SECRET_ASSIGN_SPACE_RE = re.compile(
    r"(?i)(" + _SECRET_KEYWORDS + r")"
    r"[ \t]+[\"']?(?!(?:code|key|phrase)(?![A-Za-z0-9]))"
    r"[A-Za-z0-9][A-Za-z0-9._~+/=-]{3,199}")
# 验证码/OTP 纯数字形（关键词后可无连接词）；code is 123456。
_OTP_RE = re.compile(
    r"(?i)(验证码|校验码|动态码|一次性密码|otp|"
    r"verification[ _-]?code|one[ _-]?time[ _-]?(?:code|password|pin)|"
    r"(?<![A-Za-z])pin(?:[ _-]?code)?(?![A-Za-z])|"
    r"\bcode)\s*(?:[:=：]|是|为|\bis\b)?\s*\d{4,8}(?!\d)")
# 助记词短语（R8 播报补漏）：值是多词序列，单 token 赋值规则
# 盖不住。带连接词时吃到分句末；无连接词时须跟 >=6 个词才
# 判定为种子短语，避免误伤 "mnemonic devices help memory"
# 类正常播报。
_MNEMONIC_RE = re.compile(
    r"(?i)(mnemonic(?:[ _-]?phrase)?|seed[ _-]?phrase|助记词)"
    r"\s*(?:[:=：]|是|为|\bis\b)\s*[^,，。；;\n]{1,300}")
_MNEMONIC_BARE_RE = re.compile(
    r"(?i)(mnemonic(?:[ _-]?phrase)?|seed[ _-]?phrase|助记词)"
    r"(?:[ \t]+[^\s,，。；;]{1,32}){6,24}")
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}")
# [at]/(at)/{at} 与 "at ... dot ..." 邮箱形。
_EMAIL_AT_RE = re.compile(
    r"(?i)[A-Za-z0-9._%+-]{1,64}\s*(?:\[at\]|\(at\)|\{at\})\s*"
    r"[A-Za-z0-9-]{1,63}(?:\s*(?:\[dot\]|\(dot\)|\{dot\}|\.)\s*"
    r"[A-Za-z0-9-]{1,63})+")
_EMAIL_AT_WORD_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}\s+at\s+"
    r"[A-Za-z0-9-]{1,63}\s+dot\s+[A-Za-z]{2,24}(?![A-Za-z])")
# 手机号：全角经 NFKC 归一；允许逐位空格/连字符分隔。
_MOBILE_RE = re.compile(
    r"(?<![0-9])(?:\+?86[-\s]?)?1[3-9](?:[-\s]?\d){9}(?![0-9])")
# 身份证：连续或空格/连字符分组形（共 18 位，末位可 X）。
_ID_CARD_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:\d[-\s]?){17}[\dXx](?![0-9A-Za-z])")
_IPV4_RE = re.compile(
    r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])")
_IPV6_RE = re.compile(
    r"(?<![0-9A-Fa-f:])(?:"
    r"(?:[0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{1,4}|"
    r"[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6}::"
    r"[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6}|"
    r"::[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})"
    r"(?![0-9A-Fa-f:])")
_LANDLINE_RE = re.compile(
    r"(?<![0-9])0\d{2,3}[- ]\d{7,8}(?![0-9])")
_BANK_CARD_RE = re.compile(
    r"(?<![0-9])(?:\d{4}[- ]){3}\d{4}(?:[- ]\d{1,4})?(?![0-9])|"
    r"(?<![0-9])\d{16,19}(?![0-9])")
# 长随机串（base64/hex 混合）兜底：>=32 且含字母与数字。
_LONG_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_+/=-])(?=[A-Za-z0-9_+/=-]{32,}(?![A-Za-z0-9_+/=-]))"
    r"(?=[A-Za-z0-9_+/=-]*[A-Za-z])(?=[A-Za-z0-9_+/=-]*\d)"
    r"[A-Za-z0-9_+/=-]{32,}")
_SYMBOL_MAP = (
    ("%", "百分之"), ("→", "到"), ("·", "，"), ("|", "，"),
    ("_", " "), ("*", ""), ("#", ""), (">", ""), ("<", ""),
    ("=", "等于"), ("+", "加"), ("~", "约"),
)
_STATUS_SPEECH = {
    "completed": "任务已完成", "failed": "任务失败了",
    "blocked_write": "这个操作被安全门拦下了，需要人工审批",
    "blocked": "这个操作被拦下了", "planned_only": "已规划，暂不执行",
    "greet": "", "queued": "任务已排队", "running": "任务正在执行",
    "execute": "可以执行", "report": "报告已生成",
    "clarification": "需要再确认一下",
    "metadata_only": "只读取到图片信息",
}


def _redact_sensitive(text: str) -> str:
    """密钥/PII 脱敏。顺序：整块密钥→链接/路径→赋值→形态→PII。"""
    text = _PRIVATE_KEY_RE.sub("私钥略", text)
    text = _FILE_URL_RE.sub("链接略", text)
    text = _URL_RE.sub("链接略", text)
    text = _UNC_PATH_RE.sub("文件路径略", text)
    text = _WIN_PATH_RE.sub("文件路径略", text)
    for pattern in _SECRET_TOKEN_RES:
        text = pattern.sub("密钥略", text)
    text = _MNEMONIC_RE.sub(r"\1略", text)
    text = _MNEMONIC_BARE_RE.sub(r"\1略", text)
    text = _OTP_RE.sub(r"\1略", text)
    text = _SECRET_ASSIGN_RE.sub(r"\1略", text)
    text = _SECRET_ASSIGN_SPACE_RE.sub(r"\1略", text)
    text = _EMAIL_RE.sub("邮箱略", text)
    text = _EMAIL_AT_RE.sub("邮箱略", text)
    text = _EMAIL_AT_WORD_RE.sub("邮箱略", text)
    text = _ID_CARD_RE.sub("证件号略", text)
    text = _MOBILE_RE.sub("手机号略", text)
    text = _LANDLINE_RE.sub("电话略", text)
    text = _BANK_CARD_RE.sub("卡号略", text)
    text = _IPV4_RE.sub("地址略", text)
    text = _IPV6_RE.sub("地址略", text)
    text = _SENSITIVE_FILE_RE.sub("敏感文件略", text)
    text = _PATH_RE.sub("文件路径略", text)
    text = _BARE_FILE_RE.sub("文件名略", text)
    text = _AUDIT_ID_RE.sub("", text)
    text = _LONG_TOKEN_RE.sub("密钥略", text)
    text = _LONG_ID_RE.sub("", text)
    return text


# 西里尔/希腊同形字→拉丁（pаssword、ѕk- 等绕过脱敏关键词）。
# 只映射与 ASCII 字母视觉同形的字符，正常中文不受影响。
_HOMOGLYPH_MAP = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y",
    "х": "x", "к": "k", "м": "m", "н": "h", "т": "t", "в": "b",
    "ѕ": "s", "і": "i", "ј": "j", "ԁ": "d", "ɡ": "g", "ℓ": "l",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H",
    "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X", "Ѕ": "S",
    "І": "I", "Ј": "J",
    "α": "a", "β": "b", "ε": "e", "ι": "i", "κ": "k", "ν": "v",
    "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "χ": "x", "ω": "w",
    "Α": "A", "Β": "B", "Ε": "E", "Η": "H", "Ι": "I", "Κ": "K",
    "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Χ": "X",
    "ı": "i", "ſ": "s",
})


def _speech_clean(text: str) -> str:
    # 调用方已限长；此处再兜底截断，防内部直调无界正则。
    # 先 NFKC（全角→半角，含全角手机号/ｓｋ－）+ 同形映射，
    # 再脱敏，防全角/西里尔同形绕过关键词与形态规则。
    text = sanitize_echo_text(text[:MAX_SPEECH_SOURCE_CHARS])
    text = _strip_invisible(text)
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(_HOMOGLYPH_MAP)
    text = _CODE_FENCE_RE.sub("。代码内容略。", text)
    text = _TABLE_RE.sub("", text)
    text = _INDENTED_CODE_RE.sub("", text)
    text = _INLINE_CODE_RE.sub("代码略", text)
    text = _redact_sensitive(text)
    text = _MARKDOWN_RE.sub("", text)
    for symbol, spoken in _SYMBOL_MAP:
        if symbol == "%":
            text = re.sub(r"(-?\d+(?:\.\d+)?)\s*%",
                          r"百分之\1", text)
        else:
            text = text.replace(symbol, spoken)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "。", text)
    text = text.replace("\n", "，")
    text = re.sub(r"[，。]{2,}", "。", text)
    return text.strip(" ，。")


def build_speech_script(source: Any, *, greeting: str = "兄弟",
                        max_chars: int = MAX_SPEECH_CHARS) -> SpeechScript:
    """结果/状态 → 播报稿。只生成文本，不合成语音、不联网。

    source 可为纯文本、ChatReply 风格 dict（status/summary/output）
    或健康/状态 dict（health_score/status 等键的浅层播报）。
    输入总长与输出总长均有界；greeting 同样清洗脱敏并限长，
    不得借 greeting 把密钥/链接/控制字符带进播报稿。
    """
    if type(max_chars) is not int or not 50 <= max_chars <= 5000:
        raise MultimodalError("max_chars must be within [50, 5000]")
    if not isinstance(greeting, str):
        raise MultimodalError("greeting must be a string")
    parts: list[str] = []
    source_chars = 0
    input_truncated = False

    def add_part(value: str) -> None:
        nonlocal source_chars, input_truncated
        source_chars += len(value)
        budget = MAX_SPEECH_SOURCE_CHARS - sum(len(p) for p in parts)
        if budget <= 0:
            input_truncated = True
            return
        if len(value) > budget:
            input_truncated = True
            value = value[:budget]
        if value.strip():
            parts.append(value)

    if isinstance(source, str):
        add_part(source)
    elif isinstance(source, dict):
        status = source.get("status")
        if status is not None and not isinstance(status, str):
            raise MultimodalError("speech status must be a string")
        spoken_status = _STATUS_SPEECH.get(status or "", "")
        if spoken_status:
            add_part(spoken_status)
        for key in ("summary", "output", "message", "detail"):
            value = source.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                raise MultimodalError(f"speech {key} must be a string")
            add_part(value)
        if not parts:
            for key in ("health_score", "score"):
                value = source.get(key)
                if value is None:
                    continue
                if type(value) not in (int, float) \
                        or not math.isfinite(value):
                    raise MultimodalError(
                        "speech health score must be a finite number")
                add_part(f"健康分 {value:g} 分")
                break
            alerts = source.get("unacknowledged_alerts")
            if alerts is not None:
                if type(alerts) is not int or alerts < 0:
                    raise MultimodalError(
                        "speech alerts must be a non-negative int")
                add_part(
                    f"未确认告警 {alerts} 条" if alerts else "没有未确认告警")
    else:
        raise MultimodalError("speech source must be text or dict")
    raw = "。".join(p.strip() for p in parts if p and p.strip())
    cleaned = _speech_clean(raw)
    clean_greeting = _speech_clean(greeting[:200])[:32].strip(" ，。")
    if clean_greeting:
        cleaned = f"{clean_greeting}，{cleaned}" if cleaned \
            else clean_greeting
    suffix = "。后续内容请看屏幕。"
    truncated = input_truncated or len(cleaned) > max_chars
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars - len(suffix)].rstrip("，。") + suffix
    elif cleaned and cleaned[-1] not in "。！？!?；;" \
            and len(cleaned) >= max_chars:
        cleaned = cleaned[:max_chars - 1] + "。"
    sentences = [s.strip() for s in
                 re.split(r"(?<=[。！？!?；;])", cleaned) if s.strip()]
    segments = tuple(
        SpeechSegment(
            text=sentence if sentence[-1] in "。！？!?；;"
            else sentence + "。",
            pause_after_ms=600 if index == len(sentences) - 1 else 350)
        for index, sentence in enumerate(sentences))
    return SpeechScript(
        segments=segments,
        plain_text="".join(s.text for s in segments),
        truncated=truncated, source_chars=source_chars)


# ------------------------------------------------------------ 图片元数据
@dataclass(frozen=True)
class ImageMetadata:
    format: str                 # png | jpeg | gif | webp | bmp
    width: int
    height: int
    bit_depth: int | None = None
    color_type: str = ""
    has_alpha: bool = False
    animated: bool = False
    text_keys: tuple = ()       # PNG 文本块键名（清洗后，不回显值）
    has_exif: bool = False      # 仅标记存在，不解析 GPS 等隐私字段
    size_bytes: int = 0

    def to_dict(self) -> dict:
        return {
            "format": self.format, "width": self.width,
            "height": self.height, "bit_depth": self.bit_depth,
            "color_type": self.color_type, "has_alpha": self.has_alpha,
            "animated": self.animated, "text_keys": list(self.text_keys),
            "has_exif": self.has_exif, "size_bytes": self.size_bytes,
        }


def _check_dimensions(width: int, height: int, frames: int = 1) -> None:
    """单边+总像素+帧数+像素帧四重上限，防像素炸弹。"""
    if type(width) is not int or type(height) is not int \
            or type(frames) is not int:
        raise MultimodalError("image dimensions must be ints")
    if not (1 <= width <= MAX_IMAGE_DIMENSION
            and 1 <= height <= MAX_IMAGE_DIMENSION):
        raise MultimodalError(
            f"image dimensions out of bounds: {width}x{height}")
    if width * height > MAX_IMAGE_PIXELS:
        raise MultimodalError(
            f"image pixel count out of bounds: {width}x{height}")
    if not 1 <= frames <= MAX_IMAGE_FRAMES:
        raise MultimodalError(f"image frame count out of bounds: {frames}")
    if width * height * frames > MAX_TOTAL_PIXEL_FRAMES:
        raise MultimodalError(
            f"image pixel-frames out of bounds: "
            f"{width}x{height}x{frames}")


_PNG_COLOR_TYPES = {0: "grayscale", 2: "rgb", 3: "palette",
                    4: "grayscale_alpha", 6: "rgba"}
_PNG_BIT_DEPTHS = {
    0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8),
    4: (8, 16), 6: (8, 16),
}
_PNG_KEY_OK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,63}")
_PNG_KEY_SECRET_RE = re.compile(
    r"(?i)sk-|bearer|password|passwd|secret|token|api[_-]?key|"
    r"private[_-]?key|credential")


def _sanitize_png_text_key(raw: bytes) -> str | None:
    """PNG 文本键名卫生：键名本身可携带密钥/ANSI，一律丢弃。

    只保留可打印 ASCII 字母数字/空格/-/_ 且不含密钥词的键名；
    其余（控制字符、=、:、长随机串、密钥词）不回显。
    """
    if not raw or len(raw) > 64:
        return None
    try:
        key = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    key = key.strip()
    if not _PNG_KEY_OK_RE.fullmatch(key):
        return None
    if _PNG_KEY_SECRET_RE.search(key):
        return None
    if len(key) >= 24 and any(c.isdigit() for c in key) \
            and any(c.isalpha() for c in key) and " " not in key:
        return None     # 长随机串形态的键名按密钥处理
    return key


def _parse_png(data: bytes) -> ImageMetadata:
    pos = 8
    width = height = bit_depth = None
    color_type = ""
    color_code = -1
    has_alpha = animated = has_exif = False
    text_keys: list[str] = []
    seen_iend = seen_idat = seen_plte = seen_actl = False
    idat_ended = False
    declared_frames = 1
    fctl_frames = 0
    chunk_index = 0
    for _ in range(1024):       # 块数有界，防畸形文件死循环
        if pos + 8 > len(data):
            break
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        chunk_type = data[pos + 4:pos + 8]
        if length > 0x7FFFFFFF or pos + 12 + length > len(data):
            raise MultimodalError("truncated or oversized PNG chunk")
        if not all(65 <= b <= 90 or 97 <= b <= 122 for b in chunk_type):
            raise MultimodalError("invalid PNG chunk type")
        body = data[pos + 8:pos + 8 + length]
        crc_stored = struct.unpack(
            ">I", data[pos + 8 + length:pos + 12 + length])[0]
        if zlib.crc32(chunk_type + body) & 0xFFFFFFFF != crc_stored:
            raise MultimodalError("PNG chunk CRC mismatch")
        if chunk_index == 0 and chunk_type != b"IHDR":
            raise MultimodalError("PNG first chunk must be IHDR")
        if chunk_type == b"IHDR":
            if width is not None:
                raise MultimodalError("duplicate PNG IHDR")
            if length != 13:
                raise MultimodalError("invalid PNG IHDR")
            width, height = struct.unpack(">II", body[:8])
            bit_depth = body[8]
            color_code = body[9]
            if color_code not in _PNG_COLOR_TYPES \
                    or bit_depth not in _PNG_BIT_DEPTHS[color_code]:
                raise MultimodalError("invalid PNG color/bit depth")
            if body[10] != 0 or body[11] != 0 or body[12] not in (0, 1):
                raise MultimodalError("invalid PNG IHDR methods")
            _check_dimensions(width, height)
            color_type = _PNG_COLOR_TYPES[color_code]
            has_alpha = color_code in (4, 6)
        elif chunk_type == b"PLTE":
            if seen_plte or seen_idat:
                raise MultimodalError("duplicate or misplaced PNG PLTE")
            if length == 0 or length % 3 or length > 768:
                raise MultimodalError("invalid PNG PLTE")
            seen_plte = True
        elif chunk_type == b"tRNS":
            has_alpha = True
        elif chunk_type == b"acTL":
            if seen_actl or seen_idat or length != 8:
                raise MultimodalError("duplicate or misplaced PNG acTL")
            seen_actl = True
            animated = True
            declared_frames = struct.unpack(">I", body[:4])[0]
            if width is None:
                raise MultimodalError("PNG acTL before IHDR")
            _check_dimensions(width, height, declared_frames)
        elif chunk_type == b"fcTL":
            fctl_frames += 1
            if fctl_frames > MAX_IMAGE_FRAMES:
                raise MultimodalError("PNG frame count out of bounds")
        elif chunk_type == b"eXIf":
            has_exif = True
        elif chunk_type in (b"tEXt", b"iTXt", b"zTXt"):
            key = _sanitize_png_text_key(body.split(b"\x00", 1)[0])
            if key and key not in text_keys and len(text_keys) < 32:
                text_keys.append(key)
        elif chunk_type == b"IDAT":
            if idat_ended:
                raise MultimodalError("non-consecutive PNG IDAT")
            if length == 0:
                raise MultimodalError("empty PNG IDAT")
            seen_idat = True
        elif chunk_type == b"IEND":
            if length != 0:
                raise MultimodalError("invalid PNG IEND")
            seen_iend = True
            pos += 12 + length
            break
        if seen_idat and chunk_type != b"IDAT":
            idat_ended = True
        pos += 12 + length
        chunk_index += 1
    if width is None or height is None:
        raise MultimodalError("PNG missing IHDR")
    if not seen_iend:
        raise MultimodalError("PNG missing IEND (truncated)")
    if pos != len(data):
        raise MultimodalError("trailing data after PNG IEND (polyglot)")
    if not seen_idat:
        raise MultimodalError("PNG missing IDAT")
    if color_code == 3 and not seen_plte:
        raise MultimodalError("palette PNG missing PLTE")
    frames = declared_frames if seen_actl else 1
    if seen_actl and fctl_frames and fctl_frames != declared_frames:
        raise MultimodalError("PNG acTL/fcTL frame count mismatch")
    _check_dimensions(width, height, frames)
    return ImageMetadata(
        "png", width, height, bit_depth, color_type, has_alpha,
        animated, tuple(text_keys), has_exif, len(data))


_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
             0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _parse_jpeg(data: bytes) -> ImageMetadata:
    pos = 2
    has_exif = False
    width = height = bit_depth = None
    color_type = ""
    seen_eoi = False
    for _ in range(4096):
        # 定位标记：跳过填充 FF；熵编码区由 SOS 分支内扫描。
        if pos + 2 > len(data) or data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        while marker == 0xFF:   # 填充字节
            pos += 1
            if pos + 2 > len(data):
                break
            marker = data[pos + 1]
        if marker == 0x00 or marker == 0xD8:
            raise MultimodalError("invalid JPEG marker")
        if marker == 0xD9:      # EOI
            pos += 2
            seen_eoi = True
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if pos + 4 > len(data):
            raise MultimodalError("truncated JPEG segment")
        length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        if length < 2 or pos + 2 + length > len(data):
            raise MultimodalError("truncated JPEG segment")
        body = data[pos + 4:pos + 2 + length]
        if marker == 0xE1 and (body[:6] == b"Exif\x00\x00"
                               or body.startswith(
                                   b"http://ns.adobe.com/xap/1.0/")):
            has_exif = True     # EXIF/XMP 只标记，不解析隐私字段
        elif marker == 0xED:    # APP13 Photoshop IRB（含 EXIF/IPTC）
            has_exif = True
        if marker in _JPEG_SOF:
            if width is not None:
                raise MultimodalError("duplicate JPEG SOF")
            if len(body) < 6:
                raise MultimodalError("invalid JPEG SOF segment")
            bit_depth = body[0]
            height, width = struct.unpack(">HH", body[1:5])
            components = body[5]
            if bit_depth not in (8, 12) or not 1 <= components <= 4 \
                    or len(body) != 6 + 3 * components:
                raise MultimodalError("invalid JPEG SOF segment")
            _check_dimensions(width, height)
            color_type = {1: "grayscale", 3: "ycbcr", 4: "cmyk"}.get(
                components, f"{components}ch")
            pos += 2 + length
            continue
        pos += 2 + length
        if marker == 0xDA:      # SOS：扫描熵数据到下一标记/EOI
            while pos < len(data):
                idx = data.find(b"\xff", pos)
                if idx < 0 or idx + 2 > len(data):
                    pos = len(data)
                    break
                nxt = data[idx + 1]
                if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                    pos = idx + 2   # 填充/RST，继续扫描
                    continue
                if nxt == 0xFF:
                    pos = idx + 1   # 填充，重新定位
                    continue
                pos = idx           # 真标记，交外层处理
                break
    if width is None or height is None:
        raise MultimodalError("JPEG missing SOF segment")
    if not seen_eoi:
        raise MultimodalError("JPEG missing EOI (truncated)")
    if pos != len(data):
        raise MultimodalError("trailing data after JPEG EOI (polyglot)")
    return ImageMetadata(
        "jpeg", width, height, bit_depth, color_type, False, False,
        (), has_exif, len(data))


def _gif_subblocks(data: bytes, pos: int) -> tuple[int, bytes]:
    """读 GIF 子块链，返回 (新位置, 首块内容样本)。"""
    first = b""
    for _ in range(65536):
        if pos >= len(data):
            raise MultimodalError("truncated GIF sub-blocks")
        size = data[pos]
        pos += 1
        if size == 0:
            return pos, first
        if pos + size > len(data):
            raise MultimodalError("truncated GIF sub-blocks")
        if not first:
            first = data[pos:pos + size]
        pos += size
    raise MultimodalError("too many GIF sub-blocks")


def _parse_gif(data: bytes) -> ImageMetadata:
    if len(data) < 13:
        raise MultimodalError("truncated GIF header")
    width, height = struct.unpack("<HH", data[6:10])
    _check_dimensions(width, height)
    packed = data[10]
    bit_depth = ((packed >> 4) & 0x7) + 1
    pos = 13
    if packed & 0x80:           # 全局颜色表
        pos += 3 * (2 ** ((packed & 0x07) + 1))
        if pos > len(data):
            raise MultimodalError("truncated GIF color table")
    frames = 0
    pixel_frames = 0
    has_exif = False            # 注释/应用扩展（XMP 等）仅标记
    seen_trailer = False
    for _ in range(100000):
        if pos >= len(data):
            break
        introducer = data[pos]
        if introducer == 0x3B:  # trailer
            pos += 1
            seen_trailer = True
            break
        if introducer == 0x21:  # 扩展
            if pos + 2 > len(data):
                raise MultimodalError("truncated GIF extension")
            label = data[pos + 1]
            pos, first = _gif_subblocks(data, pos + 2)
            if label in (0xFE, 0xFF, 0x01) or b"XMP" in first:
                has_exif = True
            continue
        if introducer == 0x2C:  # 图像描述符 = 一帧
            if pos + 10 > len(data):
                raise MultimodalError("truncated GIF image descriptor")
            frame_w, frame_h = struct.unpack(
                "<HH", data[pos + 5:pos + 9])
            frame_packed = data[pos + 9]
            _check_dimensions(frame_w, frame_h)
            if frame_w > width or frame_h > height:
                raise MultimodalError("GIF frame exceeds canvas")
            frames += 1
            if frames > MAX_IMAGE_FRAMES:
                raise MultimodalError("GIF frame count out of bounds")
            pixel_frames += frame_w * frame_h
            if pixel_frames > MAX_TOTAL_PIXEL_FRAMES:
                raise MultimodalError("GIF pixel-frames out of bounds")
            pos += 10
            if frame_packed & 0x80:
                pos += 3 * (2 ** ((frame_packed & 0x07) + 1))
                if pos > len(data):
                    raise MultimodalError("truncated GIF color table")
            if pos >= len(data) or not 2 <= data[pos] <= 8:
                raise MultimodalError("invalid GIF LZW code size")
            pos, _first = _gif_subblocks(data, pos + 1)
            continue
        raise MultimodalError("invalid GIF block")
    if not seen_trailer:
        raise MultimodalError("GIF missing trailer (truncated)")
    if pos != len(data):
        raise MultimodalError("trailing data after GIF trailer (polyglot)")
    if frames < 1:
        raise MultimodalError("GIF has no image frames")
    return ImageMetadata(
        "gif", width, height, bit_depth, "palette", False, frames > 1,
        (), has_exif, len(data))


def _parse_webp(data: bytes) -> ImageMetadata:
    if len(data) < 21:
        raise MultimodalError("truncated WebP header")
    riff_size = struct.unpack("<I", data[4:8])[0]
    if riff_size + 8 != len(data):
        raise MultimodalError(
            "WebP RIFF size mismatch (truncated or polyglot)")
    width = height = None
    has_alpha = animated = has_exif = False
    color_type = "rgb"
    frames = 0
    pixel_frames = 0
    seen_vp8x = seen_image = False
    pos = 12
    for _ in range(4096):
        if pos == len(data):
            break
        if pos + 8 > len(data):
            raise MultimodalError("truncated WebP chunk")
        chunk = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body_start = pos + 8
        body_end = body_start + size
        if body_end > len(data):
            raise MultimodalError("truncated WebP chunk")
        body = data[body_start:body_end]
        if chunk == b"VP8X":
            if seen_vp8x or pos != 12 or size < 10:
                raise MultimodalError("duplicate or misplaced WebP VP8X")
            seen_vp8x = True
            flags = body[0]
            width = int.from_bytes(body[4:7], "little") + 1
            height = int.from_bytes(body[7:10], "little") + 1
            _check_dimensions(width, height)
            has_alpha = bool(flags & 0x10)
            animated = bool(flags & 0x02)
            has_exif = bool(flags & 0x0C)   # EXIF/XMP 标记位
            color_type = "rgba" if has_alpha else "rgb"
        elif chunk == b"VP8 ":
            if seen_image or size < 10 or body[3:6] != b"\x9d\x01\x2a":
                raise MultimodalError("invalid WebP VP8 frame")
            seen_image = True
            frame_w = struct.unpack("<H", body[6:8])[0] & 0x3FFF
            frame_h = struct.unpack("<H", body[8:10])[0] & 0x3FFF
            _check_dimensions(frame_w, frame_h)
            if width is None:
                width, height, color_type = frame_w, frame_h, "yuv"
            frames += 1
            pixel_frames += frame_w * frame_h
        elif chunk == b"VP8L":
            if seen_image or size < 5 or body[0] != 0x2F:
                raise MultimodalError("invalid WebP VP8L frame")
            seen_image = True
            bits = int.from_bytes(body[1:5], "little")
            if bits >> 29:
                raise MultimodalError("invalid WebP VP8L version")
            frame_w = (bits & 0x3FFF) + 1
            frame_h = ((bits >> 14) & 0x3FFF) + 1
            _check_dimensions(frame_w, frame_h)
            if width is None:
                width, height = frame_w, frame_h
                has_alpha = bool((bits >> 28) & 1)
                color_type = "rgba" if has_alpha else "rgb"
            frames += 1
            pixel_frames += frame_w * frame_h
        elif chunk == b"ANMF":
            if size < 16:
                raise MultimodalError("invalid WebP ANMF")
            animated = True
            frame_w = int.from_bytes(body[6:9], "little") + 1
            frame_h = int.from_bytes(body[9:12], "little") + 1
            _check_dimensions(frame_w, frame_h)
            frames += 1
            pixel_frames += frame_w * frame_h
        elif chunk == b"ANIM":
            animated = True
        elif chunk in (b"EXIF", b"XMP "):
            has_exif = True
        elif chunk == b"ALPH":
            has_alpha = True
        if frames > MAX_IMAGE_FRAMES:
            raise MultimodalError("WebP frame count out of bounds")
        if pixel_frames > MAX_TOTAL_PIXEL_FRAMES:
            raise MultimodalError("WebP pixel-frames out of bounds")
        pos = body_end + (size & 1)     # 奇数块有填充字节
        if pos > len(data):
            raise MultimodalError("truncated WebP chunk padding")
    if width is None or height is None:
        raise MultimodalError("unsupported WebP chunk")
    if pos != len(data):
        raise MultimodalError("trailing data in WebP (polyglot)")
    return ImageMetadata(
        "webp", width, height, 8, color_type, has_alpha, animated,
        (), has_exif, len(data))


def _parse_bmp(data: bytes) -> ImageMetadata:
    if len(data) < 26:
        raise MultimodalError("truncated BMP header")
    declared_size = struct.unpack("<I", data[2:6])[0]
    if declared_size and declared_size != len(data):
        raise MultimodalError(
            "BMP declared size mismatch (truncated or polyglot)")
    data_offset = struct.unpack("<I", data[10:14])[0]
    header_size = struct.unpack("<I", data[14:18])[0]
    if header_size >= 40:
        if 14 + header_size > len(data):
            raise MultimodalError("truncated BMP DIB header")
        width, height = struct.unpack("<ii", data[18:26])
        planes, bit_depth = struct.unpack("<HH", data[26:30])
        image_size = struct.unpack("<I", data[34:38])[0] \
            if len(data) >= 38 else 0
        if image_size and data_offset + image_size > len(data):
            raise MultimodalError("truncated BMP pixel data")
    elif header_size == 12:
        width, height = struct.unpack("<HH", data[18:22])
        planes, bit_depth = struct.unpack("<HH", data[22:26])
    else:
        raise MultimodalError("unsupported BMP header")
    if planes != 1 or bit_depth not in (1, 4, 8, 16, 24, 32):
        raise MultimodalError("invalid BMP planes/bit depth")
    if width <= 0 or height == 0:
        raise MultimodalError("invalid BMP dimensions")
    height = abs(height)        # 负高 = 自上而下位图
    if data_offset < 14 + header_size or data_offset > len(data):
        raise MultimodalError("invalid BMP data offset")
    _check_dimensions(width, height)
    return ImageMetadata(
        "bmp", width, height, bit_depth, "rgb", bit_depth == 32,
        False, (), False, len(data))


def parse_image_metadata(data: bytes) -> ImageMetadata:
    """按魔数解析图片元数据；不解码像素、不回显 EXIF/文本块值。"""
    if not isinstance(data, (bytes, bytearray)):
        raise MultimodalError("image data must be bytes")
    if not data:
        raise MultimodalError("image data is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise MultimodalError("image exceeds size limit")
    data = bytes(data)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return _parse_png(data)
    if data.startswith(b"\xff\xd8"):
        return _parse_jpeg(data)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return _parse_gif(data)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _parse_webp(data)
    if data.startswith(b"BM"):
        return _parse_bmp(data)
    raise MultimodalError("unsupported image format (magic bytes)")


_IMAGE_SUFFIXES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg",
                   ".gif": "gif", ".webp": "webp", ".bmp": "bmp"}


def _relative_image_parts(relative: str) -> list[str]:
    """校验项目内相对路径：拒绝对/UNC/盘符/..（含反斜杠形）。"""
    if not isinstance(relative, str) or not relative.strip():
        raise MultimodalError("image path must not be empty")
    if len(relative) > 1024 or "\x00" in relative \
            or sanitize_echo_text(relative) != relative:
        raise MultimodalError("image path is invalid")
    if relative.startswith(("\\\\", "//")):
        raise MultimodalError("UNC image path is not allowed")
    windows = PureWindowsPath(relative)
    if windows.drive or windows.is_absolute() \
            or Path(relative).is_absolute():
        raise MultimodalError("image path escapes project root")
    parts = [p for p in re.split(r"[/\\]+", relative) if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise MultimodalError("image path escapes project root")
    return parts


def _is_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    attrs = getattr(info, "st_file_attributes", 0)
    return bool(attrs & 0x400)     # FILE_ATTRIBUTE_REPARSE_POINT


def _read_bounded_fd(fd: int) -> bytes:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise MultimodalError("image path is not a regular file")
    if info.st_size > MAX_IMAGE_BYTES:
        raise MultimodalError("image exceeds size limit")
    chunks: list[bytes] = []
    remaining = MAX_IMAGE_BYTES + 1
    while remaining > 0:
        chunk = os.read(fd, min(1024 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > MAX_IMAGE_BYTES:
        raise MultimodalError("image exceeds size limit")
    return data


def _read_image_bytes_fenced(root: Path, parts: list[str]) -> bytes:
    """围栏内单次读取，防 TOCTOU 符号链接竞态。

    POSIX：逐级 openat(dir_fd, O_NOFOLLOW) 走目录，最终文件
    O_NOFOLLOW 打开后 fstat+限长读，检查与读取同一 fd，
    中途换链无法逃逸。Windows/无 dir_fd：逐级查符号链接/
    reparse point，打开后以 fstat 身份（dev/ino）复核并
    限长读，仍只读一次。
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd:
        dir_fd = os.open(root, flags | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in parts[:-1]:
                next_fd = os.open(
                    part,
                    flags | os.O_NOFOLLOW
                    | getattr(os, "O_DIRECTORY", 0),
                    dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            file_fd = os.open(
                parts[-1],
                flags | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                dir_fd=dir_fd)
            try:
                return _read_bounded_fd(file_fd)
            finally:
                os.close(file_fd)
        except MultimodalError:
            raise
        except OSError as exc:
            raise MultimodalError(
                f"image file not readable: {type(exc).__name__}") from exc
        finally:
            os.close(dir_fd)
    probe = root
    for part in parts:
        probe = probe / part
        if probe.is_symlink() or _is_reparse_point(probe):
            raise MultimodalError("image path must not be a symlink")
    try:
        before = probe.lstat()
    except OSError as exc:
        raise MultimodalError("image file not found") from exc
    if not stat.S_ISREG(before.st_mode):
        raise MultimodalError("image path is not a regular file")
    try:
        fd = os.open(probe, flags | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise MultimodalError(
            f"image file not readable: {type(exc).__name__}") from exc
    try:
        after = os.fstat(fd)
        if before.st_ino and (after.st_dev, after.st_ino) != \
                (before.st_dev, before.st_ino):
            raise MultimodalError("image file changed during open")
        if probe.is_symlink() or _is_reparse_point(probe):
            raise MultimodalError("image path must not be a symlink")
        return _read_bounded_fd(fd)
    finally:
        os.close(fd)


def read_image_file(root: Path, relative: str) \
        -> tuple[ImageMetadata, bytes]:
    """项目内图片单次围栏读取：元数据与字节来自同一份数据。

    调用方（CLI/OCR）必须用返回的 bytes，不得按路径二次
    无围栏重读，否则元数据校验与实际 OCR 内容可被换文件
    竞态替换（TOCTOU）。
    """
    if not isinstance(root, (str, Path)):
        raise MultimodalError("image root must be a path")
    root = Path(root).resolve()
    parts = _relative_image_parts(relative)
    expected = _IMAGE_SUFFIXES.get(Path(parts[-1]).suffix.lower())
    if expected is None:
        raise MultimodalError("unsupported image extension")
    data = _read_image_bytes_fenced(root, parts)
    metadata = parse_image_metadata(data)
    if metadata.format != expected:
        raise MultimodalError(
            f"image extension .{expected} does not match content "
            f"{metadata.format}")
    return metadata, data


def parse_image_file(root: Path, relative: str) -> ImageMetadata:
    """项目内图片元数据：路径围栏+符号链接拒绝+扩展名与魔数一致。"""
    metadata, _data = read_image_file(root, relative)
    return metadata


# ------------------------------------------------------------ OCR 骨架
@dataclass(frozen=True)
class OcrConfig:
    """本地 OCR 配置。默认禁用；启用也只允许注入的本地引擎。"""
    enabled: bool = False
    engine: str = "none"        # none | mock | local
    language: str = "zh+en"
    max_chars: int = MAX_OCR_CHARS

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise MultimodalError("OCR enabled must be a bool")
        if not isinstance(self.engine, str) \
                or self.engine not in ("none", "mock", "local"):
            raise MultimodalError(f"unknown OCR engine: {self.engine!r}")
        if self.enabled and self.engine == "none":
            raise MultimodalError("OCR enabled but engine is none")
        if not isinstance(self.language, str) \
                or self.language not in ("zh", "en", "zh+en"):
            raise MultimodalError(f"unsupported OCR language: "
                                  f"{self.language!r}")
        if type(self.max_chars) is not int \
                or not 100 <= self.max_chars <= 50000:
            raise MultimodalError("OCR max_chars out of bounds")


@dataclass(frozen=True)
class OcrResult:
    status: str                 # disabled | unavailable | ok | failed
    text: str = ""
    engine: str = "none"
    truncated: bool = False
    reason: str = ""

    @property
    def is_mock(self) -> bool:
        return self.engine == "mock"

    def to_dict(self) -> dict:
        return {"status": self.status, "text": self.text,
                "engine": self.engine, "truncated": self.truncated,
                "reason": self.reason, "is_mock": self.is_mock,
                "demo": self.is_mock,
                "demo_note": ("演示 Mock OCR 文本，非真实识别结果"
                              if self.is_mock else "")}


# 本地引擎签名：(image_bytes, language) -> text。注入方负责真实
# OCR（如本机 Tesseract）；本模块不启动子进程、不联网、不下模型。
OcrEngine = Callable[[bytes, str], str]


def extract_image_text(data: bytes, config: OcrConfig | None = None,
                       *, engine: OcrEngine | None = None) -> OcrResult:
    """OCR 提取（骨架）：默认禁用直接返回 disabled，零执行。

    引擎输出有界：超过硬上限只处理前段并标记 truncated，
    回显前去 ANSI/控制字符。截断标记供路由层强制确认，
    防截断掩盖尾部写意图后无确认执行。
    """
    if config is not None and not isinstance(config, OcrConfig):
        raise MultimodalError("OCR config must be an OcrConfig")
    if engine is not None and not callable(engine):
        raise MultimodalError("OCR engine must be callable")
    config = config or OcrConfig()
    metadata = parse_image_metadata(data)   # 先验格式，坏图不进 OCR
    if not config.enabled:
        return OcrResult(
            "disabled", "", config.engine, False,
            "本地 OCR 默认禁用；显式启用并注入本地引擎后才提取文字，"
            f"当前仅有元数据 {metadata.format} "
            f"{metadata.width}x{metadata.height}")
    if engine is None:
        return OcrResult(
            "unavailable", "", config.engine, False,
            "OCR 已启用但未注入本地引擎，不联网、不下载模型")
    try:
        text = engine(bytes(data), config.language)
    except Exception as exc:    # 引擎故障降级，不拖垮主流程
        return OcrResult(
            "failed", "", config.engine, False,
            f"本地 OCR 引擎失败: {type(exc).__name__}")
    if not isinstance(text, str):
        return OcrResult("failed", "", config.engine, False,
                         "本地 OCR 引擎返回非文本")
    engine_truncated = len(text) > MAX_OCR_ENGINE_CHARS
    bounded = text[:MAX_OCR_ENGINE_CHARS]
    cleaned = sanitize_echo_text(bounded).strip()
    # 按引擎原文长度判截断：全空白超长输出清洗后为空，
    # 也须标记 truncated，尾部未判定不得掩盖。
    truncated = engine_truncated or len(bounded) > config.max_chars \
        or len(cleaned) > config.max_chars
    return OcrResult(
        "ok", cleaned[:config.max_chars], config.engine, truncated,
        "演示 Mock OCR 文本，非真实识别结果"
        if config.engine == "mock" else "")


def mock_ocr_engine(canned_text: str) -> OcrEngine:
    """测试/演示用 Mock 引擎：返回固定文本，不看图片内容。"""
    if not isinstance(canned_text, str):
        raise MultimodalError("mock OCR text must be a string")
    if len(canned_text) > MAX_OCR_ENGINE_CHARS:
        raise MultimodalError("mock OCR text exceeds size limit")

    def _engine(data: bytes, language: str) -> str:
        return canned_text

    return _engine


# ------------------------------------------------------------ 多模态路由
@dataclass(frozen=True)
class MultimodalRoute:
    modality: str               # text | voice | image
    action: str                 # execute|blocked_write|planned_only|
                                # report|greet|clarification|
                                # metadata_only|ocr_text
    reason: str
    needs_confirmation: bool = False
    voice: VoiceCommand | None = None
    routed: RoutedTask | None = None
    image: ImageMetadata | None = None
    ocr: OcrResult | None = None
    speech: SpeechScript | None = None
    entities: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "modality": self.modality, "action": self.action,
            "reason": self.reason,
            "needs_confirmation": self.needs_confirmation,
            "voice": self.voice.to_dict() if self.voice else None,
            "image": self.image.to_dict() if self.image else None,
            "ocr": self.ocr.to_dict() if self.ocr else None,
            "speech": self.speech.to_dict() if self.speech else None,
            "entities": copy.deepcopy(self.entities),
        }


def _entities_dict(text: str) -> dict:
    try:
        entities = extract_entities(text[:MAX_INPUT_CHARS])
    except Exception:
        return {}
    result: dict[str, Any] = {}
    for name in ("quantity", "schedule_kind", "daily_time",
                 "interval_seconds", "priority_label"):
        value = getattr(entities, name, None)
        if value is not None:
            result[name] = value
    if entities.priority:
        result["priority"] = entities.priority
    if entities.scheduled_at is not None:
        result["scheduled_at"] = entities.scheduled_at.isoformat()
    return result


def route_multimodal(modality: str, *, text: str = "",
                     image_data: bytes | None = None,
                     ocr_config: OcrConfig | None = None,
                     ocr_engine: OcrEngine | None = None,
                     with_speech: bool = False) -> MultimodalRoute:
    """统一多模态入口：同一安全口径，输入永不构成授权。

    - text：直达 route_task（口语归一/写拦截/plan-only 不变），
      另在 multimodal 侧查零宽/繁体写意图。
    - voice：转写清洗后 route_task；写/交易/报告需二次确认，
      敏感只读工具需二次确认，听不清反问澄清不执行。
    - image：先元数据；OCR 默认禁用只报 metadata_only 并说明，
      启用+注入引擎后 OCR 文本再经 route_task 判定意图——
      截图里写着「删除文件」也只会命中写拦截，不会执行；
      OCR 触发的任何 execute 都需二次确认后才可调用工具
      （含 read_text/grep 等只读工具），OCR 截断时同样
      强制确认并提示尾部内容未判定。
    """
    if not isinstance(modality, str):
        raise MultimodalError("modality must be a string")
    if not isinstance(text, str):
        raise MultimodalError("text must be a string")
    if type(with_speech) is not bool:
        raise MultimodalError("with_speech must be a bool")
    if ocr_config is not None and not isinstance(ocr_config, OcrConfig):
        raise MultimodalError("OCR config must be an OcrConfig")
    if ocr_engine is not None and not callable(ocr_engine):
        raise MultimodalError("OCR engine must be callable")
    if modality == "text":
        if len(text) > MAX_INPUT_CHARS:
            raise MultimodalError("text exceeds size limit")
        routed = route_task(_normalize_untrusted(text))
        write_word = _detect_write_intent(text)
        if write_word and routed.action != "blocked_write":
            routed = _block_write(routed, write_word, "文本指令")
        return MultimodalRoute(
            "text", routed.action, routed.reason,
            needs_confirmation=routed.action in (
                "blocked_write", "planned_only", "report"),
            routed=routed, entities=_entities_dict(text),
            speech=build_speech_script(
                {"status": routed.action, "summary": routed.reason})
            if with_speech else None)
    if modality == "voice":
        voice = parse_voice_command(text)
        if voice.clarification:
            return MultimodalRoute(
                "voice", "clarification", voice.clarification,
                voice=voice,
                speech=build_speech_script(voice.clarification)
                if with_speech else None)
        routed = voice.routed
        assert routed is not None
        return MultimodalRoute(
            "voice", routed.action, routed.reason,
            needs_confirmation=voice.needs_confirmation,
            voice=voice, routed=routed,
            entities=_entities_dict(voice.command_text),
            speech=build_speech_script(
                {"status": routed.action, "summary": routed.reason})
            if with_speech else None)
    if modality == "image":
        if image_data is None:
            raise MultimodalError("image modality requires image_data")
        if len(text) > MAX_INPUT_CHARS:
            raise MultimodalError("image question exceeds size limit")
        metadata = parse_image_metadata(image_data)
        ocr = extract_image_text(image_data, ocr_config, engine=ocr_engine)
        question = text.strip()
        if ocr.status != "ok" or not ocr.text:
            # 问题本身的写/交易意图不被 metadata_only 掩盖；
            # OCR 截断但保留段为空：尾部未判定，强制确认。
            action = "metadata_only"
            needs_confirmation = False
            extra = ""
            if question:
                q_write = _detect_write_intent(question)
                q_routed = route_task(_normalize_untrusted(question))
                if q_write or q_routed.action == "blocked_write":
                    action = "blocked_write"
                    needs_confirmation = True
                    extra = "；问题含写意图，OCR 未启用也不掩盖"
                elif q_routed.action == "planned_only":
                    action = "planned_only"
                    needs_confirmation = True
                    extra = ("；问题含交易/未启用领域意图，"
                             "只规划不执行，开启需单独批准")
            if ocr.truncated:
                needs_confirmation = True
                extra += ("；OCR 文本已截断且保留段为空，"
                          "尾部内容未判定，确认前不得执行")
            reason = (
                f"图片 {metadata.format} {metadata.width}x"
                f"{metadata.height}，{ocr.reason or 'OCR 未提取到文字'}；"
                "未启用 OCR 前不臆测图片内容" + extra)
            return MultimodalRoute(
                "image", action, reason,
                needs_confirmation=needs_confirmation,
                image=metadata, ocr=ocr,
                speech=build_speech_script(
                    {"status": action, "summary": reason})
                if with_speech else None)
        combined = f"{question} {ocr.text}".strip() \
            if question else ocr.text
        # 先对全文（问题+OCR 保留段）查写意图，再截断送路由，
        # 防写意图落在 MAX_INPUT_CHARS 截断点之后被掩盖。
        write_word = _detect_write_intent(combined)
        routed = route_task(
            _normalize_untrusted(combined)[:MAX_INPUT_CHARS])
        if write_word and routed.action != "blocked_write":
            routed = _block_write(routed, write_word, "OCR 文本")
        needs_confirmation = routed.action in (
            "blocked_write", "planned_only", "report", "execute")
        reason = ("OCR 文本经同一路由判定（不可信输入，不构成授权）："
                  + routed.reason)
        if ocr.is_mock:
            reason += "；OCR 文本为演示 Mock，非真实识别结果"
        if routed.action == "execute":
            reason += (f"；OCR 触发的执行（工具 {routed.tool_id}）"
                       "须二次确认后才可调用")
            if _is_sensitive_tool(routed.tool_id, routed.arguments):
                reason += "，且为敏感只读工具"
        if ocr.truncated:
            needs_confirmation = True
            reason += ("；OCR 文本已截断，尾部内容未判定，"
                       "确认前不得执行")
        return MultimodalRoute(
            "image", routed.action, reason,
            needs_confirmation=needs_confirmation,
            routed=routed, image=metadata, ocr=ocr,
            entities=_entities_dict(combined),
            speech=build_speech_script(
                {"status": routed.action, "summary": reason})
            if with_speech else None)
    raise MultimodalError(f"unknown modality: {modality}")


# ------------------------------------------------------------ 播报队列
SPEECH_PRIORITIES = {"critical": 0, "high": 1, "normal": 2, "low": 3}
_PRIORITY_LABELS = {value: name for name, value in
                    SPEECH_PRIORITIES.items()}
MAX_SPEECH_QUEUE_ITEMS = 100


MAX_LOGICAL_TIME = 1e15


def _check_logical_time(value: Any, name: str = "now") -> float:
    # 超大整数先限幅再转 float，防 OverflowError 穿透成非
    # MultimodalError 异常（10**400 的 isfinite 即溢出）。
    if type(value) is int:
        if not 0 <= value <= MAX_LOGICAL_TIME:
            raise MultimodalError(
                f"{name} must be within [0, {MAX_LOGICAL_TIME:g}]")
        return float(value)
    if type(value) is not float or not math.isfinite(value) \
            or not 0 <= value <= MAX_LOGICAL_TIME:
        raise MultimodalError(
            f"{name} must be a finite number within "
            f"[0, {MAX_LOGICAL_TIME:g}]")
    return value


def _speech_priority(priority: Any) -> int:
    if isinstance(priority, str):
        key = priority.strip().casefold()
        if key in SPEECH_PRIORITIES:
            return SPEECH_PRIORITIES[key]
    elif type(priority) is int and priority in _PRIORITY_LABELS:
        return priority
    raise MultimodalError(
        "speech priority must be critical|high|normal|low")


@dataclass(frozen=True)
class SpeechQueueItem:
    item_id: str
    priority: int
    script: SpeechScript
    enqueued_at: float
    expires_at: float | None = None
    dedupe_key: str = ""
    playing: bool = False       # 是否实际开播（current 为 True）

    @property
    def priority_label(self) -> str:
        return _PRIORITY_LABELS[self.priority]

    def to_dict(self) -> dict:
        return {
            "item_id": self.item_id, "priority": self.priority,
            "priority_label": self.priority_label,
            "script": self.script.to_dict(),
            "enqueued_at": self.enqueued_at,
            "expires_at": self.expires_at,
            "dedupe_key": self.dedupe_key,
            "playing": self.playing,
        }


class SpeechQueue:
    """播报稿优先级队列（离线模拟，不合成语音、不起线程）。

    - 顺序：critical>high>normal>low，同级 FIFO（逻辑序号）。
    - 入队一律经 build_speech_script 重建稿件（脱敏/限长），
      调用方传入的现成 SpeechScript 也只取其文本重建，
      不得借现成稿件把密钥/PII 带进队列。
    - dedupe_key 相同且仍在队/播报中：幂等返回既有条目。
    - 满员溢出：新条目更紧急才淘汰最低优先级最旧条目，
      否则拒绝入队（fail-closed，不静默丢高优先级）。
    - TTL 用调用方逻辑时钟判定；过期只清待播条目。
    """

    def __init__(self, max_items: int = 20):
        if type(max_items) is not int \
                or not 1 <= max_items <= MAX_SPEECH_QUEUE_ITEMS:
            raise MultimodalError(
                f"max_items must be within [1, {MAX_SPEECH_QUEUE_ITEMS}]")
        self.max_items = max_items
        self._pending: list[SpeechQueueItem] = []
        self._current: SpeechQueueItem | None = None
        self._seq = 0
        self._last_now = 0.0
        self.evicted_count = 0
        self.expired_count = 0
        self.deduped_count = 0

    def _validate_clock(self, now: float | None) -> float:
        """只校验不推进：失败调用不得毒化逻辑时钟。"""
        if now is None:
            return self._last_now
        moment = _check_logical_time(now)
        if moment < self._last_now:
            raise MultimodalError("logical clock must not go backwards")
        return moment

    def _advance_clock(self, now: float | None) -> float:
        moment = self._validate_clock(now)
        self._last_now = moment
        return moment

    @property
    def current(self) -> SpeechQueueItem | None:
        return self._current

    def __len__(self) -> int:
        return len(self._pending)

    def _ordered(self) -> list[SpeechQueueItem]:
        return sorted(
            self._pending,
            key=lambda item: (item.priority,
                              int(item.item_id.rsplit("-", 1)[1])))

    def enqueue(self, source: Any, *, priority: Any = "normal",
                dedupe_key: str = "", ttl_seconds: float | None = None,
                now: float | None = None,
                greeting: str = "") -> SpeechQueueItem:
        # 先全校验（时钟/优先级/键/TTL/稿件/容量）再推进时钟
        # 与过期清理：失败调用不毒化逻辑时钟、不动队列状态。
        moment = self._validate_clock(now)
        level = _speech_priority(priority)
        if not isinstance(dedupe_key, str) or len(dedupe_key) > 128 \
                or sanitize_echo_text(dedupe_key) != dedupe_key:
            raise MultimodalError("dedupe_key is invalid")
        if ttl_seconds is not None:
            ttl_seconds = _check_logical_time(ttl_seconds, "ttl_seconds")
            if not 0 < ttl_seconds <= 3600:
                raise MultimodalError("ttl_seconds must be within (0, 3600]")
        if isinstance(source, SpeechScript):
            source = source.plain_text
        script = build_speech_script(source, greeting=greeting)
        if not script.plain_text:
            raise MultimodalError("speech source produced an empty script")
        alive = [item for item in self._pending
                 if item.expires_at is None or item.expires_at > moment]
        existing = None
        if dedupe_key:
            for item in alive:
                if item.dedupe_key == dedupe_key:
                    existing = item
                    break
            if existing is None and self._current is not None \
                    and self._current.dedupe_key == dedupe_key \
                    and (self._current.expires_at is None
                         or self._current.expires_at > moment):
                # current 已过 TTL 则释放 dedupe，允许同键新条目
                # 入队（旧条目继续播报，不被静默打断）。
                existing = self._current
        victim = None
        if existing is None and len(alive) >= self.max_items:
            victim = max(
                alive,
                key=lambda item: (item.priority,
                                  -int(item.item_id.rsplit("-", 1)[1])))
            if level >= victim.priority:
                raise MultimodalError(
                    "speech queue is full and new item is not more "
                    "urgent than the lowest queued item")
        # 校验全过：推进时钟并清理过期。
        self._advance_clock(moment)
        self.expire(now=moment)
        if existing is not None:
            self.deduped_count += 1
            if existing is not self._current and level < existing.priority:
                # 紧急升级：替换待播条目的优先级/稿件（保留序号
                # 与入队时刻；新 TTL 覆盖旧 TTL）。
                upgraded = replace(
                    existing, priority=level, script=script,
                    expires_at=(moment + ttl_seconds
                                if ttl_seconds is not None
                                else existing.expires_at))
                self._pending[self._pending.index(existing)] = upgraded
                return upgraded
            return existing
        if victim is not None:
            self._pending.remove(victim)
            self.evicted_count += 1
        self._seq += 1
        item = SpeechQueueItem(
            item_id=f"speech-{self._seq}", priority=level, script=script,
            enqueued_at=moment,
            expires_at=None if ttl_seconds is None
            else moment + ttl_seconds,
            dedupe_key=dedupe_key)
        self._pending.append(item)
        return item

    def expire(self, *, now: float | None = None) -> int:
        moment = self._advance_clock(now)
        kept = [item for item in self._pending
                if item.expires_at is None or item.expires_at > moment]
        removed = len(self._pending) - len(kept)
        self._pending = kept
        self.expired_count += removed
        return removed

    def peek(self, *, now: float | None = None) -> SpeechQueueItem | None:
        self.expire(now=now)
        ordered = self._ordered()
        return ordered[0] if ordered else None

    def start_next(self, *, now: float | None = None) \
            -> SpeechQueueItem | None:
        """取最高优先级条目进入播报中；已有播报中条目则拒绝。"""
        if self._current is not None:
            # 先校验状态再动时钟：失败不毒化逻辑时钟。
            self._validate_clock(now)
            raise MultimodalError(
                "a speech item is already playing; finish or "
                "interrupt it first")
        item = self.peek(now=now)
        if item is None:
            return None
        self._pending.remove(item)
        self._current = replace(item, playing=True)
        return self._current

    def finish_current(self) -> SpeechQueueItem | None:
        item, self._current = self._current, None
        return item

    def interrupt_current(self, *, requeue: bool = False) \
            -> SpeechQueueItem | None:
        """打断当前播报；requeue=True 时按原优先级/序号回队。

        满员先查容量再动 current：回队失败时条目仍在播报中，
        不丢条目、状态不脱节。
        """
        if type(requeue) is not bool:
            raise MultimodalError("requeue must be a bool")
        if self._current is not None and requeue \
                and len(self._pending) >= self.max_items:
            raise MultimodalError(
                "speech queue is full; cannot requeue interrupted item")
        item = self.finish_current()
        if item is not None and requeue:
            self._pending.append(replace(item, playing=False))
        return item

    def cancel(self, item_id: str) -> bool:
        if not isinstance(item_id, str):
            raise MultimodalError("item_id must be a string")
        if self._current is not None \
                and self._current.item_id == item_id:
            self._current = None
            return True
        for item in self._pending:
            if item.item_id == item_id:
                self._pending.remove(item)
                return True
        return False

    def clear(self, *, include_current: bool = False) -> int:
        if type(include_current) is not bool:
            raise MultimodalError("include_current must be a bool")
        removed = len(self._pending)
        self._pending = []
        if include_current and self._current is not None:
            self._current = None
            removed += 1
        return removed

    def snapshot(self, *, now: float | None = None) -> dict:
        self.expire(now=now)
        return copy.deepcopy({
            "max_items": self.max_items,
            "pending": [item.to_dict() for item in self._ordered()],
            "current": self._current.to_dict() if self._current else None,
            "evicted_count": self.evicted_count,
            "expired_count": self.expired_count,
            "deduped_count": self.deduped_count,
            "synthesis": "script_only",
        })


# ------------------------------------------------------------ 语音会话
VOICE_SESSION_STATES = ("idle", "listening", "clarifying",
                        "awaiting_confirmation", "speaking", "ended")
_CONFIRM_WORDS = frozenset({
    "确认", "确定", "是的", "对", "可以", "好", "好的", "嗯",
    "确认执行", "就这样", "没问题", "yes", "ok", "confirm"})
_CANCEL_WORDS = frozenset({
    "取消", "不用了", "算了", "不要", "停止", "别了", "不确认",
    "cancel", "stop", "no"})


@dataclass(frozen=True)
class VoiceSessionTurn:
    state_before: str
    state_after: str
    outcome: str    # ready|needs_confirmation|clarification|
                    # confirmed_pending_external|cancelled|superseded|
                    # clarification_exhausted|barge_in_ready|...
    message: str
    voice: VoiceCommand | None = None
    pending_action: str = ""
    dispatch_ready: bool = False
    requires_external_approval: bool = False
    pending_summary: str = ""   # 待确认摘要绑定（动作/工具/指令）

    def to_dict(self) -> dict:
        return {
            "state_before": self.state_before,
            "state_after": self.state_after,
            "outcome": self.outcome, "message": self.message,
            "voice": self.voice.to_dict() if self.voice else None,
            "pending_action": self.pending_action,
            "dispatch_ready": self.dispatch_ready,
            "requires_external_approval":
                self.requires_external_approval,
            "pending_summary": self.pending_summary,
            "voice_is_authorization": False,
        }


def _pending_summary(voice: VoiceCommand | None) -> str:
    """待确认摘要绑定：外部审批须对这一条摘要批准，不得偷换。"""
    if voice is None:
        return ""
    routed = voice.routed
    action = routed.action if routed else ""
    tool = routed.tool_id if routed and routed.tool_id else "无工具"
    return sanitize_echo_text(
        f"{action}/{tool}: {voice.command_text[:120]}")


class VoiceSession:
    """语音会话状态机（离线模拟：只吃转写文本，不录音/不执行）。

    状态流：idle --start--> listening --feed--> listening(ready)
    / clarifying（听不清，有界重试）/ awaiting_confirmation
    （写/交易/报告/敏感只读）；awaiting 下说「确认」只记录
    意图转 confirmed_pending_external 并回 listening——语音
    永不构成授权，真正执行仍须人工审批/二次确认通道；
    「取消」丢弃待确认；新指令顶替待确认（superseded）。
    speaking 时 feed 视为打断（barge-in）：取消当前播报后
    处理新指令。超时（逻辑时钟 tick）一律丢弃待确认回 idle，
    fail-closed。会话本身从不调用工具。
    """

    def __init__(self, *, confirmation_timeout_seconds: float = 30.0,
                 clarification_timeout_seconds: float = 30.0,
                 listening_timeout_seconds: float = 120.0,
                 speaking_timeout_seconds: float | None = None,
                 max_clarifications: int = 3, max_turns: int = 200,
                 speech_queue: SpeechQueue | None = None):
        if speaking_timeout_seconds is None:
            speaking_timeout_seconds = listening_timeout_seconds
        for name, value in (
                ("confirmation_timeout_seconds",
                 confirmation_timeout_seconds),
                ("clarification_timeout_seconds",
                 clarification_timeout_seconds),
                ("listening_timeout_seconds",
                 listening_timeout_seconds),
                ("speaking_timeout_seconds",
                 speaking_timeout_seconds)):
            checked = _check_logical_time(value, name)
            if not 0 < checked <= 3600:
                raise MultimodalError(f"{name} must be within (0, 3600]")
            setattr(self, name, checked)
        if type(max_clarifications) is not int \
                or not 1 <= max_clarifications <= 10:
            raise MultimodalError("max_clarifications out of bounds")
        if type(max_turns) is not int or not 1 <= max_turns <= 1000:
            raise MultimodalError("max_turns out of bounds")
        if speech_queue is not None \
                and not isinstance(speech_queue, SpeechQueue):
            raise MultimodalError("speech_queue must be a SpeechQueue")
        self.max_clarifications = max_clarifications
        self.max_turns = max_turns
        # 注入的空队列 __len__ 为 0 但 is not None，不得被 or 丢弃。
        self.speech_queue = speech_queue if speech_queue is not None \
            else SpeechQueue()
        self.state = "idle"
        self._pending: VoiceCommand | None = None
        self._clarifications = 0
        self._turns = 0
        self._last_now = 0.0
        self._state_since = 0.0
        self.history: list[dict] = []

    def _validate_clock(self, now: float | None) -> float:
        """只校验不推进：失败调用不得毒化逻辑时钟。"""
        if now is None:
            return self._last_now
        moment = _check_logical_time(now)
        if moment < self._last_now:
            raise MultimodalError("logical clock must not go backwards")
        return moment

    def _advance_clock(self, now: float | None) -> float:
        moment = self._validate_clock(now)
        self._last_now = moment
        return moment

    def _set_state(self, state: str, moment: float) -> None:
        self.state = state
        self._state_since = moment

    def _record(self, turn: VoiceSessionTurn) -> VoiceSessionTurn:
        self.history.append({
            "state_before": turn.state_before,
            "state_after": turn.state_after,
            "outcome": turn.outcome,
            "pending_action": turn.pending_action,
            "command_text": (turn.voice.command_text[:200]
                             if turn.voice else ""),
        })
        del self.history[:-100]     # 历史有界，防长会话无界增长
        return turn

    @property
    def pending(self) -> VoiceCommand | None:
        return self._pending

    def start(self, *, now: float | None = None) -> str:
        # 先校验状态再推进时钟；max_turns 按每次激活（start）
        # 计，重启清零轮次/澄清计数，历史仍有界保留。
        moment = self._validate_clock(now)
        if self.state == "ended":
            raise MultimodalError(
                "voice session has ended; create a new session")
        if self.state != "idle":
            raise MultimodalError(
                f"voice session already active: {self.state}")
        self._advance_clock(moment)
        self._turns = 0
        self._clarifications = 0
        self._pending = None
        self._set_state("listening", moment)
        return self.state

    def end(self, *, now: float | None = None) -> str:
        moment = self._advance_clock(now)
        self._pending = None
        self._clarifications = 0
        self.speech_queue.clear(include_current=True)
        self._set_state("ended", moment)
        return self.state

    def tick(self, *, now: float) -> bool:
        """推进逻辑时钟；超时丢弃待确认/澄清/播报回 idle。

        speaking 同样有超时（speaking_timeout_seconds，默认
        复用 listening）：超时打断当前播报，不卡 speaking。
        返回是否超时。
        """
        moment = self._advance_clock(now)
        timeout = {
            "awaiting_confirmation": self.confirmation_timeout_seconds,
            "clarifying": self.clarification_timeout_seconds,
            "listening": self.listening_timeout_seconds,
            "speaking": self.speaking_timeout_seconds,
        }.get(self.state)
        if timeout is None or moment - self._state_since < timeout:
            return False
        self._pending = None
        self._clarifications = 0
        if self.state == "speaking":
            self.speech_queue.interrupt_current()
        self._set_state("idle", moment)
        return True

    def _tick_or_raise(self, moment: float) -> None:
        """enqueue/finish/interrupt/feed 先判超时再动作。"""
        if self.tick(now=moment):
            raise MultimodalError(
                "voice session timed out and returned to idle; "
                "start() again (pending confirmation discarded)")

    def enqueue_speech(self, source: Any, *, priority: Any = "normal",
                       dedupe_key: str = "",
                       ttl_seconds: float | None = None,
                       now: float | None = None) -> SpeechQueueItem:
        """入队并在空闲时实际开播；返回条目 playing 标注实况。

        先校验状态/参数再推进时钟，失败不毒化时钟；再 tick
        判超时（过期会话不得借 enqueue 复活）。开播的可能是
        队中更紧急的既有条目，此时返回条目 playing=False、
        会话状态与实际 current 同步为 speaking。
        """
        moment = self._validate_clock(now)
        if self.state == "ended":
            raise MultimodalError("voice session has ended")
        if self.state == "idle":
            raise MultimodalError(
                "voice session is idle; start() before speaking")
        if self.state in ("awaiting_confirmation", "clarifying"):
            raise MultimodalError(
                f"cannot start speaking while {self.state}; "
                "resolve the pending turn first")
        # 参数预校验（与队列同口径），失败不动时钟/状态。
        _speech_priority(priority)
        if not isinstance(dedupe_key, str) or len(dedupe_key) > 128 \
                or sanitize_echo_text(dedupe_key) != dedupe_key:
            raise MultimodalError("dedupe_key is invalid")
        if ttl_seconds is not None:
            checked_ttl = _check_logical_time(ttl_seconds, "ttl_seconds")
            if not 0 < checked_ttl <= 3600:
                raise MultimodalError("ttl_seconds must be within (0, 3600]")
        probe = source.plain_text if isinstance(source, SpeechScript) \
            else source
        if not build_speech_script(probe, greeting="").plain_text:
            raise MultimodalError("speech source produced an empty script")
        self._tick_or_raise(moment)
        item = self.speech_queue.enqueue(
            source, priority=priority, dedupe_key=dedupe_key,
            ttl_seconds=ttl_seconds, now=moment)
        if self.speech_queue.current is None:
            self.speech_queue.start_next(now=moment)
        if self.speech_queue.current is not None:
            if self.state != "speaking":
                self._set_state("speaking", moment)
            if self.speech_queue.current.item_id == item.item_id:
                return self.speech_queue.current
        elif self.state == "speaking":
            self._set_state("listening", moment)
        return item

    def _require_speaking(self, action: str, moment: float) -> None:
        if self.state != "speaking":
            raise MultimodalError(
                f"cannot {action} speech while session is "
                f"{self.state}; nothing is playing in this session")
        if self.speech_queue.current is None:
            # 状态与队列脱节（外部改队列）：同步回 listening，
            # 不卡 speaking，再报告无可操作条目。
            self._set_state("listening", moment)
            raise MultimodalError(
                f"cannot {action} speech: no current speech item")

    def finish_speech(self, *, now: float | None = None) \
            -> SpeechQueueItem | None:
        """播完当前条目并续播下一条；非 speaking 状态拒绝。"""
        moment = self._validate_clock(now)
        self._require_speaking("finish", moment)
        self._tick_or_raise(moment)
        finished = self.speech_queue.finish_current()
        nxt = self.speech_queue.start_next(now=moment)
        if nxt is None:
            self._set_state("listening", moment)
        else:
            self._set_state("speaking", moment)
        return finished

    def interrupt_speech(self, *, now: float | None = None,
                         requeue: bool = False) \
            -> SpeechQueueItem | None:
        """打断当前播报回 listening；非 speaking 状态拒绝。

        requeue 满员时队列先查容量：条目保留在 current、
        会话仍 speaking（一致状态，可 finish 后重试），
        不丢条目也不卡死。
        """
        if type(requeue) is not bool:
            raise MultimodalError("requeue must be a bool")
        moment = self._validate_clock(now)
        self._require_speaking("interrupt", moment)
        self._tick_or_raise(moment)
        interrupted = self.speech_queue.interrupt_current(
            requeue=requeue)
        self._set_state("listening", moment)
        return interrupted

    def feed(self, transcript: str, *,
             now: float | None = None) -> VoiceSessionTurn:
        # 先验类型/长度/时钟/状态再动任何状态：失败调用不
        # 毒化逻辑时钟、不丢待确认、不耗轮次。
        if not isinstance(transcript, str):
            raise MultimodalError("transcript must be a string")
        if len(transcript) > MAX_INPUT_CHARS:
            raise MultimodalError("transcript exceeds size limit")
        moment = self._validate_clock(now)
        if self.state == "idle":
            raise MultimodalError(
                "voice session is idle; start() before feeding")
        if self.state == "ended":
            raise MultimodalError("voice session has ended")
        if self._turns >= self.max_turns:
            raise MultimodalError(
                "voice session turn limit reached for this "
                "activation; end() or wait for timeout and start()")
        # 先按当前时刻判超时：过期确认不得被本轮「确认」救活。
        self._tick_or_raise(moment)
        before = self.state
        self._turns += 1
        prefix = ""
        if before == "speaking":
            self.speech_queue.interrupt_current()
            self._set_state("listening", moment)
            prefix = "已打断播报。"
        verdict = _normalize_untrusted(transcript).strip(
            "。．.！!？?，,、；;：: \t").casefold()
        if self.state == "awaiting_confirmation" \
                and self._pending is not None:
            pending = self._pending
            if verdict in _CANCEL_WORDS:
                self._pending = None
                self._set_state("listening", moment)
                return self._record(VoiceSessionTurn(
                    before, self.state, "cancelled",
                    "已取消待确认指令，未执行任何操作。",
                    voice=pending,
                    pending_action=(pending.routed.action
                                    if pending.routed else ""),
                    pending_summary=_pending_summary(pending)))
            if verdict in _CONFIRM_WORDS:
                self._pending = None
                self._set_state("listening", moment)
                return self._record(VoiceSessionTurn(
                    before, self.state, "confirmed_pending_external",
                    "已记录语音确认意图；语音不构成授权，执行仍须"
                    "人工审批/二次确认通道，未自动执行。",
                    voice=pending,
                    pending_action=(pending.routed.action
                                    if pending.routed else ""),
                    requires_external_approval=True,
                    pending_summary=_pending_summary(pending)))
            # 新指令顶替：丢弃待确认，按新指令重新判定。
            self._pending = None
            self._set_state("listening", moment)
            prefix = "待确认指令已被新指令顶替并丢弃。"
        elif verdict in _CONFIRM_WORDS or verdict in _CANCEL_WORDS:
            # 非 awaiting 下的确认/取消词无对象：澄清，不当指令
            # 派发、不误报已确认/已取消。
            self._set_state("clarifying", moment)
            return self._record(VoiceSessionTurn(
                before, self.state, "clarification",
                prefix + "当前没有待确认的指令，确认/取消无对象；"
                "请直接说要做的事（例如：轩哥，巡检一下项目）。"))
        voice = parse_voice_command(transcript)
        if voice.clarification:
            self._clarifications += 1
            if self._clarifications > self.max_clarifications:
                self._clarifications = 0
                self._set_state("idle", moment)
                return self._record(VoiceSessionTurn(
                    before, self.state, "clarification_exhausted",
                    prefix + "多次没听清，会话已暂停；"
                    "重新 start() 后再说。", voice=voice))
            self._set_state("clarifying", moment)
            return self._record(VoiceSessionTurn(
                before, self.state, "clarification",
                prefix + voice.clarification, voice=voice))
        self._clarifications = 0
        routed = voice.routed
        assert routed is not None
        if voice.needs_confirmation:
            self._pending = voice
            self._set_state("awaiting_confirmation", moment)
            return self._record(VoiceSessionTurn(
                before, self.state, "needs_confirmation",
                prefix + voice.confirmation_reason
                + "。说「确认」只记录意图，说「取消」放弃。",
                voice=voice, pending_action=routed.action,
                requires_external_approval=True,
                pending_summary=_pending_summary(voice)))
        self._set_state("listening", moment)
        outcome = "barge_in_ready" if before == "speaking" else "ready"
        return self._record(VoiceSessionTurn(
            before, self.state, outcome,
            prefix + f"指令已就绪（{routed.action}），"
            "会话本身不执行工具，交既有安全门派发。",
            voice=voice,
            dispatch_ready=_dispatch_whitelisted(routed)))

    def snapshot(self) -> dict:
        return copy.deepcopy({
            "state": self.state,
            "pending_action": (self._pending.routed.action
                               if self._pending
                               and self._pending.routed else ""),
            "pending_summary": _pending_summary(self._pending),
            "clarifications": self._clarifications,
            "turns": self._turns,
            "max_turns": self.max_turns,
            "turns_scope": "per_activation",
            "history": self.history,
            "speech_queue": self.speech_queue.snapshot(),
            "voice_is_authorization": False,
            "execution": "never_in_session",
        })


# ------------------------------------------------------------ 截图流水线
@dataclass(frozen=True)
class ScreenshotStage:
    name: str       # metadata | ocr | routing | gate
    status: str
    detail: str

    def to_dict(self) -> dict:
        return {"name": self.name, "status": self.status,
                "detail": self.detail}


@dataclass(frozen=True)
class ScreenshotPipelineResult:
    action: str
    gate: str       # metadata_only|blocked_write|needs_confirmation|
                    # no_dispatch
    needs_confirmation: bool
    route: MultimodalRoute
    stages: tuple = ()
    speech: SpeechScript | None = None
    # 流水线永不直接派发：execute 也须确认后由既有安全门执行。
    dispatch_ready: bool = False

    def to_dict(self) -> dict:
        return {
            "action": self.action, "gate": self.gate,
            "needs_confirmation": self.needs_confirmation,
            "dispatch_ready": self.dispatch_ready,
            "stages": [stage.to_dict() for stage in self.stages],
            "route": self.route.to_dict(),
            "speech": self.speech.to_dict() if self.speech else None,
            "ocr_is_authorization": False,
        }


def run_screenshot_pipeline(image_data: bytes, *, question: str = "",
                            ocr_config: OcrConfig | None = None,
                            ocr_engine: OcrEngine | None = None,
                            with_speech: bool = False,
                            ocr_requested: bool = False) \
        -> ScreenshotPipelineResult:
    """截图任务理解流水线：元数据→OCR 骨架→路由→确认门。

    OCR 默认禁用（引擎零调用）时只报 metadata_only，不臆测
    内容；ocr_requested=True（如 CLI --ocr）时在 OCR 阶段
    明示「已请求但默认禁用」，不静默忽略。启用也只接受注入
    的本地引擎，Mock 文本标注演示。OCR 文本与用户问题同为
    不可信输入：写意图拦截、交易意图 planned_only、execute
    须二次确认，流水线本身从不派发工具（dispatch_ready 恒
    False）。问题含写/交易意图或 OCR 截断（哪怕保留段为空）
    时不因 metadata_only 而掩盖，gate 按确认门标注。
    """
    if type(with_speech) is not bool:
        raise MultimodalError("with_speech must be a bool")
    if type(ocr_requested) is not bool:
        raise MultimodalError("ocr_requested must be a bool")
    route = route_multimodal(
        "image", text=question, image_data=image_data,
        ocr_config=ocr_config, ocr_engine=ocr_engine)
    assert route.image is not None and route.ocr is not None
    metadata, ocr = route.image, route.ocr
    if ocr.status == "ok":
        ocr_detail = f"提取 {len(ocr.text)} 字"
        if ocr.is_mock:
            ocr_detail += "（演示 Mock OCR 文本，非真实识别）"
        if ocr.truncated:
            ocr_detail += "（已截断，尾部未判定）"
    else:
        ocr_detail = ocr.reason or "OCR 未提取到文字"
        if ocr_requested and ocr.status == "disabled":
            ocr_detail = ("已请求 OCR，但本地 OCR 默认禁用，"
                          "未提取文字；" + ocr_detail)
    stages = [
        ScreenshotStage(
            "metadata", "ok",
            f"{metadata.format} {metadata.width}x{metadata.height}"
            f" · {metadata.size_bytes} 字节"
            + (" · 含 EXIF（不解析隐私字段）" if metadata.has_exif
               else "")),
        ScreenshotStage("ocr", ocr.status, ocr_detail),
    ]
    action = route.action
    needs_confirmation = route.needs_confirmation
    tool = route.routed.tool_id if route.routed else None
    stages.append(ScreenshotStage(
        "routing", action, f"工具 {tool or '无'}；{route.reason}"))
    if action == "blocked_write":
        gate = "blocked_write"
        gate_detail = "写意图拦截：须提交写请求并经人工审批"
    elif needs_confirmation:
        # 含 planned_only 与 OCR 截断空文本：确认门优先于
        # metadata_only 标注，不得掩盖。
        gate = "needs_confirmation"
        gate_detail = ("截图文字/问题不构成授权：二次确认/审批后"
                       "才可由既有安全门派发")
        if ocr.truncated and not ocr.text:
            gate_detail += "；OCR 已截断且保留段为空，尾部未判定"
    elif action == "metadata_only":
        gate = "metadata_only"
        gate_detail = "OCR 未启用/无文本：只报元数据，不臆测、不派发"
    else:
        gate = "no_dispatch"
        gate_detail = "无可派发动作（问候/澄清类），不调用工具"
    stages.append(ScreenshotStage("gate", gate, gate_detail))
    speech = build_speech_script(
        {"status": action, "summary": gate_detail}) \
        if with_speech else None
    return ScreenshotPipelineResult(
        action=action, gate=gate,
        needs_confirmation=needs_confirmation, route=route,
        stages=tuple(stages), speech=speech)


def run_screenshot_file_pipeline(root: Path, relative: str, *,
                                 question: str = "",
                                 ocr_config: OcrConfig | None = None,
                                 ocr_engine: OcrEngine | None = None,
                                 with_speech: bool = False,
                                 ocr_requested: bool = False) \
        -> ScreenshotPipelineResult:
    """项目内截图流水线：围栏单次读取，元数据/OCR 同一份字节。"""
    _metadata, data = read_image_file(root, relative)
    return run_screenshot_pipeline(
        data, question=question, ocr_config=ocr_config,
        ocr_engine=ocr_engine, with_speech=with_speech,
        ocr_requested=ocr_requested)


def multimodal_status() -> dict:
    """多模态能力状态（默认口径，如实报告不夸大）。"""
    return {
        "voice_input": "transcript_only",
        "voice_note": "只解析外部 ASR 转写文本，不录音、不接语音服务；"
                      "敏感只读工具须二次确认",
        "tts": "script_only",
        "tts_note": "只生成播报稿文本，不合成语音；密钥/PII 脱敏",
        "image_metadata": "enabled",
        "ocr": "disabled_by_default",
        "ocr_note": "本地 OCR 骨架默认禁用，启用须注入本地引擎，"
                    "不联网、不下载模型；OCR 触发的执行须二次确认",
        "voice_session": "offline_state_machine",
        "voice_session_note": "语音会话状态机离线模拟（聆听/澄清/"
                              "待确认/播报/打断/超时），语音确认"
                              "不构成授权，会话不执行工具",
        "screenshot_pipeline": "metadata_ocr_routing_gate",
        "screenshot_pipeline_note": "截图流水线分阶段报告；OCR "
                                    "默认禁用零调用，流水线不派发",
        "speech_queue": "priority_script_queue",
        "speech_queue_note": "播报队列优先级/去重/TTL/打断，"
                             "只排脱敏播报稿不合成语音",
        "safety": "语音/OCR 输入永不构成授权，写/交易仍走审批门，"
                  "OCR/语音命中只读工具须二次确认",
    }
