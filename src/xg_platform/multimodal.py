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
"""
from __future__ import annotations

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
    "[\\u200b-\\u200f\\u202a-\\u202e\\u2060-\\u2064\\ufeff\\u00ad]")


def sanitize_echo_text(text: str) -> str:
    """回显卫生：去 ANSI 转义与控制字符，保留换行/制表。

    原文回显（转写/OCR/键名/CLI 输出）一律先过这里，防终端
    转义注入与日志伪造。非字符串直接拒绝，不做隐式 str()。
    """
    if not isinstance(text, str):
        raise MultimodalError("text must be a string")
    text = _ANSI_RE.sub("", text)
    return _CONTROL_RE.sub("", text)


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
    "project.read_text", "project.grep_files",
    "project.search_files", "project.read_test_result",
    "doc.parse", "data.analyze", "web.fetch",
    "code.run", "test.run",
})


def _is_sensitive_tool(tool_id: str | None) -> bool:
    if not tool_id:
        return False
    if tool_id in _SENSITIVE_TOOL_IDS:
        return True
    # 插件类工具（text./math./format.）以载荷文本为参数，
    # 同样不让不可信输入无确认触发。
    return tool_id.split(".", 1)[0] in ("text", "math", "format")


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
    elif routed.action == "execute" and _is_sensitive_tool(routed.tool_id):
        needs_confirmation = True
        reason = (f"语音转写是不可信输入：将调用敏感只读工具 "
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
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?"
    r"(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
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
    re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-)?[A-Za-z0-9_-]{8,}"
               r"(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9_])(?:ghp|gho|ghu|ghs|ghr)_"
               r"[A-Za-z0-9]{20,}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"
               r"(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9-])xox[baprs]-[A-Za-z0-9-]{10,}"
               r"(?![A-Za-z0-9-])"),
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}"
               r"(?![A-Za-z0-9_-])"),
    re.compile(r"(?i)(?<![A-Za-z])Bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\."
               r"[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"
               r"(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{10,}\."
               r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
               r"(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![0-9a-fA-F-])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
               r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
               r"(?![0-9a-fA-F-])"),
)
# 密码/密钥赋值：password: x、密码是x、api_key=x、口令 x。
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|"
    r"access[_-]?key|private[_-]?key|authorization|密码|口令|"
    r"密钥|令牌|私钥|凭证)\s*(?:[:=：]|是|为)\s*"
    r"[\"']?[^\s,，。;；\"'）)]{1,200}")
_SECRET_ASSIGN_SPACE_RE = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|"
    r"access[_-]?key|private[_-]?key|密码|口令|密钥|令牌|私钥|凭证)"
    r"[ \t]+[\"']?[A-Za-z0-9][A-Za-z0-9._~+/=-]{3,199}")
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}")
_MOBILE_RE = re.compile(
    r"(?<![0-9])(?:\+?86[-\s]?)?1[3-9]\d(?:[-\s]?\d{4}){2}(?![0-9])")
_ID_CARD_RE = re.compile(
    r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])")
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
    text = _SECRET_ASSIGN_RE.sub(r"\1略", text)
    text = _SECRET_ASSIGN_SPACE_RE.sub(r"\1略", text)
    text = _EMAIL_RE.sub("邮箱略", text)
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


def _speech_clean(text: str) -> str:
    # 调用方已限长；此处再兜底截断，防内部直调无界正则。
    text = sanitize_echo_text(text[:MAX_SPEECH_SOURCE_CHARS])
    text = _strip_invisible(text)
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

    def to_dict(self) -> dict:
        return {"status": self.status, "text": self.text,
                "engine": self.engine, "truncated": self.truncated,
                "reason": self.reason}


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
    truncated = engine_truncated or len(cleaned) > config.max_chars
    return OcrResult("ok", cleaned[:config.max_chars], config.engine,
                     truncated, "")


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
            "entities": self.entities,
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
            reason = (
                f"图片 {metadata.format} {metadata.width}x"
                f"{metadata.height}，{ocr.reason or 'OCR 未提取到文字'}；"
                "未启用 OCR 前不臆测图片内容")
            return MultimodalRoute(
                "image", "metadata_only", reason,
                image=metadata, ocr=ocr,
                speech=build_speech_script(reason) if with_speech else None)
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
        if routed.action == "execute":
            reason += (f"；OCR 触发的执行（工具 {routed.tool_id}）"
                       "须二次确认后才可调用")
            if _is_sensitive_tool(routed.tool_id):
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
        "safety": "语音/OCR 输入永不构成授权，写/交易仍走审批门，"
                  "OCR/语音命中只读工具须二次确认",
    }
