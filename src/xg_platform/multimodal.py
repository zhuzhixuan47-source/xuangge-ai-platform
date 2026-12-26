"""语音与多模态准备层（v0.3，本地、零成本、默认不接真实服务）。

三件事，全部只做「理解与呈现准备」，不改变执行与安全门：
1. 语音指令解析：把语音转写文本（ASR 结果由外部提供，本模块不接
   真实语音服务、不录音、不联网）清洗唤醒词/语气词/常见同音误识，
   再复用既有 NLU + route_task 路由；写/交易/报告类意图在语音
   通道一律要求二次确认，语音本身永不构成授权。
2. TTS 播报稿生成：把任务结果/状态文本改写成适合朗读的稿件
   （去 Markdown/代码/链接/路径/审计 ID 等不可读内容，分段+停顿
   提示），只生成文本，不合成语音、不调用任何 TTS 服务。
3. 图片/截图理解准备：纯标准库解析图片元数据（格式/尺寸/位深/
   PNG 文本块键名等，不解码像素）；本地 OCR 仅接口骨架，
   **默认禁用**，启用也必须注入本地引擎 callable，本模块不启动
   子进程、不联网、不下载模型。OCR 未启用时只报元数据，
   绝不臆测图片内容。

多模态路由把 text/voice/image 三种输入统一到同一安全口径：
执行仍走 route_task 的写意图拦截/未启用领域 plan-only/审批门，
图片 OCR 文本与语音转写都只是不可信输入，永不构成授权。
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .agent_chat import RoutedTask, route_task
from .nlu import MAX_INPUT_CHARS, extract_entities

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_DIMENSION = 20000
MAX_SPEECH_CHARS = 1200
MAX_OCR_CHARS = 8000


class MultimodalError(ValueError):
    """多模态输入不合法（空/超限/格式损坏等）。"""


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
    """语音转写 → 任务路由。只解析不执行；执行走既有安全门。"""
    if not isinstance(transcript, str):
        raise MultimodalError("transcript must be a string")
    raw = transcript.strip()
    if len(raw) > MAX_INPUT_CHARS:
        raise MultimodalError("transcript exceeds size limit")
    text = raw.strip("。．.！!？?，,、；;：: \t")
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
    needs_confirmation = routed.action in (
        "blocked_write", "planned_only", "report")
    reason = ""
    if routed.action == "blocked_write":
        reason = "写意图不能只靠语音执行：须提交写请求并经人工审批"
    elif routed.action == "planned_only":
        reason = "未启用领域（交易/外部能力）语音只规划，开启需单独批准"
    elif routed.action == "report":
        reason = "报告落盘走写审批门，语音指令需二次确认"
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


_CODE_BLOCK_RE = re.compile(r"```.*?```", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`]{0,200}`")
_URL_RE = re.compile(r"https?://[^\s，。；;）)]+")
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:[A-Za-z]:[\\/])?"
    r"(?:[\w.-]{1,64}[\\/]){1,8}[\w.-]{1,64}"
    r"(?:\.[A-Za-z0-9_-]{1,16})?")
_LONG_ID_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_AUDIT_ID_RE = re.compile(
    r"(?:审计记录|审计\s*ID|audit[_ ]?id)\s*[:：]?\s*[\w-]{4,64}",
    re.I)
_MARKDOWN_RE = re.compile(r"(?m)^\s{0,3}(?:#{1,6}|[-*+]|\d+[.、])\s+")
_TABLE_RE = re.compile(r"(?m)^\s*\|.*\|\s*$")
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
}


def _speech_clean(text: str) -> str:
    text = _CODE_BLOCK_RE.sub("。代码内容略。", text)
    text = _TABLE_RE.sub("", text)
    text = _INLINE_CODE_RE.sub(
        lambda m: m.group(0).strip("`")[:40], text)
    text = _URL_RE.sub("链接略", text)
    text = _AUDIT_ID_RE.sub("", text)
    text = _PATH_RE.sub("文件路径略", text)
    text = _LONG_ID_RE.sub("", text)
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
    """
    if not isinstance(max_chars, int) or not 50 <= max_chars <= 5000:
        raise MultimodalError("max_chars must be within [50, 5000]")
    parts: list[str] = []
    if isinstance(source, str):
        parts.append(source)
    elif isinstance(source, dict):
        status = str(source.get("status") or "")
        spoken_status = _STATUS_SPEECH.get(status, "")
        if spoken_status:
            parts.append(spoken_status)
        for key in ("summary", "output", "message", "detail"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value)
        if not parts:
            for key in ("health_score", "score"):
                if isinstance(source.get(key), (int, float)):
                    parts.append(f"健康分 {source[key]:g} 分")
                    break
            alerts = source.get("unacknowledged_alerts")
            if isinstance(alerts, int):
                parts.append(
                    f"未确认告警 {alerts} 条" if alerts else "没有未确认告警")
    else:
        raise MultimodalError("speech source must be text or dict")
    raw = "。".join(p.strip() for p in parts if p and p.strip())
    cleaned = _speech_clean(raw)
    if greeting:
        cleaned = f"{greeting}，{cleaned}" if cleaned else greeting
    truncated = len(cleaned) > max_chars
    if truncated:
        cleaned = cleaned[:max_chars].rstrip("，。") + "。后续内容请看屏幕。"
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
        truncated=truncated, source_chars=len(raw))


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
    text_keys: tuple = ()       # PNG 文本块键名（不回显值，防隐私泄漏）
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


def _check_dimensions(width: int, height: int) -> None:
    if not (1 <= width <= MAX_IMAGE_DIMENSION
            and 1 <= height <= MAX_IMAGE_DIMENSION):
        raise MultimodalError(
            f"image dimensions out of bounds: {width}x{height}")


_PNG_COLOR_TYPES = {0: "grayscale", 2: "rgb", 3: "palette",
                    4: "grayscale_alpha", 6: "rgba"}


def _parse_png(data: bytes) -> ImageMetadata:
    pos = 8
    width = height = bit_depth = None
    color_type = ""
    has_alpha = animated = False
    text_keys: list[str] = []
    seen_iend = False
    for _ in range(512):        # 块数有界，防畸形文件死循环
        if pos + 8 > len(data):
            break
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        chunk_type = data[pos + 4:pos + 8]
        if length > MAX_IMAGE_BYTES or pos + 12 + length > len(data):
            raise MultimodalError("truncated or oversized PNG chunk")
        body = data[pos + 8:pos + 8 + length]
        if chunk_type == b"IHDR":
            if length != 13:
                raise MultimodalError("invalid PNG IHDR")
            width, height = struct.unpack(">II", body[:8])
            bit_depth = body[8]
            color_type = _PNG_COLOR_TYPES.get(body[9], f"type{body[9]}")
            has_alpha = body[9] in (4, 6)
        elif chunk_type == b"tRNS":
            has_alpha = True
        elif chunk_type == b"acTL":
            animated = True
        elif chunk_type in (b"tEXt", b"iTXt", b"zTXt"):
            key = body.split(b"\x00", 1)[0][:64]
            try:
                text_keys.append(key.decode("latin-1"))
            except UnicodeDecodeError:
                pass
        elif chunk_type == b"IEND":
            seen_iend = True
            break
        pos += 12 + length
    if width is None or height is None:
        raise MultimodalError("PNG missing IHDR")
    if not seen_iend:
        raise MultimodalError("PNG missing IEND (truncated)")
    _check_dimensions(width, height)
    return ImageMetadata(
        "png", width, height, bit_depth, color_type, has_alpha,
        animated, tuple(text_keys[:32]), False, len(data))


_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
             0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _parse_jpeg(data: bytes) -> ImageMetadata:
    pos = 2
    has_exif = False
    for _ in range(256):
        if pos + 4 > len(data) or data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker == 0xDA:      # SOS：扫描数据开始，元数据到此为止
            break
        length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        if length < 2 or pos + 2 + length > len(data):
            raise MultimodalError("truncated JPEG segment")
        body = data[pos + 4:pos + 2 + length]
        if marker == 0xE1 and body[:6] == b"Exif\x00\x00":
            has_exif = True     # 只标记，不解析 GPS/设备等隐私字段
        if marker in _JPEG_SOF:
            if len(body) < 6:
                raise MultimodalError("invalid JPEG SOF segment")
            height, width = struct.unpack(">HH", body[1:5])
            _check_dimensions(width, height)
            components = body[5]
            color = {1: "grayscale", 3: "ycbcr", 4: "cmyk"}.get(
                components, f"{components}ch")
            return ImageMetadata(
                "jpeg", width, height, body[0], color, False, False,
                (), has_exif, len(data))
        pos += 2 + length
    raise MultimodalError("JPEG missing SOF segment")


def _parse_gif(data: bytes) -> ImageMetadata:
    if len(data) < 13:
        raise MultimodalError("truncated GIF header")
    width, height = struct.unpack("<HH", data[6:10])
    _check_dimensions(width, height)
    packed = data[10]
    bit_depth = ((packed >> 4) & 0x7) + 1
    animated = data.count(b"\x21\xf9") > 1
    return ImageMetadata(
        "gif", width, height, bit_depth, "palette", False, animated,
        (), False, len(data))


def _parse_webp(data: bytes) -> ImageMetadata:
    if len(data) < 21:
        raise MultimodalError("truncated WebP header")
    chunk = data[12:16]
    body = data[20:]
    if chunk == b"VP8X":
        if len(body) < 10:
            raise MultimodalError("truncated WebP VP8X")
        flags = body[0]
        width = int.from_bytes(body[4:7], "little") + 1
        height = int.from_bytes(body[7:10], "little") + 1
        _check_dimensions(width, height)
        return ImageMetadata(
            "webp", width, height, 8, "rgba" if flags & 0x10 else "rgb",
            bool(flags & 0x10), bool(flags & 0x02), (), False, len(data))
    if chunk == b"VP8 ":
        if len(body) < 10 or body[3:6] != b"\x9d\x01\x2a":
            raise MultimodalError("invalid WebP VP8 frame")
        width = struct.unpack("<H", body[6:8])[0] & 0x3FFF
        height = struct.unpack("<H", body[8:10])[0] & 0x3FFF
        _check_dimensions(width, height)
        return ImageMetadata(
            "webp", width, height, 8, "yuv", False, False, (),
            False, len(data))
    if chunk == b"VP8L":
        if len(body) < 5 or body[0] != 0x2F:
            raise MultimodalError("invalid WebP VP8L frame")
        bits = int.from_bytes(body[1:5], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        _check_dimensions(width, height)
        return ImageMetadata(
            "webp", width, height, 8, "rgba", bool((bits >> 28) & 1),
            False, (), False, len(data))
    raise MultimodalError("unsupported WebP chunk")


def _parse_bmp(data: bytes) -> ImageMetadata:
    if len(data) < 26:
        raise MultimodalError("truncated BMP header")
    header_size = struct.unpack("<I", data[14:18])[0]
    if header_size >= 40:
        width, height = struct.unpack("<ii", data[18:26])
        height = abs(height)    # 负高 = 自上而下位图
        bit_depth = struct.unpack("<H", data[28:30])[0] \
            if len(data) >= 30 else None
    elif header_size == 12:
        width, height = struct.unpack("<HH", data[18:22])
        bit_depth = struct.unpack("<H", data[24:26])[0]
    else:
        raise MultimodalError("unsupported BMP header")
    _check_dimensions(width, height)
    return ImageMetadata(
        "bmp", width, height, bit_depth, "rgb", bit_depth == 32,
        False, (), False, len(data))


def parse_image_metadata(data: bytes) -> ImageMetadata:
    """按魔数解析图片元数据；不解码像素、不回显 EXIF/文本块值。"""
    if not isinstance(data, (bytes, bytearray)):
        raise MultimodalError("image data must be bytes")
    data = bytes(data)
    if not data:
        raise MultimodalError("image data is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise MultimodalError("image exceeds size limit")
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


def parse_image_file(root: Path, relative: str) -> ImageMetadata:
    """项目内图片元数据：路径围栏+符号链接拒绝+扩展名与魔数一致。"""
    root = Path(root).resolve()
    if not isinstance(relative, str) or not relative.strip():
        raise MultimodalError("image path must not be empty")
    candidate = (root / relative).resolve()
    if root not in candidate.parents and candidate != root:
        raise MultimodalError("image path escapes project root")
    expected = _IMAGE_SUFFIXES.get(candidate.suffix.lower())
    if expected is None:
        raise MultimodalError("unsupported image extension")
    # resolve 后再查符号链接已无意义：逐级检查原始路径组件。
    probe = root
    for part in Path(relative).parts:
        if part in ("..", "."):
            raise MultimodalError("image path escapes project root")
        probe = probe / part
        if probe.is_symlink():
            raise MultimodalError("image path must not be a symlink")
    if not candidate.is_file():
        raise MultimodalError("image file not found")
    if candidate.stat().st_size > MAX_IMAGE_BYTES:
        raise MultimodalError("image exceeds size limit")
    metadata = parse_image_metadata(candidate.read_bytes())
    if metadata.format != expected:
        raise MultimodalError(
            f"image extension .{expected} does not match content "
            f"{metadata.format}")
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
        if self.engine not in ("none", "mock", "local"):
            raise MultimodalError(f"unknown OCR engine: {self.engine}")
        if self.enabled and self.engine == "none":
            raise MultimodalError("OCR enabled but engine is none")
        if self.language not in ("zh", "en", "zh+en"):
            raise MultimodalError(f"unsupported OCR language: "
                                  f"{self.language}")
        if not 100 <= self.max_chars <= 50000:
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
    """OCR 提取（骨架）：默认禁用直接返回 disabled，零执行。"""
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
    text = text.replace("\x00", "").strip()
    truncated = len(text) > config.max_chars
    return OcrResult("ok", text[:config.max_chars], config.engine,
                     truncated, "")


def mock_ocr_engine(canned_text: str) -> OcrEngine:
    """测试/演示用 Mock 引擎：返回固定文本，不看图片内容。"""
    if not isinstance(canned_text, str):
        raise MultimodalError("mock OCR text must be a string")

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
        entities = extract_entities(text)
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

    - text：直达 route_task（口语归一/写拦截/plan-only 不变）。
    - voice：转写清洗后 route_task；写/交易/报告需二次确认，
      听不清反问澄清不执行。
    - image：先元数据；OCR 默认禁用只报 metadata_only 并说明，
      启用+注入引擎后 OCR 文本再经 route_task 判定意图——
      截图里写着「删除文件」也只会命中写拦截，不会执行。
    """
    if modality == "text":
        routed = route_task(text)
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
        routed = route_task(combined[:MAX_INPUT_CHARS])
        return MultimodalRoute(
            "image", routed.action,
            "OCR 文本经同一路由判定（不可信输入，不构成授权）："
            + routed.reason,
            needs_confirmation=routed.action in (
                "blocked_write", "planned_only", "report"),
            routed=routed, image=metadata, ocr=ocr,
            entities=_entities_dict(combined))
    raise MultimodalError(f"unknown modality: {modality}")


def multimodal_status() -> dict:
    """多模态能力状态（默认口径，如实报告不夸大）。"""
    return {
        "voice_input": "transcript_only",
        "voice_note": "只解析外部 ASR 转写文本，不录音、不接语音服务",
        "tts": "script_only",
        "tts_note": "只生成播报稿文本，不合成语音",
        "image_metadata": "enabled",
        "ocr": "disabled_by_default",
        "ocr_note": "本地 OCR 骨架默认禁用，启用须注入本地引擎，"
                    "不联网、不下载模型",
        "safety": "语音/OCR 输入永不构成授权，写/交易仍走审批门",
    }
