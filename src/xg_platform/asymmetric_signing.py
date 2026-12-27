"""Ed25519 非对称签名骨架（v0.6，离线、纯标准库）。

实现口径（如实标注，不冒充生产级密码库）：
- 按 RFC 8032 用标准库 hashlib(SHA-512) + 大整数曲线运算实现
  Ed25519 签名/验签（扩展坐标、固定运算序列的标量乘），可与
  标准 Ed25519 互验（测试含 RFC 8032 向量）。零第三方依赖、
  零成本、不联网。
- Python 大整数与解释器本身不是恒定时间实现：本骨架用于离线
  协议准备与本地验签，接真实联邦传输前应评估换用经审计的
  密码库 / 操作系统密钥库，并经 Cameron 单独批准传输。
- 公钥钉住（pinning）：对端公钥须本地显式钉住才可信，自报
  公钥（信封里自带）永不构成身份；轮换须旧钥+新钥双签证明，
  撤销立即生效，已钉住实例缺失/伪造非对称签名一律拒绝
  （防降级回 HMAC 自验口径）。
- 私钥种子只存本机文件（0600、拒链接、不覆盖），永不进信封、
  广告、审计链或日志；公钥/key_id 可公开。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEME = "ed25519"
IMPLEMENTATION = "pure-python-rfc8032-stdlib"
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_KEY_FILE_BYTES = 16 * 1024
MAX_PIN_FILE_BYTES = 256 * 1024
MAX_PINS = 256
MAX_ROTATION_TTL_SECONDS = 7 * 24 * 3600
MAX_OVERLAP_SECONDS = 30 * 24 * 3600
# R5 M2：签发时间未来容差与信封最大 TTL（与联邦委托口径一致）。
CLOCK_SKEW_SECONDS = 300
MAX_ENVELOPE_TTL_SECONDS = 7 * 24 * 3600
_DOMAIN = b"XG-ED25519-V1\x00"
_INSTANCE_ID_RE = re.compile(r"^xg-[0-9a-f]{16}$")
_KEY_ID_RE = re.compile(r"^ed25519-[0-9a-f]{32}$")
_PUBLIC_KEY_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SIGNATURE_HEX_RE = re.compile(r"^[0-9a-f]{128}$")
_SEED_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTEXT_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_PIN_STATUSES = frozenset({"active", "retiring", "revoked"})


class AsymmetricSigningError(ValueError):
    """非对称签名/钉住输入不合法（fail-closed）。"""


# ------------------------------------------------------------ Ed25519 曲线
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = x * _I % _P
    if (x * x - xx) % _P != 0:
        raise AsymmetricSigningError("点不在 Ed25519 曲线上")
    if x % 2 != 0:
        x = _P - x
    return x


_BY = 4 * pow(5, _P - 2, _P) % _P
_BX = _xrecover(_BY)
# 扩展坐标 (X, Y, Z, T)，x=X/Z、y=Y/Z、T=XY/Z。
_BASE = (_BX, _BY, 1, _BX * _BY % _P)
_IDENTITY = (0, 1, 1, 0)


def _point_add(p1: tuple, p2: tuple) -> tuple:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = 2 * _D * t1 * t2 % _P
    d = 2 * z1 * z2 % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _point_double(p: tuple) -> tuple:
    x, y, z, _t = p
    a = x * x % _P
    b = y * y % _P
    c = 2 * z * z % _P
    d = -a % _P
    e = ((x + y) * (x + y) - a - b) % _P
    g = (d + b) % _P
    f = (g - c) % _P
    h = (d - b) % _P
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _scalar_mult(point: tuple, scalar: int) -> tuple:
    """固定运算序列标量乘（每位都做 double+add 后选择）。

    仍非恒定时间（Python 大整数），仅减少显式分支差异。
    """
    result = _IDENTITY
    for bit in bin(scalar)[2:].rjust(256, "0"):
        result = _point_double(result)
        candidate = _point_add(result, point)
        result = candidate if bit == "1" else result
    return result


def _encode_point(point: tuple) -> bytes:
    x, y, z, _t = point
    z_inv = pow(z, _P - 2, _P)
    ax, ay = x * z_inv % _P, y * z_inv % _P
    bits = [(ay >> i) & 1 for i in range(255)] + [ax & 1]
    return bytes(
        sum(bits[i * 8 + j] << j for j in range(8))
        for i in range(32))


def _decode_point(data: bytes) -> tuple:
    if not isinstance(data, (bytes, bytearray)) or len(data) != 32:
        raise AsymmetricSigningError("公钥/点编码必须是 32 字节")
    raw = bytes(data)
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    sign_bit = raw[31] >> 7
    if y >= _P:
        raise AsymmetricSigningError("点编码非规范（y >= p）")
    x = _xrecover(y)  # 返回偶数 x
    if x == 0 and sign_bit:
        raise AsymmetricSigningError("点编码不合法（x=0 且符号位为 1）")
    if (x & 1) != sign_bit:
        x = _P - x
    # 曲线方程复验：-x^2 + y^2 = 1 + d x^2 y^2 (mod p)
    if (-x * x + y * y - 1 - _D * x * x * y * y) % _P != 0:
        raise AsymmetricSigningError("点不在 Ed25519 曲线上")
    return (x, y, 1, x * y % _P)


def _is_small_order(point: tuple) -> bool:
    doubled = _scalar_mult(point, 8)
    x, y, z, _t = doubled
    return x % _P == 0 and (y - z) % _P == 0


def _check_message(message: Any) -> bytes:
    if not isinstance(message, (bytes, bytearray)):
        raise AsymmetricSigningError("签名消息必须是 bytes")
    data = bytes(message)
    if len(data) > MAX_MESSAGE_BYTES:
        raise AsymmetricSigningError("签名消息超过 1MB 上限")
    return data


def _clamped_scalar(seed: bytes) -> tuple[int, bytes]:
    digest = hashlib.sha512(seed).digest()
    a = int.from_bytes(digest[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, digest[32:]


def public_key_from_seed(seed: bytes) -> bytes:
    if not isinstance(seed, (bytes, bytearray)) or len(seed) != 32:
        raise AsymmetricSigningError("Ed25519 种子必须是 32 字节")
    scalar, _prefix = _clamped_scalar(bytes(seed))
    return _encode_point(_scalar_mult(_BASE, scalar))


def sign_message(seed: bytes, message: bytes) -> bytes:
    """RFC 8032 确定性签名（同种子+消息恒同签名）。"""
    if not isinstance(seed, (bytes, bytearray)) or len(seed) != 32:
        raise AsymmetricSigningError("Ed25519 种子必须是 32 字节")
    data = _check_message(message)
    scalar, prefix = _clamped_scalar(bytes(seed))
    public = _encode_point(_scalar_mult(_BASE, scalar))
    r = int.from_bytes(
        hashlib.sha512(prefix + data).digest(), "little") % _L
    r_encoded = _encode_point(_scalar_mult(_BASE, r))
    k = int.from_bytes(hashlib.sha512(
        r_encoded + public + data).digest(), "little") % _L
    s = (r + k * scalar) % _L
    return r_encoded + s.to_bytes(32, "little")


def verify_message(public_key: bytes, signature: bytes,
                   message: bytes) -> bool:
    """验签：畸形/小阶/非规范一律 False，不抛异常泄漏细节。"""
    try:
        data = _check_message(message)
        if not isinstance(public_key, (bytes, bytearray)) \
                or len(public_key) != 32 \
                or not isinstance(signature, (bytes, bytearray)) \
                or len(signature) != 64:
            return False
        public_point = _decode_point(bytes(public_key))
        r_encoded = bytes(signature[:32])
        r_point = _decode_point(r_encoded)
        if _is_small_order(public_point) or _is_small_order(r_point):
            return False
        s = int.from_bytes(signature[32:], "little")
        if s >= _L:
            return False
        k = int.from_bytes(hashlib.sha512(
            r_encoded + bytes(public_key) + data).digest(),
            "little") % _L
        left = _scalar_mult(_BASE, s)
        right = _point_add(r_point, _scalar_mult(public_point, k))
        # 投影等价比较：X1*Z2 == X2*Z1 且 Y1*Z2 == Y2*Z1
        return (left[0] * right[2] - right[0] * left[2]) % _P == 0 \
            and (left[1] * right[2] - right[1] * left[2]) % _P == 0
    except (AsymmetricSigningError, ValueError, OverflowError):
        return False


def validate_public_key(public_key: Any) -> bytes:
    if not isinstance(public_key, (bytes, bytearray)) \
            or len(public_key) != 32:
        raise AsymmetricSigningError("Ed25519 公钥必须是 32 字节")
    raw = bytes(public_key)
    point = _decode_point(raw)
    if _is_small_order(point):
        raise AsymmetricSigningError("Ed25519 公钥为小阶点，拒绝")
    if _encode_point(point) != raw:
        raise AsymmetricSigningError("Ed25519 公钥编码非规范，拒绝")
    return raw


# R5 M5：已校验公钥缓存（小阶检查含标量乘，重复校验是 DoS 面）。
# 有界缓存，键为公钥 hex，值为 (key_id, fingerprint)。
_VALIDATED_PUBLIC_CACHE: dict[str, tuple[str, str]] = {}
_VALIDATED_PUBLIC_CACHE_MAX = 512


def _validated_public_ids(public_key: bytes) -> tuple[str, str]:
    raw = bytes(public_key)
    cached = _VALIDATED_PUBLIC_CACHE.get(raw.hex())
    if cached is not None:
        return cached
    validate_public_key(raw)
    digest = hashlib.sha256(raw).hexdigest()
    ids = ("ed25519-" + digest[:32], digest)
    if len(_VALIDATED_PUBLIC_CACHE) >= _VALIDATED_PUBLIC_CACHE_MAX:
        _VALIDATED_PUBLIC_CACHE.clear()
    _VALIDATED_PUBLIC_CACHE[raw.hex()] = ids
    return ids


def parse_public_key_hex(value: Any) -> bytes:
    if not isinstance(value, str) \
            or not _PUBLIC_KEY_HEX_RE.fullmatch(value):
        raise AsymmetricSigningError(
            "public_key_hex 必须是 64 位小写十六进制")
    raw = bytes.fromhex(value)
    _validated_public_ids(raw)
    return raw


def key_id_for_public_key(public_key: bytes) -> str:
    if not isinstance(public_key, (bytes, bytearray)) \
            or len(public_key) != 32:
        raise AsymmetricSigningError("Ed25519 公钥必须是 32 字节")
    return _validated_public_ids(bytes(public_key))[0]


def fingerprint_for_public_key(public_key: bytes) -> str:
    if not isinstance(public_key, (bytes, bytearray)) \
            or len(public_key) != 32:
        raise AsymmetricSigningError("Ed25519 公钥必须是 32 字节")
    return _validated_public_ids(bytes(public_key))[1]


def _check_canonical_value(value: Any, depth: int = 0) -> None:
    """R5 低危：canonical 只接受 JSON 原生类型。

    非 str 键（json 会静默转字符串造成签名歧义）、tuple（与
    list 同编码）、集合/自定义对象一律拒绝；深度有界防递归 DoS。
    """
    if depth > 64:
        raise AsymmetricSigningError("签名载荷嵌套过深")
    if value is None or isinstance(value, (bool, str, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise AsymmetricSigningError("签名载荷含非有限数值")
        return
    if isinstance(value, list):
        for item in value:
            _check_canonical_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise AsymmetricSigningError(
                    "签名载荷键必须是字符串")
            _check_canonical_value(item, depth + 1)
        return
    raise AsymmetricSigningError(
        f"签名载荷含不可 canonical 化类型 {type(value).__name__}")


def _canonical(payload: dict) -> bytes:
    if not isinstance(payload, dict):
        raise AsymmetricSigningError("签名载荷必须是对象")
    _check_canonical_value(payload)
    try:
        return json.dumps(
            payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise AsymmetricSigningError("签名载荷不可序列化") from exc


def _context_bytes(context: Any) -> bytes:
    if not isinstance(context, str) or not _CONTEXT_RE.fullmatch(context):
        raise AsymmetricSigningError("签名 context 格式不合法")
    return _DOMAIN + context.encode("ascii") + b"\x00"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _moment(value: datetime | None) -> datetime:
    if value is None:
        return _now()
    if not isinstance(value, datetime):
        raise AsymmetricSigningError("时间必须是 datetime")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return _moment(moment).isoformat(timespec="seconds")


def _parse_iso(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip() \
            or len(value) > 64:
        raise AsymmetricSigningError(
            f"{field_name} 必须是 ISO8601 时间字符串")
    for ch in value:
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs"):
            raise AsymmetricSigningError(f"{field_name} 含控制字符")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AsymmetricSigningError(
            f"{field_name} 时间格式不合法") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _canonical_iso(value: Any, field_name: str) -> str:
    parsed = _parse_iso(value, field_name)
    if _iso(parsed) != value:
        raise AsymmetricSigningError(
            f"{field_name} 必须是规范 ISO8601 时间")
    return value


# R5 低危：公开测试种子/已知弱种子拒绝用作本机密钥（原始
# sign_message/public_key_from_seed 仍可验 RFC 向量，不受此限）。
_RFC8032_TEST_SEED_HEX = frozenset({
    # RFC 8032 TEST 1（仓库测试向量同款）
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b3269197"
    "03bac031cae7f60",
})
_WEAK_SEED_LABELS = (
    "test", "password", "secret", "seed", "ed25519", "example",
    "demo", "changeme", "default", "123456", "12345678",
    "qwerty", "letmein", "admin", "private", "signing_key",
    "xuangge", "federation", "pinned_keys")


def _is_known_weak_seed(key: bytes) -> bool:
    if key.hex() in _RFC8032_TEST_SEED_HEX:
        return True
    for label in _WEAK_SEED_LABELS:
        raw = label.encode("utf-8")
        if key in (hashlib.sha256(raw).digest(),
                   hashlib.sha512(raw).digest()[:32],
                   hashlib.sha512(raw).digest()[32:]):
            return True
    return False


def _validate_seed(seed: Any) -> bytes:
    if not isinstance(seed, (bytes, bytearray)) or len(seed) != 32:
        raise AsymmetricSigningError("Ed25519 种子必须是 32 字节")
    key = bytes(seed)
    if _is_known_weak_seed(key):
        raise AsymmetricSigningError(
            "种子为公开测试向量/已知弱种子，拒绝用作本机密钥")
    if all(32 <= b <= 126 for b in key):
        raise AsymmetricSigningError(
            "种子疑似口令/文本编码（低熵），拒绝；请随机生成")
    counts = Counter(key)
    entropy = -sum((n / len(key)) * math.log2(n / len(key))
                   for n in counts.values())
    if len(counts) < 18 or entropy < 4.0 \
            or max(counts.values()) > 4:
        raise AsymmetricSigningError("种子熵过低，拒绝")
    for period in range(1, len(key) // 2 + 1):
        if all(key[i] == key[i % period] for i in range(len(key))):
            raise AsymmetricSigningError("种子为重复模式（低熵），拒绝")
    diffs = {(key[i + 1] - key[i]) % 256 for i in range(len(key) - 1)}
    if len(diffs) == 1:
        raise AsymmetricSigningError("种子为顺序模式（低熵），拒绝")
    return key


# ------------------------------------------------------------ 本机密钥对
@dataclass(frozen=True)
class SigningKeypair:
    """本机 Ed25519 密钥对。种子永不外发/入日志（repr 隐藏）。"""

    _seed: bytes = field(repr=False)
    public_key: bytes = b""
    created_at: str = ""

    def __post_init__(self) -> None:
        seed = _validate_seed(self._seed)
        object.__setattr__(self, "_seed", seed)
        derived = public_key_from_seed(seed)
        if self.public_key:
            if validate_public_key(self.public_key) != derived:
                raise AsymmetricSigningError("公钥与种子不匹配")
        object.__setattr__(self, "public_key", derived)
        # R5 M5：构造时计算 key_id/fingerprint 并缓存，访问不再
        # 重跑小阶标量乘校验。
        key_id, fingerprint = _validated_public_ids(derived)
        object.__setattr__(self, "_key_id", key_id)
        object.__setattr__(self, "_fingerprint", fingerprint)
        created = self.created_at or _iso(_now())
        object.__setattr__(
            self, "created_at", _canonical_iso(created, "created_at"))

    @property
    def public_key_hex(self) -> str:
        return self.public_key.hex()

    @property
    def key_id(self) -> str:
        cached = self.__dict__.get("_key_id")
        if cached and cached == "ed25519-" + hashlib.sha256(
                self.public_key).hexdigest()[:32]:
            return cached
        return key_id_for_public_key(self.public_key)

    @property
    def fingerprint(self) -> str:
        cached = self.__dict__.get("_fingerprint")
        if cached and cached == hashlib.sha256(
                self.public_key).hexdigest():
            return cached
        return fingerprint_for_public_key(self.public_key)

    def sign(self, message: bytes) -> bytes:
        return sign_message(self._seed, message)

    def sign_payload(self, payload: dict, *, context: str) -> dict:
        """生成非对称签名块（可嵌入信封/回执，自报公钥待钉住核验）。"""
        message = _context_bytes(context) + _canonical(payload)
        return {
            "scheme": SCHEME,
            "key_id": self.key_id,
            "public_key_hex": self.public_key_hex,
            "signature_hex": self.sign(message).hex(),
        }

    def public_dict(self) -> dict:
        return {"scheme": SCHEME, "key_id": self.key_id,
                "public_key_hex": self.public_key_hex,
                "fingerprint": self.fingerprint,
                "created_at": self.created_at}


def create_signing_keypair(seed: bytes | None = None, *,
                           now: datetime | None = None
                           ) -> SigningKeypair:
    if seed is None:
        # 随机种子极小概率不满足熵门，重抽而非放宽。
        for _ in range(100):
            try:
                seed = _validate_seed(secrets.token_bytes(32))
                break
            except AsymmetricSigningError:
                continue
        else:  # pragma: no cover - 概率可忽略
            raise AsymmetricSigningError("随机种子生成失败")
    return SigningKeypair(_seed=_validate_seed(seed),
                          created_at=_iso(_moment(now)))


_SIGNATURE_BLOCK_KEYS = frozenset(
    {"scheme", "key_id", "public_key_hex", "signature_hex"})


def validate_signature_block(block: Any) -> dict:
    """签名块严 schema（格式/公钥点/key_id 绑定），不验签名本身。"""
    if not isinstance(block, dict) \
            or set(block.keys()) != set(_SIGNATURE_BLOCK_KEYS):
        raise AsymmetricSigningError("非对称签名块字段不合法")
    if block.get("scheme") != SCHEME:
        raise AsymmetricSigningError("非对称签名 scheme 不支持")
    public = parse_public_key_hex(block.get("public_key_hex"))
    key_id = block.get("key_id")
    if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id) \
            or key_id != key_id_for_public_key(public):
        raise AsymmetricSigningError("key_id 与公钥不匹配")
    signature = block.get("signature_hex")
    if not isinstance(signature, str) \
            or not _SIGNATURE_HEX_RE.fullmatch(signature):
        raise AsymmetricSigningError(
            "signature_hex 必须是 128 位小写十六进制")
    return {"scheme": SCHEME, "key_id": key_id,
            "public_key_hex": public.hex(),
            "signature_hex": signature}


def verify_signature_block(payload: dict, block: Any, *,
                           context: str) -> bool:
    """数学验签（自报公钥）：只证明持有对应私钥，不证明身份。"""
    try:
        checked = validate_signature_block(block)
        message = _context_bytes(context) + _canonical(payload)
    except AsymmetricSigningError:
        return False
    return verify_message(
        bytes.fromhex(checked["public_key_hex"]),
        bytes.fromhex(checked["signature_hex"]), message)


# ------------------------------------------------------------ 安全落盘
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
    """Symlink / Windows junction / 其他 reparse point（R5 M7）。

    自行实现（同 data_backup 口径），避免循环导入。
    """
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
    """目标本身与全部祖先目录不得是 symlink/junction（R5 M7）。"""
    absolute = Path(path).absolute()
    for candidate in (absolute, *absolute.parents):
        if _is_link_or_junction(candidate):
            raise AsymmetricSigningError(
                f"{label}路径含链接/junction 祖先"
                f"（{candidate.name or candidate}），拒绝")


def _tighten_parent(parent: Path, label: str) -> None:
    """既有父目录权限过宽：POSIX 下收紧到 0700，收不紧拒绝。"""
    if os.name != "posix":
        return
    try:
        info = parent.stat()
    except OSError as exc:
        raise AsymmetricSigningError(f"{label}目录不可访问") from exc
    if not info.st_mode & 0o077:
        return
    getuid = getattr(os, "getuid", None)
    resolved = parent.resolve()
    if getuid is None or info.st_uid != getuid() \
            or resolved == Path(parent.anchor) \
            or resolved == Path.cwd().resolve() \
            or resolved == Path.home().resolve():
        raise AsymmetricSigningError(
            f"{label}父目录权限过宽且无法收紧，拒绝落盘")
    try:
        os.chmod(parent, 0o700)
    except OSError as exc:
        raise AsymmetricSigningError(
            f"{label}父目录权限过宽且无法收紧，拒绝落盘") from exc
    if parent.stat().st_mode & 0o077:
        raise AsymmetricSigningError(
            f"{label}父目录权限过宽，拒绝落盘")


def _prepare_parent(path: Path, label: str) -> Path:
    _check_no_link_ancestors(path, label)
    parent = Path(path).parent
    # 逐级建目录：每级建后复查不是链接（防竞态换链）。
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
                raise AsymmetricSigningError(
                    f"{label}目录是链接，拒绝落盘")
            if os.name == "posix":
                os.chmod(directory, 0o700)
    except AsymmetricSigningError:
        raise
    except OSError as exc:
        raise AsymmetricSigningError(f"{label}目录不可创建") from exc
    _check_no_link_ancestors(path, label)
    _tighten_parent(parent, label)
    return parent


def _secure_write_bytes(path: Path, data: bytes, *,
                        overwrite: bool, label: str) -> Path:
    path = Path(path)
    if _is_link_or_junction(path):
        raise AsymmetricSigningError(f"{label}路径是链接，拒绝落盘")
    if path.exists() and not overwrite:
        raise AsymmetricSigningError(f"{label}已存在，拒绝覆盖")
    parent = _prepare_parent(path, label)
    tmp = parent / f".{path.name}.{secrets.token_hex(16)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL \
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = -1
    try:
        fd = os.open(tmp, flags, 0o600)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        _check_no_link_ancestors(path, label)
        if overwrite:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)
            tmp.unlink()
        if os.name == "posix":
            os.chmod(path, 0o600)
        _fsync_dir(parent)
    except AsymmetricSigningError:
        raise
    except OSError as exc:
        raise AsymmetricSigningError(f"{label}落盘失败") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            if tmp.exists() and not _is_link_or_junction(tmp):
                tmp.unlink()
        except OSError:
            pass
    return path


def _secure_write_json(path: Path, payload: dict, *,
                       overwrite: bool, label: str) -> Path:
    data = json.dumps(payload, ensure_ascii=False,
                      indent=2).encode("utf-8")
    return _secure_write_bytes(path, data, overwrite=overwrite,
                               label=label)


def _secure_read_bytes(path: Path, *, max_bytes: int,
                       label: str) -> bytes:
    """fd 限长读：拒链接/祖先链接/非普通文件/权限过宽。"""
    path = Path(path)
    _check_no_link_ancestors(path, label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise AsymmetricSigningError(f"{label}不可读或损坏") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AsymmetricSigningError(f"{label}不是普通文件")
        if info.st_size > max_bytes:
            raise AsymmetricSigningError(f"{label}过大，拒绝加载")
        if os.name == "posix" and info.st_mode & 0o077:
            raise AsymmetricSigningError(
                f"{label}权限过宽（应为 0600），拒绝加载")
        chunks, remaining = [], max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except AsymmetricSigningError:
        raise
    except OSError as exc:
        raise AsymmetricSigningError(f"{label}不可读或损坏") from exc
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise AsymmetricSigningError(f"{label}过大，拒绝加载")
    return raw


def _secure_read_json(path: Path, *, max_bytes: int,
                      label: str) -> dict:
    raw = _secure_read_bytes(path, max_bytes=max_bytes, label=label)

    def _no_dupes(pairs: list) -> dict:
        obj: dict = {}
        for key, value in pairs:
            if key in obj:
                raise AsymmetricSigningError(f"{label}含重复字段")
            obj[key] = value
        return obj

    try:
        payload = json.loads(raw.decode("utf-8"),
                             object_pairs_hook=_no_dupes)
    except AsymmetricSigningError:
        raise
    except (UnicodeError, json.JSONDecodeError,
            RecursionError) as exc:
        # R5 M5：深嵌套 JSON 的 RecursionError 转业务错误。
        raise AsymmetricSigningError(f"{label}不可读或损坏") from exc
    if not isinstance(payload, dict):
        raise AsymmetricSigningError(f"{label}格式不合法")
    return payload


_KEY_FILE_WARNING = "本机 Ed25519 签名种子，切勿外发或进备份/仓库"
_KEY_FILE_KEYS = frozenset({
    "scheme", "public_key_hex", "seed_hex", "created_at", "warning"})


def save_signing_keypair(keypair: SigningKeypair, path: Path, *,
                         overwrite: bool = False) -> Path:
    if not isinstance(keypair, SigningKeypair):
        raise AsymmetricSigningError("keypair 必须是 SigningKeypair")
    return _secure_write_json(path, {
        "scheme": SCHEME,
        "public_key_hex": keypair.public_key_hex,
        "seed_hex": keypair._seed.hex(),
        "created_at": keypair.created_at,
        "warning": _KEY_FILE_WARNING,
    }, overwrite=overwrite, label="签名密钥文件")


def load_signing_keypair(path: Path) -> SigningKeypair:
    payload = _secure_read_json(
        path, max_bytes=MAX_KEY_FILE_BYTES, label="签名密钥文件")
    if set(payload.keys()) != set(_KEY_FILE_KEYS) \
            or payload.get("scheme") != SCHEME \
            or payload.get("warning") != _KEY_FILE_WARNING:
        raise AsymmetricSigningError("签名密钥文件格式不合法")
    seed_hex = payload.get("seed_hex")
    if not isinstance(seed_hex, str) \
            or not _SEED_HEX_RE.fullmatch(seed_hex):
        raise AsymmetricSigningError("签名种子编码损坏")
    keypair = SigningKeypair(
        _seed=bytes.fromhex(seed_hex),
        public_key=parse_public_key_hex(payload.get("public_key_hex")),
        created_at=payload.get("created_at") or "")
    return keypair


# ------------------------------------------------------------ 公钥钉住
@dataclass(frozen=True)
class PinnedPublicKey:
    instance_id: str
    public_key_hex: str
    pinned_at: str
    not_before: str = ""
    expires_at: str | None = None
    status: str = "active"
    supersedes_key_id: str = ""
    revoked_at: str = ""
    revoke_reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.instance_id, str) \
                or not _INSTANCE_ID_RE.fullmatch(self.instance_id):
            raise AsymmetricSigningError("instance_id 格式不合法")
        public = parse_public_key_hex(self.public_key_hex)
        object.__setattr__(self, "public_key_hex", public.hex())
        # R5 M5：构造时计算并缓存 key_id/fingerprint。
        _kid, _fp = _validated_public_ids(public)
        object.__setattr__(self, "_key_id", _kid)
        object.__setattr__(self, "_fingerprint", _fp)
        pinned = _canonical_iso(self.pinned_at, "pinned_at")
        object.__setattr__(self, "pinned_at", pinned)
        not_before = self.not_before or pinned
        object.__setattr__(self, "not_before",
                           _canonical_iso(not_before, "not_before"))
        if self.expires_at is not None:
            object.__setattr__(
                self, "expires_at",
                _canonical_iso(self.expires_at, "expires_at"))
            if _parse_iso(self.expires_at, "expires_at") \
                    <= _parse_iso(self.not_before, "not_before"):
                raise AsymmetricSigningError(
                    "钉住公钥 expires_at 须晚于 not_before")
        if self.status not in _PIN_STATUSES:
            raise AsymmetricSigningError("钉住状态不合法")
        if self.supersedes_key_id and (
                not isinstance(self.supersedes_key_id, str)
                or not _KEY_ID_RE.fullmatch(self.supersedes_key_id)
                or self.supersedes_key_id == self.key_id):
            raise AsymmetricSigningError("supersedes_key_id 不合法")
        if self.status == "revoked":
            object.__setattr__(
                self, "revoked_at",
                _canonical_iso(self.revoked_at, "revoked_at"))
            if not isinstance(self.revoke_reason, str) \
                    or len(self.revoke_reason) > 200 or any(
                        unicodedata.category(ch) in ("Cc", "Cf", "Cs")
                        for ch in self.revoke_reason):
                raise AsymmetricSigningError("revoke_reason 不合法")
        elif self.revoked_at or self.revoke_reason:
            raise AsymmetricSigningError(
                "未撤销钉住不得带 revoked_at/revoke_reason")
        object.__setattr__(
            self, "_not_before_dt",
            _parse_iso(self.not_before, "not_before"))
        object.__setattr__(
            self, "_expires_dt",
            _parse_iso(self.expires_at, "expires_at")
            if self.expires_at is not None else None)

    @property
    def public_key(self) -> bytes:
        return bytes.fromhex(self.public_key_hex)

    @property
    def key_id(self) -> str:
        cached = self.__dict__.get("_key_id")
        if cached and cached == "ed25519-" + hashlib.sha256(
                self.public_key).hexdigest()[:32]:
            return cached
        return key_id_for_public_key(self.public_key)

    @property
    def fingerprint(self) -> str:
        cached = self.__dict__.get("_fingerprint")
        if cached and cached == hashlib.sha256(
                self.public_key).hexdigest():
            return cached
        return fingerprint_for_public_key(self.public_key)

    @property
    def not_before_dt(self) -> datetime:
        cached = self.__dict__.get("_not_before_dt")
        if cached is not None and _iso(cached) == self.not_before:
            return cached
        return _parse_iso(self.not_before, "not_before")

    @property
    def expires_dt(self) -> datetime | None:
        if self.expires_at is None:
            return None
        cached = self.__dict__.get("_expires_dt")
        if cached is not None and _iso(cached) == self.expires_at:
            return cached
        return _parse_iso(self.expires_at, "expires_at")

    def valid_at(self, moment: datetime) -> bool:
        if self.status == "revoked":
            return False
        at = _moment(moment)
        if at < self.not_before_dt:
            return False
        expires = self.expires_dt
        if expires is not None and at >= expires:
            return False
        return True

    def to_dict(self) -> dict:
        return {
            "instance_id": self.instance_id,
            "public_key_hex": self.public_key_hex,
            "key_id": self.key_id,
            "fingerprint": self.fingerprint,
            "pinned_at": self.pinned_at,
            "not_before": self.not_before,
            "expires_at": self.expires_at,
            "status": self.status,
            "supersedes_key_id": self.supersedes_key_id,
            "revoked_at": self.revoked_at,
            "revoke_reason": self.revoke_reason,
        }

    @classmethod
    def from_dict(cls, entry: Any) -> "PinnedPublicKey":
        expected = {
            "instance_id", "public_key_hex", "key_id", "fingerprint",
            "pinned_at", "not_before", "expires_at", "status",
            "supersedes_key_id", "revoked_at", "revoke_reason"}
        if not isinstance(entry, dict) \
                or set(entry.keys()) != expected:
            raise AsymmetricSigningError("钉住条目字段不合法")
        pin = cls(
            instance_id=entry["instance_id"],
            public_key_hex=entry["public_key_hex"],
            pinned_at=entry["pinned_at"],
            not_before=entry["not_before"],
            expires_at=entry["expires_at"],
            status=entry["status"],
            supersedes_key_id=entry["supersedes_key_id"],
            revoked_at=entry["revoked_at"],
            revoke_reason=entry["revoke_reason"])
        if entry["key_id"] != pin.key_id \
                or entry["fingerprint"] != pin.fingerprint:
            raise AsymmetricSigningError(
                "钉住条目 key_id/fingerprint 与公钥不匹配")
        return pin


@dataclass
class PinStore:
    """本地公钥钉住表：每实例至多一把 active，旧钥 retiring 过渡。

    直构造与事后篡改都校验：已校验结果按字段指纹缓存
    （R5 M5），指纹变化（篡改/增删）才全量复验。重复/多
    active/已撤销钥复用/同钥钉多实例一律 fail-closed。
    legacy_unsigned 表示自无 HMAC 的旧文件迁移加载（R5 M6），
    下次 save 即签名。
    """

    pins: list[PinnedPublicKey] = field(default_factory=list)
    legacy_unsigned: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        self._cache_fingerprint: tuple | None = None
        self._cache_pins: list[PinnedPublicKey] = []
        self.pins = self._validated(self.pins)
        self._refresh_cache(self.pins)

    @staticmethod
    def _validated(pins: Any) -> list[PinnedPublicKey]:
        if not isinstance(pins, (list, tuple)):
            raise AsymmetricSigningError("pins 必须是列表")
        if len(pins) > MAX_PINS:
            raise AsymmetricSigningError("钉住条目数量超限")
        out: list[PinnedPublicKey] = []
        seen: set[tuple[str, str]] = set()
        active: dict[str, str] = {}
        key_owner: dict[str, str] = {}
        for pin in pins:
            if not isinstance(pin, PinnedPublicKey):
                raise AsymmetricSigningError(
                    "pins 条目必须是 PinnedPublicKey")
            # 复验字段（防 object.__setattr__ 篡改后绕过）。
            checked = PinnedPublicKey(
                instance_id=pin.instance_id,
                public_key_hex=pin.public_key_hex,
                pinned_at=pin.pinned_at,
                not_before=pin.not_before,
                expires_at=pin.expires_at, status=pin.status,
                supersedes_key_id=pin.supersedes_key_id,
                revoked_at=pin.revoked_at,
                revoke_reason=pin.revoke_reason)
            key = (checked.instance_id, checked.key_id)
            if key in seen:
                raise AsymmetricSigningError("钉住条目重复")
            seen.add(key)
            # R5 低危：同一把钥不得钉给多个实例（身份混淆）。
            owner = key_owner.setdefault(checked.key_id,
                                         checked.instance_id)
            if owner != checked.instance_id:
                raise AsymmetricSigningError(
                    "同一公钥已钉住给其他实例，拒绝多实例钉住")
            if checked.status == "active":
                if checked.instance_id in active:
                    raise AsymmetricSigningError(
                        "同一实例至多一把 active 钉住公钥")
                active[checked.instance_id] = checked.key_id
            out.append(checked)
        return out

    @staticmethod
    def _fingerprint_of(pins: Any) -> tuple | None:
        if not isinstance(pins, (list, tuple)) or len(pins) > MAX_PINS:
            return None
        parts = []
        for pin in pins:
            if not isinstance(pin, PinnedPublicKey):
                return None
            parts.append((
                pin.instance_id, pin.public_key_hex, pin.pinned_at,
                pin.not_before, pin.expires_at, pin.status,
                pin.supersedes_key_id, pin.revoked_at,
                pin.revoke_reason))
        return tuple(parts)

    def _refresh_cache(self, pins: list[PinnedPublicKey]) -> None:
        self._cache_fingerprint = self._fingerprint_of(pins)
        self._cache_pins = list(pins)

    def _set_pins(self, pins: list[PinnedPublicKey]) -> None:
        self.pins = pins
        self._refresh_cache(pins)

    def _pins(self) -> list[PinnedPublicKey]:
        # R5 M5：指纹未变走缓存，避免每次访问全量复验（DoS）。
        fingerprint = self._fingerprint_of(self.pins)
        if fingerprint is not None \
                and fingerprint == getattr(
                    self, "_cache_fingerprint", None):
            return list(self._cache_pins)
        validated = self._validated(self.pins)
        self.pins = validated
        self._refresh_cache(validated)
        return list(validated)

    def pins_for(self, instance_id: str) -> list[PinnedPublicKey]:
        if not isinstance(instance_id, str) \
                or not _INSTANCE_ID_RE.fullmatch(instance_id):
            raise AsymmetricSigningError("instance_id 格式不合法")
        return [p for p in self._pins()
                if p.instance_id == instance_id]

    def active_pin(self, instance_id: str, *,
                   at: datetime | None = None
                   ) -> PinnedPublicKey | None:
        moment = _moment(at)
        for pin in self.pins_for(instance_id):
            if pin.status == "active" and pin.valid_at(moment):
                return pin
        return None

    def has_valid_pin(self, instance_id: str, *,
                      at: datetime | None = None) -> bool:
        moment = _moment(at)
        return any(p.valid_at(moment)
                   for p in self.pins_for(instance_id))

    def has_any_pin(self, instance_id: str) -> bool:
        """该实例是否存在任意钉住记录（含 revoked/expired/
        retiring/未生效）——R5 M1 防降级判定口径。轻量：走缓存。"""
        return bool(self.pins_for(instance_id))

    def has_revoked_pin(self, instance_id: str) -> bool:
        return any(p.status == "revoked"
                   for p in self.pins_for(instance_id))

    def pin(self, instance_id: str, public_key: Any, *,
            now: datetime | None = None,
            not_before: datetime | None = None,
            expires_at: datetime | None = None) -> PinnedPublicKey:
        """显式钉住（本地操作者动作；自报公钥本身不构成信任）。"""
        if isinstance(public_key, str):
            public = parse_public_key_hex(public_key)
        else:
            public = validate_public_key(public_key)
        moment = _moment(now)
        candidate = PinnedPublicKey(
            instance_id=instance_id, public_key_hex=public.hex(),
            pinned_at=_iso(moment),
            not_before=_iso(_moment(not_before)) if not_before else "",
            expires_at=_iso(_moment(expires_at)) if expires_at else None)
        current = self._pins()
        for pin in current:
            if pin.key_id == candidate.key_id \
                    and pin.instance_id != instance_id:
                raise AsymmetricSigningError(
                    "同一公钥已钉住给其他实例，拒绝多实例钉住")
            if pin.instance_id != instance_id:
                continue
            if pin.key_id == candidate.key_id:
                if pin.status == "revoked":
                    raise AsymmetricSigningError(
                        "已撤销公钥不得重新钉住")
                if pin.status == "active" \
                        and pin.expires_at == candidate.expires_at \
                        and pin.not_before == candidate.not_before:
                    return pin
                raise AsymmetricSigningError(
                    "该公钥已钉住但状态/有效期不同，须走轮换/撤销")
            if pin.status == "active":
                raise AsymmetricSigningError(
                    "该实例已有 active 钉住公钥，换钥须走轮换证明")
        current.append(candidate)
        self._set_pins(self._validated(current))
        return candidate

    def revoke(self, instance_id: str, key_id: str, *,
               now: datetime | None = None,
               reason: str = "") -> PinnedPublicKey:
        if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id):
            raise AsymmetricSigningError("key_id 格式不合法")
        if not isinstance(reason, str) or len(reason) > 200:
            raise AsymmetricSigningError("revoke reason 不合法")
        current = self._pins()
        out, found = [], None
        for pin in current:
            if pin.instance_id == instance_id and pin.key_id == key_id:
                if pin.status == "revoked":
                    raise AsymmetricSigningError("该公钥已撤销")
                found = PinnedPublicKey(
                    instance_id=pin.instance_id,
                    public_key_hex=pin.public_key_hex,
                    pinned_at=pin.pinned_at,
                    not_before=pin.not_before,
                    expires_at=pin.expires_at, status="revoked",
                    supersedes_key_id=pin.supersedes_key_id,
                    revoked_at=_iso(_moment(now)),
                    revoke_reason=reason.strip())
                out.append(found)
            else:
                out.append(pin)
        if found is None:
            raise AsymmetricSigningError("未找到该钉住公钥")
        self._set_pins(self._validated(out))
        return found

    def verify_payload(self, instance_id: str, payload: dict,
                       block: Any, *, context: str,
                       signed_at: datetime | None = None,
                       now: datetime | None = None) -> dict:
        """钉住核验：签名有效 + 公钥与钉住条目一致 + 窗口/撤销。

        R5 M2 防 signed_at 回填：signed_at 不得晚于
        now+300s 容差；pin 窗口与 now 取交集——过期/retiring
        钥即使 signed_at 在窗口内，now 超过 expires_at+7 天
        （最大信封 TTL）也拒绝；retiring 钥（overlap=0 时
        expires_at 即轮换时刻）仅允许 signed_at<=expires_at
        且 now<=expires_at+7 天。撤销立即生效。诚实信封在
        签发后 7 天内评估不受影响。
        """
        base = {"verified": False, "scheme": SCHEME,
                "instance_id": instance_id, "key_id": "",
                "pin_status": ""}
        try:
            checked = validate_signature_block(block)
        except AsymmetricSigningError as exc:
            return {**base, "reason": str(exc)}
        base["key_id"] = checked["key_id"]
        matches = [p for p in self.pins_for(instance_id)
                   if p.key_id == checked["key_id"]]
        if not matches:
            return {**base, "reason": "公钥未钉住（自报公钥不构成身份）"}
        pin = matches[0]
        base["pin_status"] = pin.status
        if not hmac.compare_digest(
                pin.public_key_hex, checked["public_key_hex"]):
            return {**base, "reason": "公钥与钉住条目不一致"}
        if pin.status == "revoked":
            return {**base, "reason": "钉住公钥已撤销，拒绝"}
        moment = _moment(now)
        signed_moment = _moment(signed_at) if signed_at else moment
        if signed_moment > moment + timedelta(
                seconds=CLOCK_SKEW_SECONDS):
            return {**base, "reason":
                    "signed_at 来自未来（回填/伪造嫌疑），拒绝"}
        if signed_moment < pin.not_before_dt:
            return {**base, "reason": "钉住公钥在签发时未生效"}
        expires = pin.expires_dt
        if expires is not None:
            # retiring 含等号（overlap=0 旧钥签发至轮换时刻）；
            # active 过期为半开区间 [not_before, expires)。
            if pin.status == "retiring":
                if signed_moment > expires:
                    return {**base, "reason":
                            "retiring 旧钥签发晚于轮换截止，拒绝"}
            elif signed_moment >= expires:
                return {**base, "reason": "钉住公钥在签发时已过期"}
            if moment > expires + timedelta(
                    seconds=MAX_ENVELOPE_TTL_SECONDS):
                return {**base, "reason":
                        "钉住公钥已过期/退役超过最大信封 TTL"
                        "（7 天），拒绝回填旧签发时间"}
        if not verify_signature_block(payload, checked, context=context):
            return {**base, "reason": "Ed25519 签名不匹配"}
        return {**base, "verified": True,
                "reason": "Ed25519 签名经钉住公钥核验通过"}

    def rotate(self, instance_id: str, new_public_key: Any,
               proof: Any, *, now: datetime | None = None,
               overlap_seconds: int = 24 * 3600,
               expires_at: datetime | None = None
               ) -> PinnedPublicKey:
        """轮换：旧钥授权 + 新钥持有证明双签，旧钥转 retiring。"""
        if type(overlap_seconds) is not int \
                or not 0 <= overlap_seconds <= MAX_OVERLAP_SECONDS:
            raise AsymmetricSigningError(
                "overlap_seconds 须在 0..30 天之间")
        if isinstance(new_public_key, str):
            new_public = parse_public_key_hex(new_public_key)
        else:
            new_public = validate_public_key(new_public_key)
        moment = _moment(now)
        body = _validate_rotation_proof(
            proof, instance_id=instance_id,
            new_public_key_hex=new_public.hex(), now=moment)
        current = self._pins()
        old = None
        for pin in current:
            if pin.key_id == key_id_for_public_key(new_public) \
                    and pin.instance_id != instance_id:
                raise AsymmetricSigningError(
                    "新公钥已钉住给其他实例，拒绝多实例钉住")
            if pin.instance_id != instance_id:
                continue
            if pin.key_id == key_id_for_public_key(new_public):
                raise AsymmetricSigningError(
                    "新公钥已钉住/已撤销，不得轮换复用")
            if pin.key_id == body["old_key_id"]:
                old = pin
        if old is None or old.status != "active" \
                or not old.valid_at(moment):
            raise AsymmetricSigningError(
                "轮换旧钥不是当前有效 active 钉住公钥")
        proof_payload = {k: v for k, v in body.items()
                         if k not in ("old_signature_hex",
                                      "new_signature_hex")}
        message = _context_bytes("public_key_rotation") \
            + _canonical(proof_payload)
        if not verify_message(
                old.public_key,
                bytes.fromhex(body["old_signature_hex"]), message):
            raise AsymmetricSigningError("轮换证明旧钥签名不匹配")
        if not verify_message(
                new_public,
                bytes.fromhex(body["new_signature_hex"]), message):
            raise AsymmetricSigningError("轮换证明新钥持有签名不匹配")
        retire_expiry = moment + timedelta(seconds=overlap_seconds)
        if old.expires_at is not None:
            retire_expiry = min(
                retire_expiry,
                _parse_iso(old.expires_at, "expires_at"))
        out = []
        for pin in current:
            if pin is old or (pin.instance_id == old.instance_id
                              and pin.key_id == old.key_id):
                if retire_expiry > _parse_iso(
                        pin.not_before, "not_before"):
                    out.append(PinnedPublicKey(
                        instance_id=pin.instance_id,
                        public_key_hex=pin.public_key_hex,
                        pinned_at=pin.pinned_at,
                        not_before=pin.not_before,
                        expires_at=_iso(retire_expiry),
                        status="retiring",
                        supersedes_key_id=pin.supersedes_key_id))
                else:
                    out.append(PinnedPublicKey(
                        instance_id=pin.instance_id,
                        public_key_hex=pin.public_key_hex,
                        pinned_at=pin.pinned_at,
                        not_before=pin.not_before,
                        expires_at=pin.expires_at, status="revoked",
                        supersedes_key_id=pin.supersedes_key_id,
                        revoked_at=_iso(moment),
                        revoke_reason="rotated_no_overlap"))
            else:
                out.append(pin)
        candidate = PinnedPublicKey(
            instance_id=instance_id,
            public_key_hex=new_public.hex(),
            pinned_at=_iso(moment), not_before=_iso(moment),
            expires_at=_iso(_moment(expires_at)) if expires_at else None,
            status="active", supersedes_key_id=old.key_id)
        out.append(candidate)
        self._set_pins(self._validated(out))
        return candidate

    def to_dict(self) -> dict:
        pins = self._pins()
        return {
            "schema_version": 1, "kind": "pinned_public_keys",
            "pins": [p.to_dict() for p in pins],
            "pinned_instances": sorted({p.instance_id for p in pins}),
            "active_pins": sum(1 for p in pins
                               if p.status == "active"),
            "integrity": "legacy_unsigned" if self.legacy_unsigned
            else "hmac-sha256",
        }

    @staticmethod
    def _integrity_key_path(path: Path) -> Path:
        # data/federation/pinned_keys.json -> pinned_keys.key
        path = Path(path)
        return path.with_name(path.stem + ".key")

    @classmethod
    def _load_integrity_key(cls, path: Path, *,
                            create: bool) -> bytes | None:
        key_path = cls._integrity_key_path(path)
        if _is_link_or_junction(key_path):
            raise AsymmetricSigningError(
                "钉住文件完整性密钥是链接，拒绝")
        if not key_path.exists():
            if not create:
                return None
            key = secrets.token_bytes(32)
            try:
                _secure_write_bytes(
                    key_path, key, overwrite=False,
                    label="钉住文件完整性密钥")
            except AsymmetricSigningError:
                if not key_path.exists():
                    raise
                # 并发创建竞态：改读已有密钥。
                return cls._load_integrity_key(path, create=False)
            return key
        key = _secure_read_bytes(
            key_path, max_bytes=1024, label="钉住文件完整性密钥")
        if not 32 <= len(key) <= 1024 or _is_known_weak_seed(
                key[:32]) and len(key) == 32:
            raise AsymmetricSigningError(
                "钉住文件完整性密钥损坏，拒绝")
        return key

    @staticmethod
    def _payload_hmac(payload: dict, key: bytes) -> str:
        body = {k: v for k, v in payload.items() if k != "hmac"}
        return hmac.new(key, _canonical(body),
                        hashlib.sha256).hexdigest()

    def save(self, path: Path) -> Path:
        """落盘并 HMAC 签名（R5 M6，防轮换/撤销回滚重放）。

        独立密钥文件同目录 pinned_keys.key（O_EXCL/0600 首创）；
        旧无签名文件迁移加载后首次 save 即签名并清 legacy 标记。
        """
        path = Path(path)
        _check_no_link_ancestors(path, "公钥钉住文件")
        payload = {"schema_version": 1, "kind": "pinned_public_keys",
                   "pins": [p.to_dict() for p in self._pins()]}
        key = self._load_integrity_key(path, create=True)
        assert key is not None
        payload["hmac"] = self._payload_hmac(payload, key)
        written = _secure_write_json(
            path, payload, overwrite=True, label="公钥钉住文件")
        self.legacy_unsigned = False
        return written

    @classmethod
    def load(cls, path: Path) -> "PinStore":
        """加载并验 HMAC（R5 M6）。

        带 hmac：密钥文件必须存在且验签通过，篡改/回滚拒绝；
        无 hmac 但密钥文件已存在：视为回滚到旧无签名文件，拒绝；
        两者皆无：旧文件迁移，标注 legacy_unsigned，下次 save 签名。
        """
        path = Path(path)
        payload = _secure_read_json(
            path, max_bytes=MAX_PIN_FILE_BYTES, label="公钥钉住文件")
        keys = set(payload.keys())
        if keys not in ({"schema_version", "kind", "pins"},
                        {"schema_version", "kind", "pins", "hmac"}) \
                or payload.get("schema_version") != 1 \
                or payload.get("kind") != "pinned_public_keys" \
                or type(payload.get("pins")) is not list:
            raise AsymmetricSigningError("公钥钉住文件格式不合法")
        # R5 M5：先查条数再逐条校验，防超量条目 DoS。
        if len(payload["pins"]) > MAX_PINS:
            raise AsymmetricSigningError("钉住条目数量超限")
        key = cls._load_integrity_key(path, create=False)
        legacy = False
        if "hmac" in payload:
            signature = payload["hmac"]
            if key is None:
                raise AsymmetricSigningError(
                    "钉住文件带 HMAC 但完整性密钥缺失，拒绝加载")
            if not isinstance(signature, str) \
                    or not re.fullmatch(r"[0-9a-f]{64}", signature) \
                    or not hmac.compare_digest(
                        signature, cls._payload_hmac(payload, key)):
                raise AsymmetricSigningError(
                    "钉住文件 HMAC 不匹配（疑似篡改/回滚），拒绝加载")
        elif key is not None:
            raise AsymmetricSigningError(
                "钉住文件无 HMAC 但完整性密钥已存在"
                "（疑似回滚旧文件），拒绝加载")
        else:
            legacy = True
        store = cls(pins=[PinnedPublicKey.from_dict(entry)
                          for entry in payload["pins"]],
                    legacy_unsigned=legacy)
        return store

_ROTATION_KEYS = frozenset({
    "schema_version", "kind", "instance_id", "old_key_id",
    "new_public_key_hex", "issued_at", "expires_at",
    "old_signature_hex", "new_signature_hex"})


def build_rotation_proof(instance_id: str,
                         old_keypair: SigningKeypair,
                         new_keypair: SigningKeypair, *,
                         now: datetime | None = None,
                         ttl_seconds: int = 3600) -> dict:
    """生成轮换证明（旧钥授权 + 新钥持有证明，双签同一载荷）。"""
    if not isinstance(instance_id, str) \
            or not _INSTANCE_ID_RE.fullmatch(instance_id):
        raise AsymmetricSigningError("instance_id 格式不合法")
    if not isinstance(old_keypair, SigningKeypair) \
            or not isinstance(new_keypair, SigningKeypair):
        raise AsymmetricSigningError("轮换证明须旧/新 SigningKeypair")
    if old_keypair.key_id == new_keypair.key_id:
        raise AsymmetricSigningError("轮换新旧公钥不能相同")
    if type(ttl_seconds) is not int \
            or not 60 <= ttl_seconds <= MAX_ROTATION_TTL_SECONDS:
        raise AsymmetricSigningError("轮换证明有效期须在 60 秒到 7 天")
    moment = _moment(now)
    body = {
        "schema_version": 1, "kind": "public_key_rotation",
        "instance_id": instance_id,
        "old_key_id": old_keypair.key_id,
        "new_public_key_hex": new_keypair.public_key_hex,
        "issued_at": _iso(moment),
        "expires_at": _iso(moment + timedelta(seconds=ttl_seconds)),
    }
    message = _context_bytes("public_key_rotation") + _canonical(body)
    return {**body,
            "old_signature_hex": old_keypair.sign(message).hex(),
            "new_signature_hex": new_keypair.sign(message).hex()}


def _validate_rotation_proof(proof: Any, *, instance_id: str,
                             new_public_key_hex: str,
                             now: datetime) -> dict:
    if not isinstance(proof, dict) \
            or set(proof.keys()) != set(_ROTATION_KEYS):
        raise AsymmetricSigningError("轮换证明字段不合法")
    if proof.get("schema_version") != 1 \
            or proof.get("kind") != "public_key_rotation" \
            or proof.get("instance_id") != instance_id:
        raise AsymmetricSigningError("轮换证明与实例不匹配")
    if not isinstance(proof.get("old_key_id"), str) \
            or not _KEY_ID_RE.fullmatch(proof["old_key_id"]):
        raise AsymmetricSigningError("轮换证明 old_key_id 不合法")
    if proof.get("new_public_key_hex") != new_public_key_hex:
        raise AsymmetricSigningError("轮换证明新公钥不匹配")
    parse_public_key_hex(new_public_key_hex)
    issued = _parse_iso(proof.get("issued_at"), "issued_at")
    expires = _parse_iso(proof.get("expires_at"), "expires_at")
    ttl = (expires - issued).total_seconds()
    if ttl < 60 or ttl > MAX_ROTATION_TTL_SECONDS:
        raise AsymmetricSigningError("轮换证明有效期不合法")
    if issued > now + timedelta(seconds=300):
        raise AsymmetricSigningError("轮换证明 issued_at 来自未来")
    if expires <= now:
        raise AsymmetricSigningError("轮换证明已过期")
    for field_name in ("old_signature_hex", "new_signature_hex"):
        value = proof.get(field_name)
        if not isinstance(value, str) \
                or not _SIGNATURE_HEX_RE.fullmatch(value):
            raise AsymmetricSigningError(
                f"轮换证明 {field_name} 格式不合法")
    return dict(proof)


def asymmetric_signing_status(
        pin_store: PinStore | None = None) -> dict:
    if pin_store is not None and not isinstance(pin_store, PinStore):
        raise AsymmetricSigningError("pin_store 必须是 PinStore")
    pins = pin_store._pins() if pin_store is not None else []
    return {
        "scheme": SCHEME,
        "implementation": IMPLEMENTATION,
        "available": True,
        "constant_time": False,
        "transport_approved": False,
        "decision_ceiling": "needs_confirmation",
        "pinning": "explicit_local_pin_required",
        "pinned_instances": sorted({p.instance_id for p in pins}),
        "active_pins": sum(1 for p in pins if p.status == "active"),
        "pin_store_integrity": (
            "legacy_unsigned" if pin_store is not None
            and pin_store.legacy_unsigned else "hmac-sha256"),
        "note": "Ed25519 纯标准库离线骨架；自报公钥不构成身份，"
                "须本地钉住核验；联邦传输未批准，受理上限仍 "
                "needs_confirmation；接传输前评估经审计密码库/"
                "操作系统密钥库",
    }
