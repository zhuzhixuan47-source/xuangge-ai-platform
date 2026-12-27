"""协作网络准备（v0.3 多实例/联邦骨架，离线、零成本、默认不信任）。

安全姿态（R3 审计修复后，fail-closed 降级；v0.6 非对称骨架）：
- HMAC-SHA256 只能由持有同一密钥的签名者本人自验，无法核验
  对端身份。v0.6 新增 Ed25519 非对称签名（asymmetric_signing，
  纯标准库 RFC 8032）+ 公钥钉住：信封/回执可带非对称签名块，
  只有与本地钉住公钥一致且验签通过才标注
  asymmetric_signature_verified=True；自报公钥不构成身份，
  已钉住实例缺失/伪造签名一律拒绝（防降级）。
- 联邦传输仍未批准：即使非对称验签通过，委托受理 evaluate
  永不返回 acceptable，上限 needs_confirmation 人工确认；
  冒充 trusted 实例 ID 也最多走到人工确认，绝不自动放行。
- verify_*（广告/回执/共享包）没有有效自验签名一律 ok=False；
  摘要（digest）是无密钥哈希，任何人可重算，不构成可信证据。
- 外部输入严格 schema：未知字段拒绝、安全门五项全验、issued/
  expires/TTL/nonce/ID 格式与时间窗全验，可选已见登记防重放。
- 记忆共享默认 deny，显式白名单才导出；疑似密钥内容（中英文
  标签、AKIA/ghp_/JWT/Bearer/64hex 等格式、category 字段、
  整包复扫）一律剔除或整包拒绝；共享包带过期与 verify 函数。
- 联邦审计链（v0.5，R3 残余收尾；R4 锚点加固）：委托构建/
  受理判定、共享判定/导出、广告/回执核验等决策写入
  federation_audit 哈希链（data/federation_audit.sqlite3，
  复用 observability 链校验）+ DB 外 HMAC 检查点锚点
  （federation_audit.checkpoint.json/.key 独立文件），篡改/
  中间删除/重排/尾删/删库（检查点尚在）/整链重算均可检出；
  链列已存在时 NULL 哈希行不回填洗白，校验失败拒绝追加。
  构造/list/verify/status 真只读，不建库。链上只存事件/对端/
  决策/结构化脱敏预览/摘要，任务原文、记忆内容与密钥永不入链。

本模块不联网、不监听端口、不发请求；真实传输留待 Cameron
批准后再接（届时须传输层认证，并评估经审计密码库/密钥库）。
外部输入永不构成授权，执行仍走本地安全门与审批。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import time
import unicodedata
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .asymmetric_signing import (
    AsymmetricSigningError, PinStore, SigningKeypair,
    asymmetric_signing_status, validate_signature_block)
from .observability import (
    AUDIT_CHAINS, chain_values, checkpoint_issues,
    checkpoint_paths, ensure_chain_columns, readonly_uri,
    verify_chain, write_audit_checkpoint)

SCHEMA_VERSION = 1
MAX_TEXT_CHARS = 4000
MAX_CRITERIA = 20
MAX_CAPABILITIES = 32
MAX_DELEGATION_TTL_SECONDS = 7 * 24 * 3600
MAX_BUDGET_USD = 5.0
MAX_SHARE_ITEMS = 500
MAX_IDENTITY_FILE_BYTES = 16 * 1024
CLOCK_SKEW_SECONDS = 300
MIN_TTL_SECONDS = 60

# 可委托能力白名单：只读/摘要类。写/交易/代码/电脑控制永不委托。
DELEGABLE_CAPABILITIES = frozenset({
    "project.read", "memory.read", "task.summarize", "task.review",
    "research.public", "research.quant", "text.process",
})
# 明确永不委托（广告里出现即拒绝，防对端谎报可委托面）。
NEVER_DELEGABLE = frozenset({
    "project.write", "paper.trade", "okx.readonly", "code.run",
    "tests.run", "web.read", "computer.read", "computer.control",
    "business.research", "backtest.offline", "memory.write",
    "task.route",
})

TRUST_LEVELS = ("untrusted", "known", "trusted", "self")
# 每级信任允许受理的委托能力（self 为本机内部，不经联邦）。
_TRUST_CAPABILITIES: dict[str, frozenset[str]] = {
    "untrusted": frozenset(),
    "known": frozenset({"task.summarize", "task.review"}),
    "trusted": DELEGABLE_CAPABILITIES,
    "self": DELEGABLE_CAPABILITIES,
}
# 外部实例可登记的信任级别（self 永不可登记给外部实例）。
_EXTERNAL_TRUST_LEVELS = frozenset({"known", "trusted"})

# 广告安全门五项全验，值必须与此完全一致（类型亦然）。
_EXPECTED_SAFETY_GATES = {
    "write_requires_local_approval": True,
    "trading_delegable": False,
    "code_execution_delegable": False,
    "memory_sharing_default": "deny",
    "accepts_delegation_from_untrusted": False,
}

_RECEIPT_STATUSES = frozenset(
    {"accepted", "rejected", "completed", "failed"})
_AUDIT_VERDICTS = frozenset({"", "PASS", "FAIL"})

_INSTANCE_ID_RE = re.compile(r"^xg-[0-9a-f]{16}$")
_DELEGATION_ID_RE = re.compile(r"^dlg-[0-9a-f]{32}$")
_RECEIPT_ID_RE = re.compile(r"^rcpt-[0-9a-f]{32}$")
_SHARE_ID_RE = re.compile(r"^pkg-[0-9a-f]{32}$")
_NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{16}$")

# 疑似密钥格式（F04 扩围）：云厂商/GitHub/JWT/Bearer/64hex/
# 私钥头/URL 内嵌口令/中文密码等。扫描前做 NFKC + 去零宽字符，
# 标签另做去分隔符 + leetspeak 归一化，防 api key / a.p.i-k.e.y /
# p@ssw0rd / 全角字符等绕过。
_SECRET_PATTERNS = tuple(re.compile(p) for p in (
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    r"(?i)\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b",
    r"\bgh[pousr]_[A-Za-z0-9]{20,}\b",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b",
    r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}\b",
    r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b",
    r"\b(?:glpat-|npm_|whsec_|xai-)[A-Za-z0-9_-]{16,}\b",
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b",
    r"\bAIza[0-9A-Za-z_-]{20,}\b",
    r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b",
    r"\b[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b",
    r"(?i)\bBearer[ \t]+[A-Za-z0-9._~+/=_-]{4,}",
    r"\b[0-9a-fA-F]{64}\b",
    r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@",
    r"(?:密码|口令|密钥|秘钥|令牌|凭证|私钥|访问密钥|认证码)"
    r"\s*(?:是|为|[:：=])\s*\S+",
    r"(?:密码|口令|密钥|秘钥|令牌|私钥)"
    r"\s*[A-Za-z0-9!@#$%^&*._-]{6,}",
))
_SECRET_LABELS = (
    "apikey", "secretkey", "secret", "password", "passwd",
    "passphrase", "privatekey", "credential", "accesstoken",
    "authtoken", "accesskey", "authkey", "token", "pwd",
    # 中文标签同样归一化扫描，防「密 码 是 …」空格拆分绕过。
    "密码", "口令", "密钥", "秘钥", "令牌", "私钥", "凭证",
)
# 西里尔/希腊同形字映射，防 аpi_key 一类视觉绕过。
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x",
    "у": "y", "і": "i", "ј": "j", "ѕ": "s", "һ": "h", "ԁ": "d",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H",
    "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X",
    "α": "a", "ο": "o", "ρ": "p", "τ": "t", "χ": "x", "ι": "i",
})
_LEET = str.maketrans({"@": "a", "4": "a", "0": "o", "1": "i",
                       "3": "e", "5": "s", "7": "t", "$": "s"})
# 未被显式白名单的敏感 category 默认剔除（F04 category 过滤）。
_SENSITIVE_CATEGORIES = (
    "private", "sensitive", "confidential", "personal",
    "私有", "私密", "敏感", "机密", "个人", "密码", "密钥",
)


class FederationError(ValueError):
    """联邦骨架输入不合法（清单/信封/回执/策略校验失败）。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _moment(value: datetime | None) -> datetime:
    if value is None:
        return _now()
    if not isinstance(value, datetime):
        raise FederationError("时间必须是 datetime")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return _moment(moment).isoformat(timespec="seconds")


def _parse_iso(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip() \
            or len(value) > 64:
        raise FederationError(f"{field_name} 必须是 ISO8601 时间字符串")
    _reject_controls(value, field_name)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FederationError(f"{field_name} 时间格式不合法") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _check_canonical_value(value: Any, depth: int = 0) -> None:
    """R5 低危：canonical 只接受 JSON 原生类型，非 str 键/tuple
    （与 list 同编码造成签名歧义）/集合/自定义对象一律拒绝。"""
    if depth > 64:
        raise FederationError("载荷嵌套过深")
    if value is None or isinstance(value, (bool, str, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise FederationError("载荷含非有限数值")
        return
    if isinstance(value, list):
        for item in value:
            _check_canonical_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise FederationError("载荷键必须是字符串")
            _check_canonical_value(item, depth + 1)
        return
    raise FederationError(
        f"载荷含不可 canonical 化类型 {type(value).__name__}")


def _canonical(payload: dict) -> bytes:
    if not isinstance(payload, dict):
        raise FederationError("载荷必须是对象")
    _check_canonical_value(payload)
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False
                          ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise FederationError("载荷不可序列化") from exc


def _digest(payload: dict) -> str:
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _sign(payload: dict, secret: bytes) -> str:
    return hmac.new(secret, _canonical(payload),
                    hashlib.sha256).hexdigest()


def _reject_controls(value: str, field_name: str, *,
                     allow_newline: bool = False) -> None:
    """F12：拒绝控制/格式字符（NUL、ESC、C1、双向覆盖、零宽等）。"""
    for ch in value:
        if allow_newline and ch in ("\n", "\t"):
            continue
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs") \
                or ch in ("\u2028", "\u2029", "\ufeff"):
            raise FederationError(f"{field_name} 含控制字符，拒绝")


def _check_text(value: Any, field_name: str, *, required: bool = True,
                max_chars: int = MAX_TEXT_CHARS,
                allow_newline: bool = False) -> str:
    if not isinstance(value, str):
        raise FederationError(f"{field_name} 必须是字符串")
    if len(value) > max_chars:
        raise FederationError(f"{field_name} 超过 {max_chars} 字上限")
    _reject_controls(value, field_name, allow_newline=allow_newline)
    text = value.strip()
    if required and not text:
        raise FederationError(f"{field_name} 不能为空")
    return text


def _check_instance_id(value: Any, field_name: str = "instance_id") -> str:
    if not isinstance(value, str) or not _INSTANCE_ID_RE.fullmatch(value):
        raise FederationError(
            f"{field_name} 格式不合法（应为 xg-<16位十六进制>）")
    return value


def _exact_keys(obj: Any, expected: frozenset[str], label: str) -> dict:
    if not isinstance(obj, dict):
        raise FederationError(f"{label} 必须是对象")
    keys = set(obj.keys())
    if keys != set(expected):
        unknown = sorted(str(k) for k in keys - set(expected))
        missing = sorted(set(expected) - keys)
        raise FederationError(
            f"{label} 字段不合法（未知字段 {unknown}，"
            f"缺失字段 {missing}）")
    return obj


def _check_schema_kind(obj: dict, kind: str, label: str) -> None:
    if obj.get("kind") != kind:
        raise FederationError(f"{label} kind 不合法")
    version = obj.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise FederationError(f"{label} schema_version 不支持")


def _check_digest_field(obj: dict, body: dict, label: str) -> None:
    digest = obj.get("digest")
    signature = obj.get("signature")
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise FederationError(f"{label} digest 格式不合法")
    if not isinstance(signature, str) \
            or not _DIGEST_RE.fullmatch(signature):
        raise FederationError(f"{label} signature 格式不合法")
    if not hmac.compare_digest(digest, _digest(body)):
        raise FederationError(f"{label} 摘要不匹配（被篡改）")


def _body_of(obj: dict) -> dict:
    return {k: v for k, v in obj.items()
            if k not in ("digest", "signature",
                         "asymmetric_signature")}


def _exact_keys_either(obj: Any, base: frozenset[str],
                       label: str) -> dict:
    """严 schema：基础字段，或基础字段+asymmetric_signature。"""
    if not isinstance(obj, dict):
        raise FederationError(f"{label} 必须是对象")
    keys = set(obj.keys())
    if keys == set(base):
        return obj
    if keys == set(base) | {"asymmetric_signature"}:
        try:
            validate_signature_block(obj["asymmetric_signature"])
        except AsymmetricSigningError as exc:
            raise FederationError(
                f"{label}非对称签名块不合法：{exc}") from exc
        return obj
    unknown = sorted(str(k) for k in keys - set(base)
                     - {"asymmetric_signature"})
    missing = sorted(set(base) - keys)
    raise FederationError(
        f"{label} 字段不合法（未知字段 {unknown}，"
        f"缺失字段 {missing}）")


def _asymmetric_verdict(obj: dict, body: dict, *, signer_id: str,
                        context: str,
                        pin_store: PinStore | None,
                        signed_at: datetime,
                        now: datetime) -> dict:
    """非对称验签判定（钉住核验/未钉住/缺失防降级）。

    R5 M1：required 口径为该实例存在任意钉住记录（含
    revoked/expired/retiring/未生效），不再只看当前有效
    pin——撤销/过期后去掉签名块降级回 HMAC/未核验口径
    一律拒绝。带签名块但 pin_store=None 同样拒绝（无法
    核验的自报公钥不放行到未核验通道）。
    返回 {verified, present, required, reason}。
    """
    if pin_store is not None and not isinstance(pin_store, PinStore):
        raise FederationError("pin_store 必须是 PinStore")
    block = obj.get("asymmetric_signature")
    required = pin_store is not None and pin_store.has_any_pin(
        signer_id)
    if block is None:
        return {"verified": False, "present": False,
                "required": required,
                "reason": ("该实例存在钉住记录（含已撤销/过期/"
                           "退役）但缺少非对称签名"
                           "（防降级拒绝）" if required else
                           "未提供非对称签名，HMAC 无法核验对端身份")}
    if pin_store is None:
        return {"verified": False, "present": True,
                "required": True,
                "reason": "带非对称签名块但未提供钉住表，"
                          "自报公钥无法核验，拒绝"}
    verdict = pin_store.verify_payload(
        signer_id, body, block, context=context,
        signed_at=signed_at, now=now)
    return {"verified": bool(verdict["verified"]), "present": True,
            "required": True, "reason": verdict["reason"],
            "key_id": verdict.get("key_id", "")}


def _validate_ttl(ttl_seconds: Any, label: str) -> int:
    if type(ttl_seconds) is not int \
            or not MIN_TTL_SECONDS <= ttl_seconds \
            <= MAX_DELEGATION_TTL_SECONDS:
        raise FederationError(f"{label}有效期须在 60 秒到 7 天之间")
    return ttl_seconds


def _validate_window(issued_raw: Any, expires_raw: Any, *,
                     now: datetime, label: str,
                     check_expiry: bool = True
                     ) -> tuple[datetime, datetime]:
    """F05：issued 必查（不得来自未来）、TTL 有界、过期拒绝。"""
    issued = _parse_iso(issued_raw, "issued_at")
    expires = _parse_iso(expires_raw, "expires_at")
    ttl = (expires - issued).total_seconds()
    if ttl < MIN_TTL_SECONDS or ttl > MAX_DELEGATION_TTL_SECONDS:
        raise FederationError(
            f"{label}有效期不合法（issued/expires 间隔须在 "
            "60 秒到 7 天之间）")
    if issued > now + timedelta(seconds=CLOCK_SKEW_SECONDS):
        raise FederationError(f"{label} issued_at 来自未来，拒绝")
    if check_expiry and expires <= now:
        raise FederationError(f"{label}已过期")
    return issued, expires


def _contains_secret(text: str) -> bool:
    """疑似密钥扫描（F04）：格式正则 + 归一化标签 + 64hex。"""
    cleaned = unicodedata.normalize("NFKC", text)
    cleaned = cleaned.translate(_CONFUSABLES)
    cleaned = "".join(
        ch for ch in cleaned
        if unicodedata.category(ch) != "Cf")
    for pattern in _SECRET_PATTERNS:
        if pattern.search(cleaned):
            return True
    compact = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "",
                     cleaned.lower().translate(_LEET))
    if any(label in compact for label in _SECRET_LABELS):
        return True
    if re.search(r"[0-9a-f]{64}", compact):
        return True
    return False


def _reject_secret_text(text: str, field_name: str) -> None:
    if _contains_secret(text):
        raise FederationError(f"{field_name} 含疑似密钥内容，拒绝")


def _validate_secret(secret: Any) -> bytes:
    """F09：密钥至少 32 字节且拒低熵（全同/重复/口令式/顺序）。"""
    if not isinstance(secret, (bytes, bytearray)):
        raise FederationError("实例密钥必须是 bytes")
    key = bytes(secret)
    if len(key) < 32:
        raise FederationError("实例密钥至少 32 字节")
    if len(key) > 1024:
        raise FederationError("实例密钥过长")
    if all(32 <= b <= 126 for b in key):
        raise FederationError(
            "实例密钥疑似口令/文本编码（低熵），拒绝；"
            "请使用随机字节")
    counts = Counter(key)
    entropy = -sum((n / len(key)) * math.log2(n / len(key))
                   for n in counts.values())
    if len(counts) < 18 or entropy < 4.0 \
            or max(counts.values()) > max(4, len(key) // 8):
        raise FederationError("实例密钥熵过低，拒绝")
    for period in range(1, len(key) // 2 + 1):
        if all(key[i] == key[i % period] for i in range(len(key))):
            raise FederationError("实例密钥为重复模式（低熵），拒绝")
    diffs = {(key[i + 1] - key[i]) % 256 for i in range(len(key) - 1)}
    if len(diffs) == 1:
        raise FederationError("实例密钥为顺序模式（低熵），拒绝")
    return key


def _signature_verdict(body: dict, signature: Any,
                       identity: InstanceIdentity | None,
                       signer_id: str) -> tuple[bool, str]:
    """HMAC 只能签名者自验；无有效自验签名一律未核验（F02/F03）。"""
    if identity is None:
        return False, ("未提供签名者本机身份，HMAC 签名无法核验"
                       "（骨架阶段无非对称签名，fail-closed）")
    if not isinstance(identity, InstanceIdentity):
        raise FederationError("identity 必须是 InstanceIdentity")
    if identity.instance_id != signer_id:
        return False, ("核验身份与签名者不一致：HMAC 需对端密钥"
                       "才能验签，本机无法核验对端签名")
    if not identity.verify(body, signature):
        return False, "签名不匹配"
    return True, ""


def _check_seen_registry(seen: Any, label: str) -> set | None:
    if seen is None:
        return None
    if not isinstance(seen, set) \
            or not all(isinstance(k, str) for k in seen):
        raise FederationError(f"{label} 必须是字符串集合或 None")
    return seen


# ------------------------------------------------------------ 实例身份
@dataclass(frozen=True)
class InstanceIdentity:
    """本机实例身份。secret 只存本机，永不进广告清单。

    直构造同样校验（__post_init__）：ID 必须由密钥派生、密钥
    强度达标，杜绝伪造身份对象。
    """

    instance_id: str
    display_name: str
    created_at: str
    _secret: bytes = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_secret",
                           _validate_secret(self._secret))
        _check_instance_id(self.instance_id)
        derived = "xg-" + hashlib.sha256(self._secret).hexdigest()[:16]
        if self.instance_id != derived:
            raise FederationError("实例 ID 与密钥不匹配")
        object.__setattr__(self, "display_name", _check_text(
            self.display_name, "display_name", max_chars=80))
        _reject_secret_text(self.display_name, "display_name")
        created = _parse_iso(self.created_at, "created_at")
        if _iso(created) != self.created_at:
            raise FederationError("created_at 必须是规范 ISO8601 时间")

    @property
    def key_fingerprint(self) -> str:
        return hashlib.sha256(self._secret).hexdigest()[:16]

    def sign(self, payload: dict) -> str:
        if not isinstance(payload, dict):
            raise FederationError("签名载荷必须是对象")
        try:
            return _sign(payload, self._secret)
        except (TypeError, ValueError) as exc:
            raise FederationError("签名载荷不可序列化") from exc

    def verify(self, payload: dict, signature: Any) -> bool:
        if not isinstance(payload, dict) \
                or not isinstance(signature, str) \
                or not _DIGEST_RE.fullmatch(signature):
            return False
        try:
            expected = self.sign(payload)
        except FederationError:
            return False
        return hmac.compare_digest(expected, signature)


def create_identity(display_name: str = "轩哥AI智能体平台",
                    *, secret: bytes | None = None,
                    now: datetime | None = None) -> InstanceIdentity:
    name = _check_text(display_name, "display_name", max_chars=80)
    key = _validate_secret(
        secret if secret is not None else secrets.token_bytes(32))
    instance_id = "xg-" + hashlib.sha256(key).hexdigest()[:16]
    return InstanceIdentity(instance_id=instance_id, display_name=name,
                            created_at=_iso(_moment(now)),
                            _secret=key)


_IDENTITY_WARNING = "本机联邦签名密钥，切勿外发或进备份/仓库"
_IDENTITY_KEYS = frozenset({
    "instance_id", "display_name", "created_at", "secret_hex",
    "warning"})


def _fsync_dir(parent: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _is_link_or_junction(path: Path) -> bool:
    """Symlink / Windows junction / reparse point（R5 M7）。"""
    try:
        info = Path(path).lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _check_no_link_ancestors(path: Path, label: str) -> None:
    absolute = Path(path).absolute()
    for candidate in (absolute, *absolute.parents):
        if _is_link_or_junction(candidate):
            raise FederationError(
                f"{label}路径含链接/junction 祖先"
                f"（{candidate.name or candidate}），拒绝")


def _tighten_parent(parent: Path, label: str) -> None:
    """既有父目录权限过宽：POSIX 收紧 0700，收不紧拒绝。"""
    if os.name != "posix":
        return
    try:
        info = parent.stat()
    except OSError as exc:
        raise FederationError(f"{label}目录不可访问") from exc
    if not info.st_mode & 0o077:
        return
    getuid = getattr(os, "getuid", None)
    resolved = parent.resolve()
    if getuid is None or info.st_uid != getuid() \
            or resolved == Path(parent.anchor) \
            or resolved == Path.cwd().resolve() \
            or resolved == Path.home().resolve():
        raise FederationError(
            f"{label}父目录权限过宽且无法收紧，拒绝落盘")
    try:
        os.chmod(parent, 0o700)
    except OSError as exc:
        raise FederationError(
            f"{label}父目录权限过宽且无法收紧，拒绝落盘") from exc
    if parent.stat().st_mode & 0o077:
        raise FederationError(f"{label}父目录权限过宽，拒绝落盘")


def _prepare_parent(path: Path, label: str) -> Path:
    _check_no_link_ancestors(path, label)
    parent = Path(path).parent
    missing = []
    cursor = parent.absolute()
    while not cursor.exists():
        missing.append(cursor)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    try:
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
            if _is_link_or_junction(directory):
                raise FederationError(f"{label}目录是链接，拒绝落盘")
            if os.name == "posix":
                os.chmod(directory, 0o700)
    except FederationError:
        raise
    except OSError as exc:
        raise FederationError(f"{label}目录不可创建") from exc
    _check_no_link_ancestors(path, label)
    _tighten_parent(parent, label)
    return parent


def save_identity(identity: InstanceIdentity, path: Path, *,
                  overwrite: bool = False) -> Path:
    """安全落盘本机身份（F08）。

    不可预测临时名 + O_EXCL/O_NOFOLLOW + 0600 + fsync；目标或
    父目录为链接一律拒绝；默认不覆盖已有身份文件。
    """
    if not isinstance(identity, InstanceIdentity):
        raise FederationError("identity 必须是 InstanceIdentity")
    path = Path(path)
    if _is_link_or_junction(path):
        raise FederationError("身份文件路径是链接，拒绝落盘")
    if path.exists() and not overwrite:
        raise FederationError("身份文件已存在，拒绝覆盖")
    parent = _prepare_parent(path, "身份文件")
    payload = {
        "instance_id": identity.instance_id,
        "display_name": identity.display_name,
        "created_at": identity.created_at,
        "secret_hex": identity._secret.hex(),
        "warning": _IDENTITY_WARNING,
    }
    data = json.dumps(payload, ensure_ascii=False,
                      indent=2).encode("utf-8")
    tmp = parent / f".{path.name}.{secrets.token_hex(16)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL \
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
    except OSError as exc:
        raise FederationError("身份临时文件不可创建") from exc
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        _check_no_link_ancestors(path, "身份文件")
        if overwrite:
            os.replace(tmp, path)
        else:
            # link 不覆盖已有目标，杜绝检查-替换竞态。
            os.link(tmp, path)
            tmp.unlink()
        if os.name == "posix":
            os.chmod(path, 0o600)
        _fsync_dir(parent)
    except FederationError:
        raise
    except OSError as exc:
        raise FederationError("身份文件落盘失败") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            if tmp.exists() and not _is_link_or_junction(tmp):
                tmp.unlink()
        except OSError:
            pass
    return path


def load_identity(path: Path) -> InstanceIdentity:
    """加载本机身份：拒链接、限大小、严 schema、查权限（F08）。"""
    path = Path(path)
    _check_no_link_ancestors(path, "身份文件")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise FederationError("实例身份文件不可读或损坏") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FederationError("实例身份文件不是普通文件")
        if info.st_size > MAX_IDENTITY_FILE_BYTES:
            raise FederationError("实例身份文件过大，拒绝加载")
        if os.name == "posix" and info.st_mode & 0o077:
            raise FederationError(
                "实例身份文件权限过宽（应为 0600），拒绝加载")
        chunks = []
        remaining = MAX_IDENTITY_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except FederationError:
        raise
    except OSError as exc:
        raise FederationError("实例身份文件不可读或损坏") from exc
    finally:
        os.close(fd)
    if len(raw) > MAX_IDENTITY_FILE_BYTES:
        raise FederationError("实例身份文件过大，拒绝加载")

    def _no_dupes(pairs: list) -> dict:
        obj: dict = {}
        for key, value in pairs:
            if key in obj:
                raise FederationError("实例身份文件含重复字段")
            obj[key] = value
        return obj

    try:
        payload = json.loads(raw.decode("utf-8"),
                             object_pairs_hook=_no_dupes)
    except FederationError:
        raise
    except (UnicodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise FederationError("实例身份文件不可读或损坏") from exc
    _exact_keys(payload, _IDENTITY_KEYS, "实例身份文件")
    if payload.get("warning") != _IDENTITY_WARNING:
        raise FederationError("实例身份文件格式不合法")
    secret_hex = payload.get("secret_hex")
    if not isinstance(secret_hex, str) \
            or not re.fullmatch(r"[0-9a-f]{64,2048}", secret_hex) \
            or len(secret_hex) % 2:
        raise FederationError("实例密钥编码损坏")
    secret = bytes.fromhex(secret_hex)
    identity = create_identity(payload.get("display_name"),
                               secret=secret)
    if identity.instance_id != payload.get("instance_id"):
        raise FederationError("实例 ID 与密钥不匹配（文件被篡改？）")
    created_at = payload.get("created_at")
    if not isinstance(created_at, str) \
            or _iso(_parse_iso(created_at, "created_at")) != created_at:
        raise FederationError("created_at 格式不合法")
    object.__setattr__(identity, "created_at", created_at)
    return identity


# ------------------------------------------------------------ 能力广告
_ADVERTISEMENT_KEYS = frozenset({
    "schema_version", "kind", "instance_id", "display_name",
    "platform_version", "key_fingerprint", "capabilities",
    "safety_gates", "issued_at", "expires_at", "digest",
    "signature"})


def _validate_capabilities(caps: Any, *, strict_list: bool = False
                           ) -> list[str]:
    if strict_list:
        if type(caps) is not list:
            raise FederationError("capabilities 必须是列表")
    elif not isinstance(caps, (list, tuple)):
        raise FederationError("capabilities 必须是非空列表")
    if not caps:
        raise FederationError("capabilities 必须是非空列表")
    if len(caps) > MAX_CAPABILITIES:
        raise FederationError("capabilities 数量超限")
    out: list[str] = []
    for cap in caps:
        if not isinstance(cap, str) or not cap.strip():
            raise FederationError("capability 必须是非空字符串")
        if strict_list and cap != cap.strip():
            raise FederationError("capability 含多余空白")
        _reject_controls(cap, "capability")
        cap = cap.strip()
        if cap in NEVER_DELEGABLE:
            raise FederationError(f"能力 {cap} 永不委托，不得广告")
        if cap not in DELEGABLE_CAPABILITIES:
            raise FederationError(f"未知/不可委托能力 {cap}")
        out.append(cap)
    if strict_list and len(set(out)) != len(out):
        raise FederationError("capabilities 含重复项")
    return out


def build_capability_advertisement(
        identity: InstanceIdentity,
        capabilities: Any = None,
        *, now: datetime | None = None,
        ttl_seconds: int = 24 * 3600) -> dict:
    """生成本地签名能力广告清单（不联网，离线可校验）。"""
    if not isinstance(identity, InstanceIdentity):
        raise FederationError("identity 必须是 InstanceIdentity")
    caps = list(capabilities) if capabilities is not None else sorted(
        DELEGABLE_CAPABILITIES)
    _validate_capabilities(caps)
    _validate_ttl(ttl_seconds, "广告")
    moment = _moment(now)
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "capability_advertisement",
        "instance_id": identity.instance_id,
        "display_name": identity.display_name,
        "platform_version": __version__,
        "key_fingerprint": identity.key_fingerprint,
        "capabilities": sorted(set(caps)),
        "safety_gates": dict(_EXPECTED_SAFETY_GATES),
        "issued_at": _iso(moment),
        "expires_at": _iso(moment + timedelta(seconds=ttl_seconds)),
    }
    return {**body, "digest": _digest(body),
            "signature": identity.sign(body)}


def verify_advertisement(manifest: Any, *,
                         identity: InstanceIdentity | None = None,
                         now: datetime | None = None) -> dict:
    """校验广告清单：严 schema/五门全验/时间窗/摘要/自验签名。

    无有效自验签名（未提供签名者身份、身份不一致或签名不匹配）
    一律 ok=False（F03）；清单完整不等于可信，trust 恒 untrusted。
    """
    _exact_keys(manifest, _ADVERTISEMENT_KEYS, "广告清单")
    _check_schema_kind(manifest, "capability_advertisement", "广告清单")
    _check_instance_id(manifest.get("instance_id"))
    _check_text(manifest.get("display_name"), "display_name",
                max_chars=80)
    _reject_secret_text(manifest["display_name"], "display_name")
    _check_text(manifest.get("platform_version"), "platform_version",
                max_chars=32)
    fingerprint = manifest.get("key_fingerprint")
    if not isinstance(fingerprint, str) \
            or not _FINGERPRINT_RE.fullmatch(fingerprint):
        raise FederationError("key_fingerprint 格式不合法")
    caps = _validate_capabilities(manifest.get("capabilities"),
                                  strict_list=True)
    gates = manifest.get("safety_gates")
    if not isinstance(gates, dict) \
            or set(gates.keys()) != set(_EXPECTED_SAFETY_GATES) \
            or any(gates[k] is not v if isinstance(v, bool)
                   else gates[k] != v
                   for k, v in _EXPECTED_SAFETY_GATES.items()):
        raise FederationError(
            "广告安全门声明不合法（五项须全部为安全值）")
    _validate_window(manifest.get("issued_at"),
                     manifest.get("expires_at"),
                     now=_moment(now), label="广告清单")
    body = _body_of(manifest)
    _check_digest_field(manifest, body, "广告清单")
    verified, reason = _signature_verdict(
        body, manifest.get("signature"), identity,
        manifest["instance_id"])
    if verified and identity is not None \
            and identity.key_fingerprint != fingerprint:
        verified, reason = False, "key_fingerprint 与签名者不一致"
    result = {"ok": verified,
              "instance_id": manifest["instance_id"],
              "capabilities": sorted(set(caps)),
              "signature_verified": verified,
              "trust": "untrusted",
              "note": "清单完整性通过不等于可信；信任须本地显式分级"}
    if not verified:
        result["reason"] = reason
    return result


# ------------------------------------------------------------ 信任分级
@dataclass
class TrustRegistry:
    """本地信任分级表：默认 untrusted，显式登记才升级。

    直构造与事后篡改都校验（F07）：self/未知级别/坏 ID 一律
    拒绝，level_of 对被篡改的条目 fail-closed 报错。
    """

    levels: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.levels, dict):
            raise FederationError("levels 必须是对象")
        cleaned: dict[str, str] = {}
        for instance_id, level in self.levels.items():
            _check_instance_id(instance_id)
            if level == "untrusted":
                continue
            if level not in _EXTERNAL_TRUST_LEVELS:
                raise FederationError(
                    "外部实例信任只能设 untrusted/known/trusted")
            cleaned[instance_id] = level
        self.levels = cleaned

    def level_of(self, instance_id: str) -> str:
        _check_instance_id(instance_id)
        level = self.levels.get(instance_id, "untrusted")
        if level != "untrusted" \
                and level not in _EXTERNAL_TRUST_LEVELS:
            raise FederationError(
                "信任表条目不合法（疑似被篡改），fail-closed")
        return level

    def set_level(self, instance_id: str, level: str) -> None:
        _check_instance_id(instance_id)
        if level not in TRUST_LEVELS or level == "self":
            raise FederationError(
                "外部实例信任只能设 untrusted/known/trusted")
        if level == "untrusted":
            self.levels.pop(instance_id, None)
        else:
            self.levels[instance_id] = level

    def allowed_capabilities(self, instance_id: str) -> frozenset[str]:
        return _TRUST_CAPABILITIES[self.level_of(instance_id)]

    def to_dict(self) -> dict:
        levels = {instance_id: self.level_of(instance_id)
                  for instance_id in list(self.levels.keys())}
        return {"default": "untrusted",
                "levels": {k: v for k, v in levels.items()
                           if v != "untrusted"}}


# ------------------------------------------------------------ 委托协议
_ENVELOPE_KEYS = frozenset({
    "schema_version", "kind", "delegation_id", "from_instance",
    "to_instance", "task", "acceptance_criteria", "capability",
    "budget_usd", "nonce", "issued_at", "expires_at", "digest",
    "signature"})


def _validate_criteria(criteria: Any, *,
                       strict_list: bool = False) -> list[str]:
    if strict_list:
        if type(criteria) is not list:
            raise FederationError("委托必须带验收标准（非空列表）")
    elif not isinstance(criteria, (list, tuple)):
        raise FederationError("委托必须带验收标准（非空列表）")
    if not criteria:
        raise FederationError("委托必须带验收标准（非空列表）")
    if len(criteria) > MAX_CRITERIA:
        raise FederationError("验收标准数量超限")
    out = [_check_text(item, "acceptance_criteria")
           for item in criteria]
    for item in out:
        _reject_secret_text(item, "acceptance_criteria")
    if len(set(out)) != len(out):
        raise FederationError("验收标准含重复项")
    return out


def _validate_budget(budget: Any) -> float:
    if not isinstance(budget, (int, float)) \
            or isinstance(budget, bool) \
            or not math.isfinite(float(budget)) \
            or not 0 <= float(budget) <= MAX_BUDGET_USD:
        raise FederationError(
            f"委托预算须在 0..{MAX_BUDGET_USD} USD")
    return float(budget)


def build_delegation_envelope(
        identity: InstanceIdentity, *, to_instance: str, task: str,
        acceptance_criteria: Any, capability: str,
        budget_usd: float = 0.0, ttl_seconds: int = 3600,
        now: datetime | None = None, nonce: str | None = None,
        signing_keypair: SigningKeypair | None = None) -> dict:
    """构造委托信封（本地签名，不发送）。

    signing_keypair 给定时附 Ed25519 非对称签名块；对端只有
    钉住对应公钥才能核验身份，自报公钥本身不构成信任。
    """
    if signing_keypair is not None and not isinstance(
            signing_keypair, SigningKeypair):
        raise FederationError("signing_keypair 必须是 SigningKeypair")
    if not isinstance(identity, InstanceIdentity):
        raise FederationError("identity 必须是 InstanceIdentity")
    _check_instance_id(to_instance, "to_instance")
    if to_instance == identity.instance_id:
        raise FederationError("委托收件人不能是本实例")
    task_text = _check_text(task, "task", allow_newline=True)
    _reject_secret_text(task_text, "task")
    criteria = _validate_criteria(acceptance_criteria)
    _validate_capabilities([capability])
    budget = _validate_budget(budget_usd)
    _validate_ttl(ttl_seconds, "委托")
    if nonce is not None and (not isinstance(nonce, str)
                              or not _NONCE_RE.fullmatch(nonce)):
        raise FederationError("nonce 必须是 16-64 位十六进制")
    moment = _moment(now)
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "delegation_envelope",
        "delegation_id": "dlg-" + secrets.token_hex(16),
        "from_instance": identity.instance_id,
        "to_instance": to_instance,
        "task": task_text,
        "acceptance_criteria": criteria,
        "capability": capability,
        "budget_usd": budget,
        "nonce": nonce or secrets.token_hex(16),
        "issued_at": _iso(moment),
        "expires_at": _iso(moment + timedelta(seconds=ttl_seconds)),
    }
    result = {**body, "digest": _digest(body),
              "signature": identity.sign(body)}
    if signing_keypair is not None:
        result["asymmetric_signature"] = signing_keypair.sign_payload(
            body, context="delegation_envelope")
    return result


def _validate_envelope(envelope: Any) -> dict:
    """信封结构全验（严 schema/ID/nonce/预算/摘要），不查过期。"""
    _exact_keys_either(envelope, _ENVELOPE_KEYS, "委托信封")
    _check_schema_kind(envelope, "delegation_envelope", "委托信封")
    delegation_id = envelope.get("delegation_id")
    if not isinstance(delegation_id, str) \
            or not _DELEGATION_ID_RE.fullmatch(delegation_id):
        raise FederationError("delegation_id 格式不合法")
    from_instance = _check_instance_id(envelope.get("from_instance"),
                                       "from_instance")
    to_instance = _check_instance_id(envelope.get("to_instance"),
                                     "to_instance")
    if from_instance == to_instance:
        raise FederationError("委托发件人与收件人不能相同")
    task = _check_text(envelope.get("task"), "task",
                       allow_newline=True)
    _reject_secret_text(task, "task")
    _validate_criteria(envelope.get("acceptance_criteria"),
                       strict_list=True)
    _validate_capabilities([envelope.get("capability")],
                           strict_list=False)
    if envelope.get("capability") not in DELEGABLE_CAPABILITIES:
        raise FederationError("capability 不可委托")
    _validate_budget(envelope.get("budget_usd"))
    nonce = envelope.get("nonce")
    if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
        raise FederationError("nonce 格式不合法")
    issued = _parse_iso(envelope.get("issued_at"), "issued_at")
    expires = _parse_iso(envelope.get("expires_at"), "expires_at")
    ttl = (expires - issued).total_seconds()
    if ttl < MIN_TTL_SECONDS or ttl > MAX_DELEGATION_TTL_SECONDS:
        raise FederationError("委托有效期不合法（TTL 须在 60 秒到 7 天）")
    _check_digest_field(envelope, _body_of(envelope), "委托信封")
    return {"delegation_id": delegation_id,
            "from_instance": from_instance,
            "to_instance": to_instance,
            "capability": envelope["capability"],
            "nonce": nonce, "issued": issued, "expires": expires}


def evaluate_delegation(envelope: Any, *, local_instance_id: str,
                        trust: TrustRegistry,
                        now: datetime | None = None,
                        seen_delegations: set | None = None,
                        pin_store: PinStore | None = None) -> dict:
    """受理判定：永不 acceptable（传输未批准，fail-closed）。

    带 Ed25519 签名块且与本地钉住公钥一致时
    asymmetric_signature_verified=True；已钉住实例缺失/伪造
    签名一律 rejected（防降级）；无钉住时 HMAC/自报公钥均
    未核验。验签通过也只到 needs_confirmation（人工确认后
    仍走本地安全门）。seen_delegations 为可选已见登记集合，
    防 delegation_id/nonce 重放（仅登记通过检查的信封）。
    """
    _check_instance_id(local_instance_id, "local_instance_id")
    if not isinstance(trust, TrustRegistry):
        raise FederationError("trust 必须是 TrustRegistry")
    seen = _check_seen_registry(seen_delegations, "seen_delegations")
    info = _validate_envelope(envelope)
    moment = _moment(now)
    level = trust.level_of(info["from_instance"])
    base = {"delegation_id": info["delegation_id"],
            "from_instance": info["from_instance"],
            "capability": info["capability"],
            "trust_level": level,
            "signature_verified": False,
            "asymmetric_signature_verified": False,
            "asymmetric_signature_present":
                "asymmetric_signature" in envelope,
            "signature_scheme": "hmac-sha256-local-only",
            "transport_approved": False,
            "decision_ceiling": "needs_confirmation"}

    def _rejected(reason: str) -> dict:
        return {**base, "decision": "rejected", "reason": reason}

    if info["to_instance"] != local_instance_id:
        return _rejected("委托收件人不是本实例")
    if info["from_instance"] == local_instance_id:
        return _rejected("外部信封冒充本实例身份")
    if info["issued"] > moment + timedelta(
            seconds=CLOCK_SKEW_SECONDS):
        return _rejected("委托 issued_at 来自未来，拒绝")
    if info["expires"] <= moment:
        return _rejected("委托已过期")
    if level == "untrusted":
        return _rejected("外部实例默认不信任，委托拒绝"
                         "（须本地显式升级信任分级）")
    if info["capability"] not in trust.allowed_capabilities(
            info["from_instance"]):
        return _rejected(
            f"信任级别 {level} 不允许能力 {info['capability']}")
    asym = _asymmetric_verdict(
        envelope, _body_of(envelope),
        signer_id=info["from_instance"],
        context="delegation_envelope", pin_store=pin_store,
        signed_at=info["issued"], now=moment)
    if asym["required"] and not asym["verified"]:
        return _rejected(asym["reason"])
    if pin_store is not None and asym["present"] \
            and not asym["verified"]:
        return _rejected(asym["reason"])
    if seen is not None:
        keys = {f"{info['from_instance']}:{info['delegation_id']}",
                f"{info['from_instance']}:nonce:{info['nonce']}"}
        if keys & seen:
            return _rejected("委托重放（delegation_id/nonce 已见）")
        seen.update(keys)
    if asym["verified"]:
        return {**base, "decision": "needs_confirmation",
                "signature_verified": True,
                "asymmetric_signature_verified": True,
                "signature_scheme": "ed25519-pinned",
                "reason": "Ed25519 签名经钉住公钥核验通过；"
                          "联邦传输未批准，受理上限仍 "
                          "needs_confirmation，须本地人工确认，"
                          "永不自动 acceptable；确认后仍走"
                          "票据/审计/审批安全门"}
    return {**base, "decision": "needs_confirmation",
            "reason": "签名未核验（" + asym["reason"] + "）："
                      "known/trusted 委托也须本地人工确认，"
                      "永不自动 acceptable；确认后仍走"
                      "票据/审计/审批安全门"}


_RECEIPT_KEYS = frozenset({
    "schema_version", "kind", "receipt_id", "delegation_id",
    "envelope_digest", "from_instance", "to_instance", "status",
    "result_summary", "result_sha256", "audit_verdict",
    "issued_at", "expires_at", "digest", "signature"})


def _validate_status_audit(status: Any, audit_verdict: Any) -> None:
    if status not in _RECEIPT_STATUSES:
        raise FederationError("回执 status 不合法")
    if audit_verdict not in _AUDIT_VERDICTS:
        raise FederationError("回执 audit_verdict 不合法")
    if status == "completed" and audit_verdict != "PASS":
        raise FederationError("completed 回执必须带审计 PASS")


def build_acceptance_receipt(
        identity: InstanceIdentity, envelope: dict, *, status: str,
        result_summary: str = "", audit_verdict: str = "",
        now: datetime | None = None,
        ttl_seconds: int = MAX_DELEGATION_TTL_SECONDS,
        signing_keypair: SigningKeypair | None = None) -> dict:
    """验收回执：绑定委托 ID/信封摘要/收发双方，本地签名，带过期。

    signing_keypair 给定时附 Ed25519 非对称签名块，对端钉住
    公钥后可核验回执来源（自报公钥不构成信任）。
    """
    if signing_keypair is not None and not isinstance(
            signing_keypair, SigningKeypair):
        raise FederationError("signing_keypair 必须是 SigningKeypair")
    if not isinstance(identity, InstanceIdentity):
        raise FederationError("identity 必须是 InstanceIdentity")
    _validate_status_audit(status, audit_verdict)
    info = _validate_envelope(envelope)
    if identity.instance_id != info["to_instance"]:
        raise FederationError("回执签名者必须是委托收件人")
    summary = _check_text(result_summary, "result_summary",
                          required=False, allow_newline=True)
    _reject_secret_text(summary, "result_summary")
    _validate_ttl(ttl_seconds, "回执")
    moment = _moment(now)
    if moment < info["issued"] - timedelta(
            seconds=CLOCK_SKEW_SECONDS):
        raise FederationError("回执 issued_at 早于委托，拒绝")
    if moment > info["expires"] + timedelta(
            seconds=MAX_DELEGATION_TTL_SECONDS):
        raise FederationError("回执距委托过期过久，拒绝")
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "acceptance_receipt",
        "receipt_id": "rcpt-" + secrets.token_hex(16),
        "delegation_id": info["delegation_id"],
        "envelope_digest": envelope["digest"],
        "from_instance": identity.instance_id,
        "to_instance": info["from_instance"],
        "status": status,
        "result_summary": summary,
        "result_sha256": hashlib.sha256(
            summary.encode("utf-8")).hexdigest(),
        "audit_verdict": audit_verdict,
        "issued_at": _iso(moment),
        "expires_at": _iso(moment + timedelta(seconds=ttl_seconds)),
    }
    result = {**body, "digest": _digest(body),
              "signature": identity.sign(body)}
    if signing_keypair is not None:
        result["asymmetric_signature"] = signing_keypair.sign_payload(
            body, context="acceptance_receipt")
    return result


def verify_receipt(receipt: Any, envelope: dict, *,
                   identity: InstanceIdentity | None = None,
                   now: datetime | None = None,
                   seen_receipts: set | None = None,
                   pin_store: PinStore | None = None) -> dict:
    """回执全验：绑定/status/audit/from-to/schema/时间窗/签名。

    Ed25519 签名块经钉住公钥核验通过即 ok=True（无需 HMAC
    身份）；已钉住实例缺失/伪造签名 ok=False（防降级）；
    无钉住时仍须 HMAC 自验，无有效签名 ok=False（F03）。
    seen_receipts 可选防重放（仅登记核验通过的回执）。
    """
    seen = _check_seen_registry(seen_receipts, "seen_receipts")
    info = _validate_envelope(envelope)
    _exact_keys_either(receipt, _RECEIPT_KEYS, "验收回执")
    _check_schema_kind(receipt, "acceptance_receipt", "验收回执")
    receipt_id = receipt.get("receipt_id")
    if not isinstance(receipt_id, str) \
            or not _RECEIPT_ID_RE.fullmatch(receipt_id):
        raise FederationError("receipt_id 格式不合法")
    if receipt.get("delegation_id") != info["delegation_id"]:
        raise FederationError("回执与委托 ID 不匹配")
    if receipt.get("envelope_digest") != envelope.get("digest"):
        raise FederationError("回执绑定的信封摘要不匹配")
    from_instance = _check_instance_id(receipt.get("from_instance"),
                                       "from_instance")
    to_instance = _check_instance_id(receipt.get("to_instance"),
                                     "to_instance")
    if from_instance != info["to_instance"] \
            or to_instance != info["from_instance"]:
        raise FederationError("回执收发双方与委托不匹配")
    _validate_status_audit(receipt.get("status"),
                           receipt.get("audit_verdict"))
    summary = _check_text(receipt.get("result_summary"),
                          "result_summary", required=False,
                          allow_newline=True)
    if summary != receipt.get("result_summary"):
        raise FederationError("result_summary 含多余空白")
    _reject_secret_text(summary, "result_summary")
    result_hash = receipt.get("result_sha256")
    if not isinstance(result_hash, str) \
            or not _DIGEST_RE.fullmatch(result_hash) \
            or not hmac.compare_digest(
                result_hash,
                hashlib.sha256(summary.encode("utf-8")).hexdigest()):
        raise FederationError("回执结果摘要哈希不匹配")
    issued, _expires = _validate_window(
        receipt.get("issued_at"), receipt.get("expires_at"),
        now=_moment(now), label="验收回执")
    if issued < info["issued"] - timedelta(
            seconds=CLOCK_SKEW_SECONDS):
        raise FederationError("回执 issued_at 早于委托，拒绝")
    if issued > info["expires"] + timedelta(
            seconds=MAX_DELEGATION_TTL_SECONDS):
        raise FederationError("回执距委托过期过久，拒绝")
    body = _body_of(receipt)
    _check_digest_field(receipt, body, "验收回执")
    moment = _moment(now)
    asym = _asymmetric_verdict(
        receipt, body, signer_id=from_instance,
        context="acceptance_receipt", pin_store=pin_store,
        signed_at=issued, now=moment)
    hmac_verified, hmac_reason = _signature_verdict(
        body, receipt.get("signature"), identity, from_instance)
    if asym["present"]:
        # 带非对称块就必须经钉住核验，不回退 HMAC（防混淆降级）。
        verified = asym["verified"]
        reason = asym["reason"]
    elif asym["required"]:
        verified, reason = False, asym["reason"]
    else:
        verified, reason = hmac_verified, hmac_reason
    if verified and seen is not None:
        keys = {f"{from_instance}:{receipt_id}",
                f"{from_instance}:delegation:{info['delegation_id']}"}
        if keys & seen:
            return {"ok": False, "status": receipt["status"],
                    "signature_verified": True,
                    "asymmetric_signature_verified":
                        asym["verified"],
                    "reason": "回执重放（receipt_id/委托已见）"}
        seen.update(keys)
    result = {"ok": verified, "status": receipt["status"],
              "signature_verified": verified,
              "asymmetric_signature_verified": asym["verified"],
              "asymmetric_signature_present": asym["present"],
              "signature_scheme": "ed25519-pinned"
              if asym["verified"] else "hmac-sha256-local-only",
              "transport_approved": False}
    if not verified:
        result["reason"] = reason
    return result


# ------------------------------------------------------------ 记忆共享
_SHARE_PACKAGE_KEYS = frozenset({
    "schema_version", "kind", "allowed", "share_id",
    "from_instance", "to_instance", "namespace", "items",
    "dropped", "issued_at", "expires_at", "digest", "signature"})
_SHARE_ITEM_KEYS = frozenset({"text", "category", "namespace"})
_WHITELIST_ENTRY_KEYS = frozenset({
    "instance_id", "namespace", "categories", "expires_at"})


def _validate_namespace(namespace: Any) -> str:
    ns = _check_text(namespace, "namespace", max_chars=64)
    if ns != namespace:
        raise FederationError("namespace 含多余空白")
    if "*" in ns or "?" in ns:
        raise FederationError("namespace 不得含通配符（须精确匹配）")
    _reject_secret_text(ns, "namespace")
    return ns


def _validate_category(category: Any) -> str:
    cat = _check_text(category, "category", max_chars=64)
    if cat != category:
        raise FederationError("category 含多余空白")
    if "*" in cat or "?" in cat:
        raise FederationError("category 不得含通配符（须精确匹配）")
    return cat


def _validate_whitelist_entry(entry: Any) -> dict:
    """白名单条目全验并返回规范化副本（F07 直构造/篡改防线）。"""
    _exact_keys(entry, _WHITELIST_ENTRY_KEYS, "记忆共享白名单条目")
    instance_id = _check_instance_id(entry.get("instance_id"))
    namespace = _validate_namespace(entry.get("namespace"))
    categories = entry.get("categories")
    if categories is not None:
        if not isinstance(categories, (list, tuple)) \
                or isinstance(categories, str) or not categories:
            raise FederationError("categories 必须是非空列表")
        if len(categories) > 32:
            raise FederationError("categories 数量超限")
        cats = [_validate_category(c) for c in categories]
        for cat in cats:
            _reject_secret_text(cat, "categories")
        if len(set(cats)) != len(cats):
            raise FederationError("categories 含重复项")
        categories = cats
    expires_at = entry.get("expires_at")
    if expires_at is not None:
        _parse_iso(expires_at, "expires_at")
    return {"instance_id": instance_id, "namespace": namespace,
            "categories": categories, "expires_at": expires_at}


@dataclass
class MemorySharePolicy:
    """跨实例记忆共享策略：默认不共享，显式白名单才放行。

    whitelist 条目：{instance_id, namespace, categories(可选),
    expires_at(可选)}，直构造与事后篡改都校验（F07），实例/
    命名空间/category 一律精确匹配（子串不算命中）。
    """

    whitelist: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.whitelist = self._validated_entries(self.whitelist)

    @staticmethod
    def _validated_entries(whitelist: Any) -> list[dict]:
        if not isinstance(whitelist, (list, tuple)):
            raise FederationError("whitelist 必须是列表")
        if len(whitelist) > 256:
            raise FederationError("whitelist 条目数量超限")
        entries = [_validate_whitelist_entry(e) for e in whitelist]
        unique: list[dict] = []
        for entry in entries:
            if entry not in unique:
                unique.append(entry)
        return unique

    def allow(self, instance_id: str, namespace: str,
              categories: Any = None,
              expires_at: str | None = None) -> None:
        entry = _validate_whitelist_entry({
            "instance_id": instance_id, "namespace": namespace,
            "categories": categories, "expires_at": expires_at})
        current = self._validated_entries(self.whitelist)
        if entry not in current:
            current.append(entry)
        self.whitelist = current

    def _match(self, instance_id: str, namespace: str,
               moment: datetime) -> dict | None:
        for entry in self._validated_entries(self.whitelist):
            if entry["instance_id"] != instance_id:
                continue
            if entry["namespace"] != namespace:
                continue
            if entry.get("expires_at") and _parse_iso(
                    entry["expires_at"], "expires_at") <= moment:
                continue
            return entry
        return None

    def evaluate(self, instance_id: str, namespace: str,
                 *, now: datetime | None = None) -> dict:
        _check_instance_id(instance_id)
        ns = _validate_namespace(namespace)
        entry = self._match(instance_id, ns, _moment(now))
        if entry is None:
            return {"allowed": False,
                    "reason": "默认不共享：白名单无此实例+命名空间"}
        cats = entry.get("categories")
        return {"allowed": True, "reason": "命中显式白名单",
                "categories": list(cats) if cats is not None else None}

    def export_package(self, identity: InstanceIdentity, *,
                       to_instance: str, namespace: str,
                       items: Any,
                       now: datetime | None = None,
                       ttl_seconds: int = 24 * 3600) -> dict:
        """按策略导出记忆包；未命中白名单整包拒绝（零条目）。

        疑似密钥条目剔除（text/category/namespace 全扫），敏感
        category 未显式白名单剔除，整包复扫命中则整包拒绝。
        包带 share_id 与 expires_at，可用 verify_share_package 验。
        """
        if not isinstance(identity, InstanceIdentity):
            raise FederationError("identity 必须是 InstanceIdentity")
        _check_instance_id(to_instance, "to_instance")
        if to_instance == identity.instance_id:
            raise FederationError("共享收件人不能是本实例")
        ns = _validate_namespace(namespace)
        _validate_ttl(ttl_seconds, "共享包")
        moment = _moment(now)
        verdict = self.evaluate(to_instance, ns, now=moment)
        if not verdict["allowed"]:
            return {"schema_version": SCHEMA_VERSION,
                    "kind": "memory_share_package", "allowed": False,
                    "reason": verdict["reason"], "items": [],
                    "from_instance": identity.instance_id,
                    "to_instance": to_instance, "namespace": ns,
                    "issued_at": _iso(moment),
                    "expires_at": _iso(
                        moment + timedelta(seconds=ttl_seconds))}
        if not isinstance(items, (list, tuple)):
            raise FederationError("items 必须是列表")
        if len(items) > MAX_SHARE_ITEMS:
            raise FederationError("共享条目数量超限")
        allowed_cats = verdict.get("categories")
        kept, dropped = [], 0
        for item in items:
            if not isinstance(item, dict) \
                    or not set(item.keys()) <= _SHARE_ITEM_KEYS \
                    or not {"text", "category"} <= set(item.keys()):
                raise FederationError(
                    "共享条目字段不合法（仅 text/category/namespace）")
            text = _check_text(item.get("text"), "text",
                               required=False, allow_newline=True)
            category = _validate_category(item.get("category"))
            if "namespace" in item and item["namespace"] != ns:
                dropped += 1
                continue
            if not text:
                dropped += 1
                continue
            if allowed_cats is not None \
                    and category not in allowed_cats:
                dropped += 1
                continue
            if allowed_cats is None and any(
                    marker in category.lower()
                    for marker in _SENSITIVE_CATEGORIES):
                dropped += 1
                continue
            if _contains_secret(text) or _contains_secret(category):
                dropped += 1
                continue
            kept.append({"text": text, "category": category,
                         "namespace": ns})
        body = {
            "schema_version": SCHEMA_VERSION,
            "kind": "memory_share_package",
            "allowed": True,
            "share_id": "pkg-" + secrets.token_hex(16),
            "from_instance": identity.instance_id,
            "to_instance": to_instance,
            "namespace": ns,
            "items": kept,
            "dropped": dropped,
            "issued_at": _iso(moment),
            "expires_at": _iso(moment + timedelta(seconds=ttl_seconds)),
        }
        _rescan_share_body(body)
        return {**body, "digest": _digest(body),
                "signature": identity.sign(body)}


def _rescan_share_body(body: dict) -> None:
    """整包复扫（F04）：防密钥拆分到多条目/多字段拼接绕过。"""
    items = body.get("items", [])
    candidates = [
        _canonical(body).decode("utf-8"),
        "".join(item.get("text", "") for item in items),
        "".join(item.get("category", "") for item in items),
        "".join(item.get("text", "") + item.get("category", "")
                for item in items),
    ]
    if any(_contains_secret(candidate) for candidate in candidates):
        raise FederationError("共享包整包复扫发现疑似密钥，整包拒绝")


def verify_share_package(package: Any, *,
                         identity: InstanceIdentity | None = None,
                         local_instance_id: str | None = None,
                         expected_namespace: str | None = None,
                         now: datetime | None = None,
                         seen_packages: set | None = None) -> dict:
    """共享包全验（F10）：严 schema/过期/条目复扫/自验签名。

    无有效自验签名 ok=False；seen_packages 可选防重放（仅登记
    签名核验通过的包）。allowed=True 只是导出方策略结论，
    不等于可信，导入仍须本地确认。
    """
    seen = _check_seen_registry(seen_packages, "seen_packages")
    _exact_keys(package, _SHARE_PACKAGE_KEYS, "记忆共享包")
    _check_schema_kind(package, "memory_share_package", "记忆共享包")
    if package.get("allowed") is not True:
        raise FederationError("共享包 allowed 不是 True，拒绝导入")
    share_id = package.get("share_id")
    if not isinstance(share_id, str) or not _SHARE_ID_RE.fullmatch(share_id):
        raise FederationError("share_id 格式不合法")
    from_instance = _check_instance_id(package.get("from_instance"),
                                       "from_instance")
    to_instance = _check_instance_id(package.get("to_instance"),
                                     "to_instance")
    if from_instance == to_instance:
        raise FederationError("共享包收发双方不能相同")
    if local_instance_id is not None:
        _check_instance_id(local_instance_id, "local_instance_id")
        if to_instance != local_instance_id:
            raise FederationError("共享包收件人不是本实例")
    namespace = _validate_namespace(package.get("namespace"))
    if expected_namespace is not None \
            and namespace != _validate_namespace(expected_namespace):
        raise FederationError("共享包命名空间与预期不匹配")
    items = package.get("items")
    if type(items) is not list or len(items) > MAX_SHARE_ITEMS:
        raise FederationError("共享包 items 不合法")
    for item in items:
        _exact_keys(item, _SHARE_ITEM_KEYS, "共享条目")
        text = _check_text(item.get("text"), "text",
                           allow_newline=True)
        if text != item.get("text"):
            raise FederationError("共享条目 text 含多余空白")
        category = _validate_category(item.get("category"))
        if item.get("namespace") != namespace:
            raise FederationError("共享条目命名空间与包不一致")
        if _contains_secret(text) or _contains_secret(category):
            raise FederationError("共享包含疑似密钥条目，整包拒绝")
    dropped = package.get("dropped")
    if type(dropped) is not int or not 0 <= dropped <= MAX_SHARE_ITEMS:
        raise FederationError("共享包 dropped 不合法")
    _validate_window(package.get("issued_at"),
                     package.get("expires_at"),
                     now=_moment(now), label="记忆共享包")
    body = _body_of(package)
    _check_digest_field(package, body, "记忆共享包")
    _rescan_share_body(body)
    verified, reason = _signature_verdict(
        body, package.get("signature"), identity, from_instance)
    if verified and seen is not None:
        key = f"{from_instance}:{share_id}"
        if key in seen:
            return {"ok": False, "signature_verified": True,
                    "from_instance": from_instance,
                    "to_instance": to_instance,
                    "namespace": namespace,
                    "item_count": len(items),
                    "reason": "共享包重放（share_id 已见）"}
        seen.add(key)
    result = {"ok": verified, "signature_verified": verified,
              "from_instance": from_instance,
              "to_instance": to_instance, "namespace": namespace,
              "item_count": len(items), "trust": "untrusted",
              "note": "包完整不等于可信；导入须本地确认"}
    if not verified:
        result["reason"] = reason
    return result


# 语义别名：与 verify_advertisement/verify_receipt 命名对齐。
verify_memory_share_package = verify_share_package


def federation_status(identity: InstanceIdentity | None = None,
                      trust: TrustRegistry | None = None,
                      policy: MemorySharePolicy | None = None,
                      pin_store: PinStore | None = None) -> dict:
    if identity is not None \
            and not isinstance(identity, InstanceIdentity):
        raise FederationError("identity 必须是 InstanceIdentity")
    if trust is not None and not isinstance(trust, TrustRegistry):
        raise FederationError("trust 必须是 TrustRegistry")
    if policy is not None \
            and not isinstance(policy, MemorySharePolicy):
        raise FederationError("policy 必须是 MemorySharePolicy")
    if pin_store is not None and not isinstance(pin_store, PinStore):
        raise FederationError("pin_store 必须是 PinStore")
    registry = trust or TrustRegistry()
    share_policy = policy or MemorySharePolicy()
    return {
        "enabled": False,
        "network_service": "not_started",
        "instance_id": identity.instance_id if identity else None,
        "platform_version": __version__,
        "delegable_capabilities": sorted(DELEGABLE_CAPABILITIES),
        "never_delegable": sorted(NEVER_DELEGABLE),
        "trust_default": "untrusted",
        "trust_levels": registry.to_dict()["levels"],
        "memory_sharing_default": "deny",
        "memory_whitelist_entries": len(
            share_policy._validated_entries(share_policy.whitelist)),
        "signature_scheme": "hmac-sha256-local-only",
        "asymmetric_signature_verified": False,
        "asymmetric_signing": asymmetric_signing_status(pin_store),
        "transport_approved": False,
        "delegation_decision_ceiling": "needs_confirmation",
        "evaluate_never_acceptable": True,
        "audit_chain": "federation_audit",
        "note": "离线骨架：不联网、不监听；外部实例默认不信任，"
                "记忆默认不共享，委托永不构成授权；Ed25519 "
                "签名须钉住公钥核验，自报公钥不构成身份；"
                "传输未批准，受理永不 acceptable，一律人工确认",
    }


# ------------------------------------------------------------ 联邦审计链
FEDERATION_AUDIT_TABLE = "federation_audit"
FEDERATION_AUDIT_DB = AUDIT_CHAINS[FEDERATION_AUDIT_TABLE][0]
FEDERATION_AUDIT_FIELDS = AUDIT_CHAINS[FEDERATION_AUDIT_TABLE][1]
FEDERATION_AUDIT_EVENTS = frozenset({
    "identity_initialized", "advertisement_built",
    "advertisement_verified", "delegation_built",
    "delegation_evaluated", "receipt_built", "receipt_verified",
    "share_evaluated", "share_exported", "share_package_verified",
    "trust_level_set", "signing_key_initialized",
    "public_key_pinned", "public_key_rotated",
    "public_key_revoked",
})
FEDERATION_AUDIT_DECISIONS = frozenset({
    "recorded", "allowed", "denied", "needs_confirmation",
    "rejected", "verified", "failed",
})
_MAX_AUDIT_PREVIEW_CHARS = 200
_MAX_AUDIT_DETAIL_CHARS = 2048  # 入参先限长 2KB 再扫描，防大文本 DoS
# 结构化预览白名单字段：预览只保留 key=value 且 value 过格式
# 校验的令牌，无标签自由文本（任务原文/敏感原文）一律不存。
_AUDIT_PREVIEW_KEYS = frozenset({
    "delegation", "capability", "namespace", "budget_usd",
    "reason_code", "identity", "advertisement", "share",
    "receipt", "trust_level", "decision", "key_id", "scheme",
})
_AUDIT_VALUE_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,80}$")
_NAMESPACE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_BUDGET_VALUE_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")


def _audit_field_value(key: str, value: str) -> str:
    """结构化字段值格式校验；不合法一律占位，不原文拼入。"""
    if key == "delegation":
        return value if _DELEGATION_ID_RE.fullmatch(value) else "<invalid>"
    if key == "capability":
        return value if value in DELEGABLE_CAPABILITIES \
            or value in NEVER_DELEGABLE else "<invalid>"
    if key == "namespace":
        return value if _NAMESPACE_VALUE_RE.fullmatch(value) \
            and not _contains_secret(value) else "<invalid>"
    if key == "budget_usd":
        return value if _BUDGET_VALUE_RE.fullmatch(value) else "<invalid>"
    if key == "key_id":
        return value if re.fullmatch(r"^ed25519-[0-9a-f]{32}$", value) \
            else "<invalid>"
    if key == "scheme":
        return value if value == "ed25519" else "<invalid>"
    return value if _AUDIT_VALUE_RE.fullmatch(value) \
        and not _contains_secret(value) else "<invalid>"


def _audit_preview(detail: str) -> str:
    """审计预览脱敏（结构化字段口径）。

    入参先限长 2KB 再扫描；疑似密钥整段替换；控制字符（含
    \n\t）剥除；只保留白名单 key=value 结构化令牌且 value
    过格式校验，无标签敏感原文不存。
    """
    text = (detail or "")[:_MAX_AUDIT_DETAIL_CHARS]
    if _contains_secret(text):
        return "[疑似密钥已脱敏]"
    cleaned = "".join(
        ch if unicodedata.category(ch)[0] != "C" else " "
        for ch in text)
    kept: list[str] = []
    for token in cleaned.split():
        key, sep, value = token.partition("=")
        if not sep or key not in _AUDIT_PREVIEW_KEYS:
            continue
        kept.append(f"{key}={_audit_field_value(key, value)}")
        if len(" ".join(kept)) >= _MAX_AUDIT_PREVIEW_CHARS:
            break
    if not kept:
        return "[结构化详情已省略]"
    return " ".join(kept)[:_MAX_AUDIT_PREVIEW_CHARS]


class FederationAuditLog:
    """联邦决策审计哈希链（data/federation_audit.sqlite3）。

    委托/共享等决策逐条留痕：chain_seq/prev_hash/row_hash 复用
    observability 哈希链，DB 外 HMAC 检查点锚点（独立
    checkpoint/key 文件）使尾删/删库/整链重算可检出。只存
    事件/对端实例/决策/结构化脱敏预览/预览摘要，任务原文、
    记忆内容、签名与密钥永不入链。

    构造/list/verify/has_event 真只读：不建目录、不建库、不
    ensure；DB 缺失 list 返回 []，verify 按检查点联动口径
    （检查点/密钥残留而 DB 缺失 = 删库，ok=False；全无文件
    = 未初始化，ok=True）。record 写前校验链+检查点一致
    （旧库有行无检查点：校验链后建检查点迁移），写后更新
    检查点；校验失败拒绝追加（fail-closed）。写入走
    BEGIN IMMEDIATE 事务，并发记录不分叉。
    """

    def __init__(self, db_path: str | Path):
        # 真只读构造：仅记路径，落盘只发生在 record。
        self.db_path = Path(db_path)

    @classmethod
    def for_data_dir(cls, data_dir: str | Path) -> "FederationAuditLog":
        return cls(Path(data_dir) / FEDERATION_AUDIT_DB)

    def _checkpoint_issues(self, result: dict) -> list[str]:
        return checkpoint_issues(
            self.db_path, table=FEDERATION_AUDIT_TABLE,
            rows=result["rows"],
            head_seq=result.get("head_seq", 0),
            head_hash=result.get("head_hash", "0" * 64))

    def _checkpoint_ahead_one(self, result: dict) -> bool:
        """检查点恰领先一行且 HMAC/链完整（R5 B H3）。

        record 在同一事务内先写检查点后 commit：并发只读或
        commit 前崩溃会看到检查点比 DB 多一行。仅当链本身
        完整、检查点 rows/head_seq 恰为实际+1、且以该假想
        链头调用 checkpoint_issues 无 issue（即 HMAC 有效）
        时才认定 in_flight；领先更多/链损坏/HMAC 坏不容忍。
        """
        if not result.get("ok") or not self.db_path.is_file():
            return False
        checkpoint_path, _key_path = checkpoint_paths(self.db_path)
        if _is_link_or_junction(checkpoint_path) \
                or not checkpoint_path.is_file():
            return False
        try:
            fd = os.open(checkpoint_path,
                         os.O_RDONLY
                         | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_BINARY", 0))
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) \
                        or info.st_size > 16 * 1024:
                    return False
                raw = os.read(fd, 16 * 1024 + 1)
            finally:
                os.close(fd)
            if len(raw) > 16 * 1024:
                return False

            def _no_dupes(pairs: list) -> dict:
                obj: dict = {}
                for key, value in pairs:
                    if key in obj:
                        raise ValueError("duplicate key")
                    obj[key] = value
                return obj

            payload = json.loads(raw.decode("utf-8"),
                                 object_pairs_hook=_no_dupes)
        except (OSError, UnicodeError, ValueError,
                RecursionError):
            return False
        if not isinstance(payload, dict):
            return False
        rows, head_seq = payload.get("rows"), payload.get("head_seq")
        head_hash = payload.get("head_hash")
        if type(rows) is not int or type(head_seq) is not int \
                or not isinstance(head_hash, str):
            return False
        if rows != result["rows"] + 1 \
                or head_seq != result.get("head_seq", 0) + 1:
            return False
        return not checkpoint_issues(
            self.db_path, table=FEDERATION_AUDIT_TABLE,
            rows=rows, head_seq=head_seq, head_hash=head_hash)

    @staticmethod
    def _trigger_names(db: sqlite3.Connection) -> list[str]:
        return [str(row[0]) for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "ORDER BY name")]

    def record(self, event: str, *, decision: str,
               peer_instance: str = "", detail: str = "",
               recover_in_flight: bool = False) -> dict:
        """追加审计行。检查点恰领先一行与尾删一行外观不可
        区分：默认拒绝（保 R4 尾删检出），仅人工核对后显式
        recover_in_flight=True 才复用序号恢复。"""
        if event not in FEDERATION_AUDIT_EVENTS:
            raise FederationError(f"未知联邦审计事件 {event!r}")
        if decision not in FEDERATION_AUDIT_DECISIONS:
            raise FederationError(f"未知联邦审计决策 {decision!r}")
        peer = peer_instance or ""
        if peer:
            _check_instance_id(peer, "peer_instance")
        if not isinstance(detail, str):
            raise FederationError("审计 detail 必须是文本")
        preview = _audit_preview(detail)
        payload = {
            "audit_id": f"fed-{uuid.uuid4().hex[:16]}",
            "at": _iso(_now()),
            "event": event,
            "peer_instance": peer,
            "decision": decision,
            "detail_preview": preview,
            "detail_digest": hashlib.sha256(
                preview.encode("utf-8")).hexdigest(),
        }
        db_existed = self.db_path.is_file()
        recovered_in_flight = False
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None, timeout=10)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS federation_audit (
                        audit_id TEXT PRIMARY KEY, at TEXT NOT NULL,
                        event TEXT NOT NULL, peer_instance TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        detail_preview TEXT NOT NULL,
                        detail_digest TEXT NOT NULL)""")
                ensure_chain_columns(
                    db, FEDERATION_AUDIT_TABLE, FEDERATION_AUDIT_FIELDS)
                # R5 B M7：库内有触发器一律拒绝追加（触发器可
                # 在 INSERT 时改写/删除行绕过链与检查点口径）。
                triggers = self._trigger_names(db)
                if triggers:
                    raise FederationError(
                        "联邦审计库存在触发器，拒绝追加："
                        + "、".join(triggers[:5]))
                # 写前校验：链本身 + 检查点锚点。旧库有行无
                # 检查点且无密钥时允许迁移（校验链后写后建
                # 检查点）；其余不一致一律拒绝追加。
                before = verify_chain(
                    db, FEDERATION_AUDIT_TABLE, FEDERATION_AUDIT_FIELDS)
                if not before["ok"]:
                    raise FederationError(
                        "联邦审计链校验失败，拒绝追加："
                        + "；".join(before["issues"][:3]))
                issues = self._checkpoint_issues(before)
                checkpoint_path, key_path = checkpoint_paths(
                    self.db_path)
                no_checkpoint = not checkpoint_path.exists() \
                    and not checkpoint_path.is_symlink()
                no_key = not key_path.exists() \
                    and not key_path.is_symlink()
                # 迁移重建两种状态：旧库有行无检查点/密钥；
                # 首写崩溃（DB 文件已在、rows=0、密钥已生成、
                # 检查点未写）。DB 文件本身缺失而密钥残留仍
                # 按删库拒绝，不借迁移洗白。
                migrating = bool(issues) and no_checkpoint and (
                    (before["rows"] > 0 and no_key)
                    or (before["rows"] == 0 and db_existed
                        and not no_key))
                if issues and not migrating:
                    if recover_in_flight and \
                            self._checkpoint_ahead_one(before):
                        # 检查点恰领先一行（in_flight/崩溃残留）：
                        # 本行复用该 seq 并重写检查点恢复一致。
                        recovered_in_flight = True
                    else:
                        raise FederationError(
                            "联邦审计链与检查点不一致，拒绝追加："
                            + "；".join(issues[:3]))
                try:
                    seq, prev, row_hash = chain_values(
                        db, FEDERATION_AUDIT_TABLE, payload)
                except ValueError as exc:
                    raise FederationError(str(exc)) from exc
                db.execute(
                    "INSERT INTO federation_audit(audit_id,at,event,"
                    "peer_instance,decision,detail_preview,"
                    "detail_digest,chain_seq,prev_hash,row_hash) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (payload["audit_id"], payload["at"], event, peer,
                     decision, preview, payload["detail_digest"],
                     seq, prev, row_hash))
                # R5 B M7：写后单查询校验行数/链头（防触发器/
                # 并发改写使实际落盘与检查点口径分叉）。
                check = db.execute(
                    "SELECT COUNT(*), MAX(chain_seq), "
                    "(SELECT row_hash FROM federation_audit "
                    "ORDER BY chain_seq DESC LIMIT 1) "
                    "FROM federation_audit").fetchone()
                if check is None or int(check[0]) != before["rows"] + 1 \
                        or check[1] != seq or check[2] != row_hash:
                    raise FederationError(
                        "联邦审计写后行数/链头校验失败，拒绝追加")
                # 检查点在同一写事务内更新（R2）：原实现提交后
                # 独立事务写检查点，并发 record 会在窗口内读到
                # 「链已前进、检查点未更新」而误报不一致拒绝。
                # 单事务串行化后后到者等锁、看到一致状态。
                # 代价：检查点落盘后 commit 失败/进程被杀时
                # 检查点领先一行，verify/追加 fail-closed 报
                # 不一致（与原口径同为 fail-closed，不洗白）。
                # 写后链头由 before+seq 直接得出，不再全链复验
                # （chain_values 已校验连续性，同一事务无并发
                # 插入）。
                try:
                    write_audit_checkpoint(
                        self.db_path, table=FEDERATION_AUDIT_TABLE,
                        rows=before["rows"] + 1,
                        head_seq=seq, head_hash=row_hash)
                except (OSError, ValueError) as exc:
                    raise FederationError(
                        f"联邦审计检查点更新失败"
                        f"（{type(exc).__name__}），拒绝追加"
                    ) from exc
                db.commit()
            except BaseException:
                try:
                    db.rollback()
                except sqlite3.Error:
                    pass
                raise
        return {**payload, "chain_seq": seq, "prev_hash": prev,
                "row_hash": row_hash,
                "recovered_in_flight": recovered_in_flight}

    def record_delegation_evaluation(self, envelope: Any,
                                     verdict: dict) -> dict:
        """委托受理判定留痕（只记校验过的 ID/能力/判定码）。

        delegation_id/capability 格式不合法占位，reason 原文
        不入链（只记 decision 派生的 reason_code）。
        """
        body = envelope if isinstance(envelope, dict) else {}
        decision = str(verdict.get("decision") or "rejected")
        if decision not in FEDERATION_AUDIT_DECISIONS:
            decision = "rejected"
        delegation = body.get("delegation_id")
        capability = body.get("capability")
        return self.record(
            "delegation_evaluated", decision=decision,
            peer_instance=str(body.get("from_instance") or "")
            if _INSTANCE_ID_RE.fullmatch(
                str(body.get("from_instance") or "")) else "",
            detail=(
                "delegation="
                + (delegation if isinstance(delegation, str)
                   and _DELEGATION_ID_RE.fullmatch(delegation)
                   else "<invalid>")
                + " capability="
                + (capability if isinstance(capability, str)
                   and capability in DELEGABLE_CAPABILITIES
                   else "<invalid>")
                + f" reason_code={decision}"))

    def record_share_evaluation(self, instance_id: str,
                                namespace: str,
                                verdict: dict) -> dict:
        """记忆共享判定留痕（只记校验过的命名空间/判定码）。"""
        decision = "allowed" if verdict.get("allowed") else "denied"
        ns = namespace if isinstance(namespace, str) \
            and _NAMESPACE_VALUE_RE.fullmatch(namespace) \
            and not _contains_secret(namespace) else "<invalid>"
        return self.record(
            "share_evaluated", decision=decision,
            peer_instance=instance_id
            if _INSTANCE_ID_RE.fullmatch(instance_id or "") else "",
            detail=f"namespace={ns} reason_code={decision}")

    def list(self, limit: int = 20) -> list[dict]:
        """只读列最近审计行；DB/表缺失返回 []，不建库。"""
        if not isinstance(limit, int) or isinstance(limit, bool) \
                or not 1 <= limit <= 200:
            raise FederationError("limit 必须在 [1, 200]")
        if not self.db_path.is_file():
            return []
        try:
            with closing(sqlite3.connect(
                    readonly_uri(self.db_path), uri=True,
                    timeout=10)) as db:
                db.row_factory = sqlite3.Row
                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table'")}
                if FEDERATION_AUDIT_TABLE not in tables:
                    return []
                columns = {r[1] for r in db.execute(
                    f"PRAGMA table_info({FEDERATION_AUDIT_TABLE})")}
                if not {"chain_seq", "prev_hash", "row_hash"} <= columns:
                    rows = db.execute(
                        "SELECT audit_id,at,event,peer_instance,"
                        "decision,detail_preview,detail_digest "
                        f"FROM {FEDERATION_AUDIT_TABLE} "
                        "ORDER BY rowid DESC LIMIT ?",
                        (limit,)).fetchall()
                    return [{**dict(r), "chain_seq": None,
                             "prev_hash": None, "row_hash": None}
                            for r in rows]
                rows = db.execute(
                    "SELECT audit_id,at,event,peer_instance,decision,"
                    "detail_preview,detail_digest,chain_seq,prev_hash,"
                    f"row_hash FROM {FEDERATION_AUDIT_TABLE} "
                    "ORDER BY chain_seq DESC LIMIT ?",
                    (limit,)).fetchall()
        except sqlite3.Error as exc:
            raise FederationError(
                f"联邦审计链只读打开失败（{type(exc).__name__}）"
            ) from exc
        return [dict(r) for r in rows]

    def has_event(self, event: str, peer_instance: str = "") -> bool:
        """只读查某事件（可选对端）是否已有审计行；缺失 False。"""
        if event not in FEDERATION_AUDIT_EVENTS:
            raise FederationError(f"未知联邦审计事件 {event!r}")
        if peer_instance:
            _check_instance_id(peer_instance, "peer_instance")
        if not self.db_path.is_file():
            return False
        try:
            with closing(sqlite3.connect(
                    readonly_uri(self.db_path), uri=True,
                    timeout=10)) as db:
                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table'")}
                if FEDERATION_AUDIT_TABLE not in tables:
                    return False
                if peer_instance:
                    row = db.execute(
                        f"SELECT 1 FROM {FEDERATION_AUDIT_TABLE} "
                        "WHERE event=? AND peer_instance=? LIMIT 1",
                        (event, peer_instance)).fetchone()
                else:
                    row = db.execute(
                        f"SELECT 1 FROM {FEDERATION_AUDIT_TABLE} "
                        "WHERE event=? LIMIT 1", (event,)).fetchone()
        except sqlite3.Error as exc:
            raise FederationError(
                f"联邦审计链只读打开失败（{type(exc).__name__}）"
            ) from exc
        return row is not None

    def verify(self) -> dict:
        """只读校验哈希链+检查点锚点；不建库不 ensure。

        DB 缺失：检查点/密钥残留（删库）ok=False；全无文件
        （未初始化）available=False、ok=True、rows=0。
        """
        if not self.db_path.is_file():
            result = {"table": FEDERATION_AUDIT_TABLE,
                      "available": False, "ok": True, "rows": 0,
                      "issues": [], "head_seq": 0,
                      "head_hash": "0" * 64}
            issues = self._checkpoint_issues(result)
            result["issues"] = issues
            result["ok"] = not issues
            result["in_flight"] = False
            result["database"] = FEDERATION_AUDIT_DB
            return result
        try:
            with closing(sqlite3.connect(
                    readonly_uri(self.db_path), uri=True)) as db:
                result = verify_chain(
                    db, FEDERATION_AUDIT_TABLE, FEDERATION_AUDIT_FIELDS)
        except sqlite3.Error as exc:
            result = {"table": FEDERATION_AUDIT_TABLE,
                      "available": True, "ok": False, "rows": 0,
                      "issues": [f"读取失败 {type(exc).__name__}"],
                      "head_seq": 0, "head_hash": "0" * 64}
        issues = self._checkpoint_issues(result)
        result["in_flight"] = False
        # R5 B H3：检查点恰领先一行可能是并发 record 尚未
        # commit（瞬态），也可能是尾删一行（与崩溃残留不可
        # 区分）。短暂重试复读：瞬态会自行一致；持续领先
        # 按损坏 fail-closed（保 R4 尾删检出），恢复须人工
        # 核对后 record(recover_in_flight=True)。
        for _ in range(3):
            if not (issues and self._checkpoint_ahead_one(result)):
                break
            time.sleep(0.2)
            try:
                with closing(sqlite3.connect(
                        readonly_uri(self.db_path), uri=True)) as db:
                    result = verify_chain(
                        db, FEDERATION_AUDIT_TABLE,
                        FEDERATION_AUDIT_FIELDS)
            except sqlite3.Error:
                break
            result["in_flight"] = False
            issues = self._checkpoint_issues(result)
        if issues and self._checkpoint_ahead_one(result):
            result["checkpoint_ahead_by"] = 1
            result["checkpoint_note"] = (
                "检查点恰领先一行且持续不一致（尾删或 commit "
                "前崩溃残留不可区分），按损坏处理；人工核对后"
                "可用 recover_in_flight 显式恢复")
        if issues:
            result["issues"] = list(result["issues"]) + issues
            result["ok"] = False
        result["database"] = FEDERATION_AUDIT_DB
        return result
