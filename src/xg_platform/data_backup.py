"""平台数据备份 / 恢复演练 / 数据清理（零成本、离线）。

一键备份：data/ 关键库（*.sqlite3 一致性快照、tasks.json、
paper_trading/*.json、plugin_state.json、skill_state.json）+ config/*.json +
skills/*.json + plugins/*.json + pipelines/*.json 打包 zip，
带清单（manifest.json：逐文件 sha256/大小/类型）与哈希校验，
保留最近 N 份轮转。密钥类文件（.env*、*secret*、*token*、*.key、
*.pem、credentials*、隐藏文件、符号链接、锁/WAL 侧车）硬排除，
绝不入包。SQLite 用 backup API 取一致性快照并 integrity_check；
各组件分别一致，非跨库原子事务（与 runtime_backup 同口径）。

签名与加密（v0.4）：新备份一律带 HMAC-SHA256 清单签名，
签名密钥只存本机 ``data/.backup-signing-key.json``（0600、
绝不入包）；带 root 的校验/演练/恢复强制验签，篡改或密钥
缺失/不符一律拒绝。旧版无签名备份恢复须显式
allow_unsigned_legacy=True（知情放行）。可选口令加密导出
（默认关，显式 encrypt=True）：PBKDF2-HMAC-SHA256 派生密钥，
HMAC-CTR 加密 + Encrypt-then-MAC，错误口令在解压前拒绝。
HMAC 签名防本机篡改，不等于跨机来源认证；换机恢复须同时
保管好签名密钥文件，或用口令加密包 + 密钥文件一并迁移。

恢复演练：校验清单哈希后解压到全新临时目录，逐库
integrity_check + 三条审计哈希链校验 + config/skills JSON 解析，
不触碰现网数据。真实恢复必须显式 force=True，且恢复前先自动
备份当前数据（pre-restore 备份，轮转永不删正在恢复的源包），
全部文件先在目标同盘 staging 并校验哈希、再批量原子替换，
失败尽量回滚并报告已覆盖清单；恢复为覆盖式
（备份外现网文件不删除）。恢复前应停平台进程，避免运行中换库。

R4 加固：JSON 密钥扫描解析失败/超限 fail-closed 排除、密钥键
下任意标量/容器递归判定；源目录 symlink/junction 拒绝、复制
O_NOFOLLOW 防 TOCTOU；解压逐条流式哈希验后落盘；空源/超限
创建拒绝且不轮转；签名密钥拒低熵（Windows ACL 残余见
backup_signing_status 的 acl_warning，不假装已强制）。

数据清理：过期记忆删除、旧审计归档导出、已确认旧告警删除、
临时文件清理。dry-run 为默认（只报告不改动）。审计行只导出
归档不删除——删除会断审计哈希链、毁掉防篡改证据。

不启动 Listener/SCM，不发网络请求，不读凭据值。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat as _stat
import tempfile
import uuid
import zipfile
import zlib
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

BACKUP_VERSION = 1
MANIFEST_NAME = "manifest.json"
BACKUP_PREFIX = "xg-backup-"
DEFAULT_KEEP = 7
MAX_KEEP = 100
MAX_BACKUP_ENTRIES = 1_000
MAX_BACKUP_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
_ALLOWED_TOP = ("data", "config", "skills", "plugins", "pipelines")
SIGNING_KEY_NAME = ".backup-signing-key.json"
ENCRYPTED_SUFFIX = ".zip.enc"
ENCRYPTED_MAGIC = b"XG-BACKUP-ENC-1\n"
PASSPHRASE_ENV = "XG_BACKUP_PASSPHRASE"
_PBKDF2_ITERATIONS = 600_000
_PBKDF2_MIN_ITERATIONS = 100_000
_PBKDF2_MAX_ITERATIONS = 2_000_000
_MIN_PASSPHRASE_CHARS = 8
_MAX_PASSPHRASE_CHARS = 1024

_SECRET_NAME = re.compile(
    r"(\.env($|\.)|secret|token|credential|passwd|password|"
    r"api[_-]?key|apikey|auth|bearer|session|cookie|"
    r"id_(rsa|ed25519|ecdsa)|private[_-]?key|signing[_-]?key|"
    r"(^|[_-])seed([_-]|$|\.)|seed[_-]?phrase|"
    r"\.key$|\.pem$|\.p12$|\.pfx$|^\.local_token$)",
    re.IGNORECASE)
# JSON 密钥扫描上限（R4 M12）：超限无法全量核验，fail-closed 排除，
# 不把未扫描的大 JSON 明文入包。
MAX_JSON_SECRET_SCAN_BYTES = 16 * 1024 * 1024
_MAX_JSON_SCAN_NODES = 200_000
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
# 密钥键按词组件判定（R4 M3 补 pass/pwd/passwd）：组件精确匹配
# 避免 passed/pass_rate/max_output_tokens/secretary 等误杀。
_SECRET_KEY_COMPONENTS = frozenset({
    "secret", "secrets", "token", "password", "passwd", "pwd",
    "pass", "passphrase", "credential", "credentials", "bearer",
    "apikey", "auth", "seed", "seedphrase"})
_SECRET_KEY_JOINED = ("apikey", "privatekey", "accesskey",
                      "secretkey", "sessionkey", "signingkey")


def _safe_echo(value) -> str:
    """文件名/条目名回显净化：控制字符替换、限长，防终端注入。"""
    text = str(value)
    cleaned = "".join(
        ch if ch.isprintable() else "�" for ch in text)
    return cleaned[:160]


def _is_link_or_junction(path: Path) -> bool:
    """Symlink, Windows junction, or other reparse point."""
    try:
        info = Path(path).lstat()
    except OSError:
        return False
    if _stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    if attrs & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _key_components(key: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    spaced = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", spaced)
    return [part for part in
            re.split(r"[^a-z0-9]+", spaced.lower()) if part]


def _is_secret_json_key(key: str) -> bool:
    components = _key_components(key)
    if any(part in _SECRET_KEY_COMPONENTS for part in components):
        return True
    joined = "".join(components)
    return any(marker in joined for marker in _SECRET_KEY_JOINED)


def _value_has_secret_scalar(value) -> bool:
    """密钥键下任意标量/容器递归判定：非空字符串、非零数字
    （含嵌套 dict/list 内）都算密钥材料；bool/null 不算。"""
    stack = [value]
    seen = 0
    while stack:
        seen += 1
        if seen > _MAX_JSON_SCAN_NODES:
            return True  # 无法全量核验，fail-closed
        item = stack.pop()
        if isinstance(item, str):
            if item.strip():
                return True
        elif isinstance(item, bool) or item is None:
            continue
        elif isinstance(item, (int, float)):
            if item != 0:
                return True
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _pair_holds_secret(key, value) -> bool:
    if not isinstance(key, str):
        return True  # JSON 键恒为字符串，异常即 fail-closed
    lowered = key.lower()
    if lowered.endswith("_env"):
        # 正常 *_env 引用（环境变量名/null）不误杀；值不是合法
        # 变量名且键名本身是密钥类（api_key_env=sk-...）则判定。
        if value is None or (isinstance(value, str)
                             and _ENV_NAME_RE.match(value)):
            return False
        if _is_secret_json_key(key[:-4]) or _is_secret_json_key(key):
            return _value_has_secret_scalar(value)
        return False
    if _is_secret_json_key(key):
        return _value_has_secret_scalar(value)
    return False


def _json_contains_secret_value(path: Path) -> bool:
    """True if a JSON file holds a secret-looking value.

    R4 M3 fail-closed：解析失败、超扫描上限、节点超限一律按
    含密钥处理（排除入包），不再静默放行。``*_env`` 环境变量
    名引用与 null/空值豁免；重复键经 object_pairs_hook 逐对
    检查，``{"api_key":"x","api_key":""}`` 不能绕过。
    """
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_JSON_SECRET_SCAN_BYTES + 1)
    except OSError:
        return True
    if len(raw) > MAX_JSON_SECRET_SCAN_BYTES:
        return True
    found = False
    nodes = 0

    def hook(pairs):
        nonlocal found, nodes
        nodes += len(pairs)
        if nodes > _MAX_JSON_SCAN_NODES:
            found = True
        for key, value in pairs:
            if _pair_holds_secret(key, value):
                found = True
        return dict(pairs)

    try:
        json.loads(raw, object_pairs_hook=hook)
    except (ValueError, RecursionError):
        return True
    return found


_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class BackupError(ValueError):
    """备份/恢复/清理的 fail-closed 错误。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_secret_name(name: str) -> bool:
    return bool(_SECRET_NAME.search(name)) or name.startswith(".")


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ------------------------------------------------------------ 签名密钥
def signing_key_path(root: Path) -> Path:
    return Path(root) / "data" / SIGNING_KEY_NAME


def _key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:16]


_MAX_SIGNING_KEY_FILE_BYTES = 16 * 1024


def _is_low_entropy_key(key: bytes) -> bool:
    """R4 M11：全同字节、短周期重复（含可打印重复模式）、
    等差序列、不同字节过少都算低熵，拒绝用作签名密钥。"""
    if len(set(key)) < 10:
        return True
    for period in range(1, 17):
        if len(key) >= period * 2 and all(
                key[i] == key[i % period] for i in range(len(key))):
            return True
    diffs = {(key[i + 1] - key[i]) % 256
             for i in range(len(key) - 1)}
    return len(diffs) == 1


def _load_signing_key(root: Path, *, create: bool = False) -> bytes | None:
    """本机签名密钥；缺失返回 None（create 时安全生成）。

    密钥文件损坏/弱密钥/符号链接一律 fail-closed 报错，绝不
    静默重生（重生会让旧签名备份全部不可验且掩盖篡改）。
    """
    path = signing_key_path(root)
    if _is_link_or_junction(path):
        raise BackupError(
            "备份签名密钥文件是符号链接/junction，拒绝使用")
    if not path.is_file():
        if not create:
            return None
        if _is_link_or_junction(path.parent):
            raise BackupError(
                "data 目录是符号链接/junction，拒绝生成签名密钥")
        path.parent.mkdir(parents=True, exist_ok=True)
        if _is_link_or_junction(path.parent):
            raise BackupError(
                "data 目录是符号链接/junction，拒绝生成签名密钥")
        key = secrets.token_bytes(32)
        payload = json.dumps({
            "version": 1, "key_hex": key.hex(),
            "created_at": _now().isoformat(),
            "warning": "备份签名密钥：绝不入包/外发，丢失则旧签名备份不可验",
        }, ensure_ascii=False, indent=2) + "\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            return _load_signing_key(root)
        except OSError as exc:
            raise BackupError(
                f"生成备份签名密钥失败：{type(exc).__name__}") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise BackupError(
                f"生成备份签名密钥失败：{type(exc).__name__}") from exc
        return key
    if os.name != "nt":
        mode = _stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise BackupError(
                "备份签名密钥文件权限过宽（应为 0600），拒绝使用")
    # R4 M11：限大小读（防超大文件拖垮/藏匿），低熵密钥拒绝。
    # Windows ACL 残余：os.open 的 0o600 在 Windows 不产生
    # DACL 限制，本模块不假装已强制 ACL；backup_signing_status
    # 以 acl_warning 明示，靠用户目录权限 + 密钥不入包兜底。
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_SIGNING_KEY_FILE_BYTES + 1)
        if len(raw) > _MAX_SIGNING_KEY_FILE_BYTES:
            raise BackupError("备份签名密钥文件超大小上限，拒绝使用")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) \
                or type(data.get("version")) is not int \
                or data.get("version") != 1 \
                or not isinstance(data.get("key_hex"), str):
            raise BackupError(
                "备份签名密钥文件不合法或密钥过弱，拒绝使用")
        key = bytes.fromhex(data["key_hex"])
    except BackupError:
        raise
    except (OSError, ValueError, KeyError, TypeError,
            RecursionError) as exc:
        raise BackupError("备份签名密钥文件损坏，拒绝使用") from exc
    if len(key) < 32 or _is_low_entropy_key(key):
        raise BackupError(
            "备份签名密钥过弱（长度不足或低熵模式），拒绝使用")
    return key


def backup_signing_status(root: Path) -> dict:
    """只报密钥是否存在与指纹，永不回显密钥值。

    acl_enforced/acl_warning 如实标注平台口径（R4 M11）：
    POSIX 强制 0600；Windows 未设置 DACL，不假装已强制，
    残余靠用户目录权限，acl_warning 明示。
    """
    acl = {
        "acl_enforced": os.name != "nt",
        "acl_warning": (
            "Windows 未强制签名密钥文件 DACL（残余）：请确保 "
            "data 目录仅当前用户可读" if os.name == "nt" else None),
    }
    try:
        key = _load_signing_key(Path(root))
    except BackupError as exc:
        return {"key_present": False, "key_id": None,
                "error": str(exc), **acl}
    return {"key_present": key is not None,
            "key_id": _key_id(key) if key else None, "error": None,
            **acl}


def _canonical_json(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _sign_manifest(manifest: dict, key: bytes) -> dict:
    body = {k: v for k, v in manifest.items() if k != "signature"}
    signature = hmac.new(
        key, b"xg-backup-manifest-v1\n" + _canonical_json(body),
        hashlib.sha256).hexdigest()
    return {"algorithm": "HMAC-SHA256", "key_id": _key_id(key),
            "signature": signature}


def _signature_state(manifest: dict, key: bytes | None) -> dict:
    """signed / verified（None=未核验）/ key_id；畸形签名按未验处理。"""
    block = manifest.get("signature")
    if block is None:
        return {"signed": False, "signature_verified": False,
                "key_id": None}
    if not isinstance(block, dict) \
            or block.get("algorithm") != "HMAC-SHA256" \
            or not isinstance(block.get("key_id"), str) \
            or not isinstance(block.get("signature"), str) \
            or not re.fullmatch(r"[0-9a-f]{64}", block["signature"]):
        return {"signed": True, "signature_verified": False,
                "key_id": None, "malformed": True}
    if key is None:
        return {"signed": True, "signature_verified": None,
                "key_id": block["key_id"]}
    expected = _sign_manifest(manifest, key)
    verified = block["key_id"] == expected["key_id"] and \
        hmac.compare_digest(block["signature"], expected["signature"])
    return {"signed": True, "signature_verified": verified,
            "key_id": block["key_id"]}


# ------------------------------------------------------------ 口令加密
def _validate_passphrase(passphrase) -> str:
    if not isinstance(passphrase, str) \
            or not _MIN_PASSPHRASE_CHARS <= len(passphrase) \
            <= _MAX_PASSPHRASE_CHARS:
        raise BackupError(
            f"备份口令须为 {_MIN_PASSPHRASE_CHARS}.."
            f"{_MAX_PASSPHRASE_CHARS} 字符")
    return passphrase


def is_encrypted_backup(path: Path) -> bool:
    """按魔数判定加密容器（不信扩展名）。"""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as handle:
            return handle.read(len(ENCRYPTED_MAGIC)) == ENCRYPTED_MAGIC
    except OSError:
        return False


def _derive_keys(passphrase: str, salt: bytes,
                 iterations: int) -> tuple[bytes, bytes]:
    material = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"), salt, iterations,
        dklen=64)
    return material[:32], material[32:]


def _xor_keystream(enc_key: bytes, nonce: bytes, data: bytes,
                   offset: int) -> bytes:
    out = bytearray(len(data))
    pos = 0
    while pos < len(data):
        block_index = (offset + pos) // 32
        block = hmac.new(
            enc_key, nonce + block_index.to_bytes(8, "big"),
            hashlib.sha256).digest()
        start = (offset + pos) % 32
        take = min(32 - start, len(data) - pos)
        for i in range(take):
            out[pos + i] = data[pos + i] ^ block[start + i]
        pos += take
    return bytes(out)


def _open_excl_tmp(destination: Path, tag: str):
    """O_EXCL 唯一名临时文件（同目录）：防预置 symlink 劫持写，
    返回 (fd, tmp_path)；调用方负责失败清理。"""
    destination = Path(destination)
    for _ in range(16):
        tmp = destination.with_name(
            f".{destination.name}.{tag}-{uuid.uuid4().hex}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_BINARY", 0)
        try:
            return os.open(tmp, flags, 0o600), tmp
        except FileExistsError:
            continue
    raise BackupError("无法创建唯一临时文件")


def _encrypt_file(source: Path, destination: Path,
                  passphrase: str) -> None:
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(
        passphrase, salt, _PBKDF2_ITERATIONS)
    header = {
        "version": 1, "kdf": "PBKDF2-HMAC-SHA256",
        "iterations": _PBKDF2_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "cipher": "HMAC-CTR", "mac": "HMAC-SHA256-encrypt-then-mac",
        "plaintext_size": source.stat().st_size,
        "plaintext_sha256": _sha256_file(source),
    }
    mac = hmac.new(mac_key, _canonical_json(header), hashlib.sha256)
    offset = 0
    fd, tmp = _open_excl_tmp(destination, "enc")
    try:
        with source.open("rb") as src, os.fdopen(fd, "wb") as dst:
            dst.write(ENCRYPTED_MAGIC)
            # 先占位写头部行，MAC 算完后回填（头部长度须固定）
            header_line_len = len(_canonical_json(
                {**header, "mac_hex": "0" * 64})) + 1
            dst.write(b" " * header_line_len)
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                cipher = _xor_keystream(enc_key, nonce, chunk, offset)
                offset += len(chunk)
                mac.update(cipher)
                dst.write(cipher)
            dst.seek(len(ENCRYPTED_MAGIC))
            line = _canonical_json({**header, "mac_hex": mac.hexdigest()})
            if len(line) + 1 != header_line_len:
                raise BackupError("加密备份头部长度不一致")
            dst.write(line + b"\n")
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, destination)
    finally:
        if tmp.exists():
            tmp.unlink()


def _decrypt_file(source: Path, destination: Path,
                  passphrase: str) -> None:
    """验 MAC 后才产出明文；错误口令/篡改一律拒绝且不留明文。"""
    _validate_passphrase(passphrase)
    if source.stat().st_size > MAX_BACKUP_TOTAL_BYTES + 1024 * 1024:
        raise BackupError("加密备份文件超大小上限")
    with source.open("rb") as handle:
        if handle.read(len(ENCRYPTED_MAGIC)) != ENCRYPTED_MAGIC:
            raise BackupError("不是加密备份容器")
        header_line = handle.readline(8192)
        if len(header_line) >= 8192 or not header_line.endswith(b"\n"):
            raise BackupError("加密备份头部损坏")
        try:
            header = json.loads(header_line.decode("utf-8"))
            salt = base64.b64decode(header["salt"], validate=True)
            nonce = base64.b64decode(header["nonce"], validate=True)
            iterations = header["iterations"]
            mac_hex = header["mac_hex"]
        except (ValueError, KeyError, TypeError,
                RecursionError) as exc:
            raise BackupError("加密备份头部损坏") from exc
        if type(header.get("version")) is not int \
                or header.get("version") != 1 \
                or header.get("kdf") != "PBKDF2-HMAC-SHA256" \
                or type(iterations) is not int \
                or not _PBKDF2_MIN_ITERATIONS <= iterations \
                <= _PBKDF2_MAX_ITERATIONS \
                or len(salt) != 16 or len(nonce) != 16 \
                or not isinstance(mac_hex, str) \
                or not re.fullmatch(r"[0-9a-f]{64}", mac_hex) \
                or type(header.get("plaintext_size")) is not int \
                or not 0 <= header["plaintext_size"] \
                <= MAX_BACKUP_TOTAL_BYTES:
            raise BackupError("加密备份头部参数不合法")
        enc_key, mac_key = _derive_keys(passphrase, salt, iterations)
        body = {k: v for k, v in header.items() if k != "mac_hex"}
        mac = hmac.new(mac_key, _canonical_json(body), hashlib.sha256)
        cipher_start = handle.tell()
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            mac.update(chunk)
        if not hmac.compare_digest(mac.hexdigest(), mac_hex):
            raise BackupError(
                "加密备份 MAC 校验失败（口令错误或文件被篡改），拒绝")
        handle.seek(cipher_start)
        offset = 0
        digest = hashlib.sha256()
        fd, tmp = _open_excl_tmp(destination, "dec")
        try:
            with os.fdopen(fd, "wb") as dst:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    plain = _xor_keystream(
                        enc_key, nonce, chunk, offset)
                    offset += len(chunk)
                    digest.update(plain)
                    dst.write(plain)
                dst.flush()
                os.fsync(dst.fileno())
            if offset != header["plaintext_size"] \
                    or digest.hexdigest() != header.get(
                        "plaintext_sha256"):
                raise BackupError("加密备份明文校验失败，拒绝")
            os.replace(tmp, destination)
        finally:
            if tmp.exists() or _is_link_or_junction(tmp):
                tmp.unlink()


def _file_identity(path: Path):
    try:
        info = Path(path).lstat()
    except OSError:
        return None
    if not info.st_ino:
        return None
    return (info.st_dev, info.st_ino)


def _sha256_fd(fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def _copy_file_nofollow(source: Path, destination: Path) -> None:
    """复制防 TOCTOU（R4 M4）：先 O_NOFOLLOW 打开源并核对
    身份（Windows 无 O_NOFOLLOW 时打开前后复核链接/身份），
    复制后逐字节哈希比对副本与已打开的源 fd——源在复制期间
    被换成链接/他文件必然哈希不一致并中止清理，绝不把替换
    内容打包。目标 O_EXCL 临时名，验后改名。"""
    source, destination = Path(source), Path(destination)
    if _is_link_or_junction(source):
        raise BackupError(
            f"备份源是符号链接/junction，拒绝：{_safe_echo(source.name)}")
    identity_before = _file_identity(source)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    try:
        src_fd = os.open(source, flags)
    except OSError as exc:
        raise BackupError(
            f"打开备份源失败 {_safe_echo(source.name)}："
            f"{type(exc).__name__}") from exc
    try:
        info = os.fstat(src_fd)
        if not _stat.S_ISREG(info.st_mode):
            raise BackupError(
                f"备份源不是普通文件，拒绝：{_safe_echo(source.name)}")
        if _is_link_or_junction(source) or (
                identity_before is not None
                and info.st_ino
                and (info.st_dev, info.st_ino) != identity_before):
            raise BackupError(
                f"备份源在打开时被替换，拒绝：{_safe_echo(source.name)}")
        dst_fd, tmp = _open_excl_tmp(destination, "copy")
        os.close(dst_fd)
        try:
            shutil.copyfile(source, tmp)
            if _is_link_or_junction(tmp) or _is_link_or_junction(source):
                raise BackupError(
                    "备份源/副本在复制中变为链接，拒绝："
                    f"{_safe_echo(source.name)}")
            tmp_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
                | getattr(os, "O_BINARY", 0)
            tmp_fd = os.open(tmp, tmp_flags)
            try:
                copied_hash = _sha256_fd(tmp_fd)
            finally:
                os.close(tmp_fd)
            if copied_hash != _sha256_fd(src_fd):
                raise BackupError(
                    "备份源在复制期间被替换，拒绝："
                    f"{_safe_echo(source.name)}")
            sync_fd = os.open(
                tmp, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0))
            try:
                os.fsync(sync_fd)
            finally:
                os.close(sync_fd)
            os.replace(tmp, destination)
        finally:
            if tmp.exists():
                tmp.unlink()
    finally:
        os.close(src_fd)


def _sqlite_snapshot(source: Path, target: Path) -> None:
    # sqlite3.connect 按路径打开会跟随链接：前后复核链接+身份
    # （Windows 无 O_NOFOLLOW 等价物，残余竞态靠复核收窄）。
    if _is_link_or_junction(source):
        raise BackupError(
            f"备份源是符号链接/junction，拒绝：{_safe_echo(source.name)}")
    identity_before = _file_identity(source)
    with closing(sqlite3.connect(str(source), timeout=10)) as src:
        with closing(sqlite3.connect(str(target), timeout=10)) as dst:
            src.backup(dst)
            dst.commit()
    if _is_link_or_junction(source) or (
            identity_before is not None
            and _file_identity(source) not in (None, identity_before)):
        raise BackupError(
            f"备份源在快照时被替换，拒绝：{_safe_echo(source.name)}")
    _sqlite_integrity(target)


def _sqlite_integrity(path: Path) -> str:
    try:
        with closing(sqlite3.connect(
                Path(path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            row = db.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error as exc:
        raise BackupError(
            f"SQLite 完整性检查失败 {_safe_echo(path.name)}: "
            f"{type(exc).__name__}"
        ) from exc
    if not row or row[0] != "ok":
        raise BackupError(
            f"SQLite 完整性检查未通过 {_safe_echo(path.name)}")
    return "ok"


def _require_real_source_dir(path: Path, label: str) -> None:
    """源目录 symlink/junction 拒绝（R4 M4）：不静默跳过，
    避免备份看似成功却缺数据、或被链接引到项目外。"""
    if _is_link_or_junction(path):
        raise BackupError(
            f"备份源目录是符号链接/junction，拒绝备份：{label}")


def collect_backup_sources(root: Path) -> list[tuple[Path, str, str]]:
    """(源路径, 包内 arcname, kind)；密钥/隐藏/链接文件/侧车
    排除，源目录是 symlink/junction 直接拒绝（R4 M4）。"""
    root = Path(root)
    found: list[tuple[Path, str, str]] = []

    def consider(path: Path, arcname: str, kind: str) -> None:
        if _is_link_or_junction(path) or not path.is_file():
            return
        if is_secret_name(path.name):
            return
        if kind == "json" and _json_contains_secret_value(path):
            return  # secret value inside JSON: never pack plaintext
        if path.name.endswith(_SIDECAR_SUFFIXES) or \
                path.name.endswith(".lock"):
            return
        found.append((path, arcname, kind))

    data_dir = root / "data"
    _require_real_source_dir(data_dir, "data")
    if data_dir.is_dir():
        for path in sorted(data_dir.glob("*.sqlite3")):
            consider(path, f"data/{path.name}", "sqlite")
        consider(data_dir / "tasks.json", "data/tasks.json", "json")
        consider(data_dir / "plugin_state.json",
                 "data/plugin_state.json", "json")
        consider(data_dir / "plugin_usage.json",
                 "data/plugin_usage.json", "json")
        consider(data_dir / "skill_state.json",
                 "data/skill_state.json", "json")
        paper = data_dir / "paper_trading"
        _require_real_source_dir(paper, "data/paper_trading")
        if paper.is_dir():
            for path in sorted(paper.glob("*.json")):
                consider(path, f"data/paper_trading/{path.name}", "json")
    for top in ("config", "skills", "plugins", "pipelines"):
        folder = root / top
        _require_real_source_dir(folder, top)
        if folder.is_dir():
            for path in sorted(folder.glob("*.json")):
                consider(path, f"{top}/{path.name}", "json")
    return found


def list_backups(backup_dir: Path) -> list[Path]:
    """按文件名（时间戳）升序的备份 zip 列表。"""
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return []
    return sorted(
        p for p in backup_dir.glob(f"{BACKUP_PREFIX}*")
        if p.is_file() and not _is_link_or_junction(p)
        and (p.name.endswith(".zip")
             or p.name.endswith(ENCRYPTED_SUFFIX)))


def _rotate(backup_dir: Path, keep: int,
            exclude=(), count_toward_keep=()) -> list[str]:
    """轮转保留最近 keep 份。

    exclude 内的备份永不删除且不占配额（R4 M5：正在恢复的
    源包，总数可为 keep+排除数）；count_toward_keep 内的备份
    永不删除但占配额（本次新包，防时钟偏差被轮转掉）。"""
    def key(item):
        return os.path.normcase(str(Path(item).resolve()))
    excluded = {key(item) for item in exclude if item is not None}
    counted = {key(item) for item in count_toward_keep
               if item is not None}
    backups = list_backups(backup_dir)
    quota = keep - sum(1 for path in backups
                       if key(path) in counted)
    quota = max(quota, 0)
    candidates = [path for path in backups
                  if key(path) not in excluded
                  and key(path) not in counted]
    removed = []
    excess = len(candidates) - quota
    for path in candidates[:excess] if excess > 0 else []:
        path.unlink()
        removed.append(path.name)
    return removed


def create_backup(root: Path, backup_dir: Path | None = None, *,
                  keep: int = DEFAULT_KEEP,
                  now: datetime | None = None,
                  encrypt: bool = False,
                  passphrase: str | None = None,
                  exclude_from_rotation: Path | None = None) -> dict:
    """一键备份（HMAC 签名；可选口令加密）并轮转。

    加密默认关：encrypt=True 必须同时给 passphrase；只给
    passphrase 不加密会被拒绝，避免误以为已加密。
    R4 M12：空源拒绝、条目/总字节上限与恢复侧一致，超限
    中止且不产生新包、不轮转（旧备份原样保留）。
    exclude_from_rotation：轮转永不删除该备份（恢复源包）。
    """
    root = Path(root)
    if not root.is_dir():
        raise BackupError("平台根目录不存在")
    if type(keep) is not int or not 1 <= keep <= MAX_KEEP:
        raise BackupError(f"keep 须在 1..{MAX_KEEP}")
    if encrypt:
        _validate_passphrase(passphrase)
    elif passphrase is not None:
        raise BackupError(
            "给了口令但未显式 encrypt=True，拒绝（避免误以为已加密）")
    sources = collect_backup_sources(root)
    if not sources:
        raise BackupError(
            "备份源为空（无可备份文件或全部被密钥排除），"
            "拒绝生成空备份且不轮转")
    # 恢复侧条目上限含 manifest 本身，创建侧预留 1 条。
    if len(sources) > MAX_BACKUP_ENTRIES - 1:
        raise BackupError(
            f"备份条目数超上限（{len(sources)} > "
            f"{MAX_BACKUP_ENTRIES - 1}），中止且不轮转")
    approx_total = 0
    for source, _arcname, _kind in sources:
        try:
            approx_total += source.stat().st_size
        except OSError as exc:
            raise BackupError(
                f"备份源不可读 {_safe_echo(source.name)}："
                f"{type(exc).__name__}") from exc
    if approx_total > MAX_BACKUP_TOTAL_BYTES:
        raise BackupError(
            f"备份总字节超上限（{approx_total} > "
            f"{MAX_BACKUP_TOTAL_BYTES}），中止且不轮转")
    folded = [arcname.casefold() for _src, arcname, _kind in sources]
    if len(folded) != len(set(folded)):
        raise BackupError("备份源含大小写碰撞路径，拒绝打包")
    signing_key = _load_signing_key(root, create=True)
    backup_dir = Path(backup_dir) if backup_dir else root / "data" / "backups"
    if _is_link_or_junction(backup_dir):
        raise BackupError("备份目录不能是符号链接/junction")
    # backup_dir 在 root 内时，中间组件也不得是链接。
    try:
        relative = backup_dir.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        relative = None
    if relative is not None:
        _check_parent_chain(root, relative.parts)
    backup_dir.mkdir(parents=True, exist_ok=True)
    if _is_link_or_junction(backup_dir):
        raise BackupError("备份目录不能是符号链接/junction")
    moment = now or _now()
    stamp = moment.strftime("%Y%m%d-%H%M%S-%f")
    name = f"{BACKUP_PREFIX}{stamp}-{uuid.uuid4().hex[:6]}" \
        + (ENCRYPTED_SUFFIX if encrypt else ".zip")
    destination = backup_dir / name

    staging = Path(tempfile.mkdtemp(prefix=".xg-backup-", dir=backup_dir))
    try:
        entries = []
        staged_total = 0
        for source, arcname, kind in sources:
            staged = staging / arcname
            staged.parent.mkdir(parents=True, exist_ok=True)
            if kind == "sqlite":
                _sqlite_snapshot(source, staged)
            else:
                _copy_file_nofollow(source, staged)
                # 扫描与复制之间的竞态兜底：staged 副本再扫一遍，
                # 含密钥即整包中止（不静默丢文件）。
                if _json_contains_secret_value(staged):
                    raise BackupError(
                        "备份源在复制期间变为含密钥 JSON，中止："
                        f"{_safe_echo(arcname)}")
            size = staged.stat().st_size
            staged_total += size
            if staged_total > MAX_BACKUP_TOTAL_BYTES:
                raise BackupError(
                    "备份总字节超上限，中止且不轮转")
            entries.append({
                "arcname": arcname, "kind": kind,
                "size_bytes": size,
                "sha256": _sha256_file(staged)})
        manifest = {
            "backup_version": BACKUP_VERSION,
            "created_at": moment.isoformat(),
            "consistency": "component_consistent_not_cross_store_atomic",
            "secrets_included": False,
            "encryption": "passphrase-hmac-ctr" if encrypt else "none",
            "warning": ("口令加密备份，口令丢失不可恢复"
                        if encrypt else
                        "明文备份（含记忆/审批内容），请按明文保管"),
            "files": entries,
            "file_count": len(entries),
            "total_bytes": staged_total,
        }
        manifest["signature"] = _sign_manifest(manifest, signing_key)
        manifest_text = json.dumps(
            manifest, ensure_ascii=False, indent=2) + "\n"
        if staged_total + len(manifest_text.encode("utf-8")) \
                > MAX_BACKUP_TOTAL_BYTES:
            raise BackupError(
                "备份总字节（含清单）超上限，中止且不轮转")
        tmp_zip = staging / "backup.zip.tmp"
        with zipfile.ZipFile(tmp_zip, "w",
                             zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(MANIFEST_NAME, manifest_text)
            for entry in entries:
                archive.write(staging / entry["arcname"],
                              entry["arcname"])
        if encrypt:
            _encrypt_file(tmp_zip, destination, passphrase)
        else:
            os.replace(tmp_zip, destination)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    removed = _rotate(
        backup_dir, int(keep),
        exclude=(exclude_from_rotation,),
        count_toward_keep=(destination,))
    return {"path": str(destination), "name": name,
            "manifest": manifest, "rotated_removed": removed,
            "backup_dir": str(backup_dir), "keep": int(keep),
            "signed": True, "key_id": _key_id(signing_key),
            "encrypted": bool(encrypt)}


_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(10)}
    | {f"LPT{i}" for i in range(10)})
_MAX_ARCNAME_CHARS = 512
_MAX_ARCNAME_DEPTH = 8
_MAX_ARCNAME_COMPONENT_CHARS = 200
_KIND_SUFFIX = {"sqlite": ".sqlite3", "json": ".json"}


def _validate_arcname(arcname: str, kind: str | None = None) -> None:
    if not isinstance(arcname, str) or not arcname:
        raise BackupError(
            f"备份内路径不合法或属密钥类：{_safe_echo(arcname)}")
    pure = PurePosixPath(arcname)
    # Colon (drive/ADS), trailing dot/space (Win32 aliasing), empty or
    # dot components, control chars, Windows reserved device names
    # (CON/NUL/COM1... incl. with extension), over-deep paths and
    # over-long components are all refused per component (R4).
    bad_component = any(
        part in ("", ".", "..") or part.endswith((".", " "))
        or ":" in part
        or len(part) > _MAX_ARCNAME_COMPONENT_CHARS
        or part.split(".")[0].upper() in _WINDOWS_RESERVED
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in part)
        for part in arcname.split("/"))
    if (arcname.startswith("/") or "\\" in arcname or bad_component
            or len(arcname) > _MAX_ARCNAME_CHARS
            or not pure.parts or pure.parts[0] not in _ALLOWED_TOP
            or not 2 <= len(pure.parts) <= _MAX_ARCNAME_DEPTH
            or is_secret_name(pure.name)):
        raise BackupError(
            f"备份内路径不合法或属密钥类：{_safe_echo(arcname)}")
    if kind is not None and not arcname.lower().endswith(
            _KIND_SUFFIX.get(kind, "")):
        raise BackupError(
            f"备份条目 kind 与扩展名不一致：{_safe_echo(arcname)}")


def _check_parent_chain(base: Path, parts) -> None:
    """Existing ancestors under base must be real directories."""
    current = Path(base)
    for part in parts:
        current = current / part
        if _is_link_or_junction(current):
            raise BackupError(
                f"恢复父目录是符号链接/junction，拒绝：{current}")
        if current.exists() and not current.is_dir():
            raise BackupError(f"恢复父路径不是目录，拒绝：{current}")


def _check_archive_caps(archive: zipfile.ZipFile) -> None:
    """Zip-bomb guard from the central directory, before any read."""
    infos = archive.infolist()
    if len(infos) > MAX_BACKUP_ENTRIES:
        raise BackupError(
            f"备份条目数超上限（{len(infos)} > {MAX_BACKUP_ENTRIES}）")
    total = sum(info.file_size for info in infos)
    if total > MAX_BACKUP_TOTAL_BYTES:
        raise BackupError(
            f"备份总解压字节超上限（{total} > "
            f"{MAX_BACKUP_TOTAL_BYTES}）")
    names = [info.filename for info in infos]
    if len(names) != len(set(names)):
        raise BackupError("备份 zip 含重复条目")
    folded = [name.casefold() for name in names]
    if len(folded) != len(set(folded)):
        raise BackupError("备份 zip 含大小写碰撞条目")


def _read_entry_bounded(archive: zipfile.ZipFile, name: str,
                        limit: int) -> bytes:
    info = archive.getinfo(name)
    if info.file_size > limit:
        raise BackupError(f"备份条目超大小上限：{name}")
    with archive.open(info) as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise BackupError(f"备份条目超大小上限：{name}")
    return raw


def _read_manifest(archive: zipfile.ZipFile) -> dict:
    _check_archive_caps(archive)
    names = archive.namelist()
    if MANIFEST_NAME not in names:
        raise BackupError("备份缺少 manifest.json 清单")
    try:
        manifest = json.loads(
            _read_entry_bounded(
                archive, MANIFEST_NAME, MAX_MANIFEST_BYTES)
            .decode("utf-8"))
    except BackupError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError,
            RecursionError) as exc:
        raise BackupError("备份清单损坏") from exc
    if (not isinstance(manifest, dict)
            or type(manifest.get("backup_version")) is not int
            or manifest.get("backup_version") != BACKUP_VERSION
            or manifest.get("secrets_included") is not False
            or not isinstance(manifest.get("files"), list)):
        raise BackupError("备份清单版本/字段不合法")
    if len(manifest["files"]) > MAX_BACKUP_ENTRIES:
        raise BackupError("备份清单条目数超上限")
    total = 0
    for entry in manifest["files"]:
        if (not isinstance(entry, dict)
                or not isinstance(entry.get("arcname"), str)
                or entry.get("kind") not in ("sqlite", "json")
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                or type(entry.get("size_bytes")) is not int
                or entry["size_bytes"] < 0):
            raise BackupError("备份清单文件条目不合法")
        _validate_arcname(entry["arcname"], entry["kind"])
        total += entry["size_bytes"]
        if total > MAX_BACKUP_TOTAL_BYTES:
            raise BackupError("备份清单总字节超上限")
    listed = {e["arcname"] for e in manifest["files"]}
    if len(listed) != len(manifest["files"]):
        raise BackupError("备份清单含重复文件")
    folded = [name.casefold() for name in listed]
    if len(folded) != len(set(folded)):
        raise BackupError("备份清单含大小写碰撞文件")
    # file_count/total_bytes 对账（R4）：旧版清单可缺失，出现则
    # 必须严格 int 且与逐条清单一致，不一致拒绝。
    if "file_count" in manifest and (
            type(manifest["file_count"]) is not int
            or manifest["file_count"] != len(manifest["files"])):
        raise BackupError("备份清单 file_count 与文件清单不一致")
    if "total_bytes" in manifest and (
            type(manifest["total_bytes"]) is not int
            or manifest["total_bytes"] < 0):
        raise BackupError("备份清单 total_bytes 不合法")
    # total_bytes 数值对账在 verify_backup 报告
    # manifest_consistent/warnings，恢复/演练据此拒绝；
    # verify 本身保留哈希自洽口径（旧版/伪造包可分辨）。
    extra = set(names) - listed - {MANIFEST_NAME}
    if extra:
        raise BackupError(
            "备份含清单外文件："
            + ", ".join(_safe_echo(n) for n in sorted(extra)[:5]))
    missing = listed - set(names)
    if missing:
        raise BackupError(
            "备份缺失清单文件："
            + ", ".join(_safe_echo(n) for n in sorted(missing)[:5]))
    return manifest


def verify_backup(zip_path: Path, *, root: Path | None = None,
                  passphrase: str | None = None,
                  allow_unsigned_legacy: bool = False) -> dict:
    """校验清单哈希/大小/密钥排除；不解压到现网。

    给 root 时强制验签：签名不符、签名密钥缺失、或旧版无签名
    （未显式 allow_unsigned_legacy）一律 ok=False。不给 root
    只验哈希，signature_verified=None 表示签名未核验，调用方
    不得据此宣称来源可信。加密包须给 passphrase，错误口令
    在 MAC 阶段拒绝。
    """
    zip_path = Path(zip_path)
    issues: list[str] = []
    encrypted = is_encrypted_backup(zip_path)
    base = {"path": str(zip_path), "files": [], "encrypted": encrypted,
            "signed": False, "signature_verified": False,
            "key_id": None}
    if zip_path.is_symlink() or not zip_path.is_file():
        return {**base, "ok": False,
                "issues": ["备份文件不存在或为符号链接"]}
    plain_path = zip_path
    tmp_dir = None
    if encrypted:
        if passphrase is None:
            return {**base, "ok": False,
                    "issues": ["加密备份需要口令才能校验"]}
        tmp_dir = Path(tempfile.mkdtemp(prefix=".xg-backup-verify-"))
        plain_path = tmp_dir / "backup.zip"
        try:
            _decrypt_file(zip_path, plain_path, passphrase)
        except BackupError as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {**base, "ok": False, "issues": [str(exc)]}
    try:
        with zipfile.ZipFile(plain_path) as archive:
            # Caps first: testzip/read must never inflate a zip bomb.
            manifest = _read_manifest(archive)
            bad = archive.testzip()
            if bad:
                issues.append(f"zip CRC 损坏：{_safe_echo(bad)}")
            for entry in manifest["files"]:
                # Stream-hash: a tampered (larger) entry is reported
                # as size/sha mismatch without loading it whole; the
                # archive caps already bound total inflated bytes.
                digest = hashlib.sha256()
                size = 0
                with archive.open(entry["arcname"]) as handle:
                    while True:
                        chunk = handle.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_BACKUP_TOTAL_BYTES:
                            raise BackupError(
                                "备份条目解压字节超上限："
                                f"{entry['arcname']}")
                        digest.update(chunk)
                if size != entry["size_bytes"]:
                    issues.append(
                        f"{_safe_echo(entry['arcname'])} 大小不匹配")
                if digest.hexdigest() != entry["sha256"]:
                    issues.append(
                        f"{_safe_echo(entry['arcname'])} sha256 不匹配")
    except (zipfile.BadZipFile, BackupError, OSError,
            RuntimeError, zlib.error, EOFError) as exc:
        # 篡改压缩流可抛 zlib.error（非 OSError）：一律
        # fail-closed 报 ok=False，不把异常抛给调用方。
        return {**base, "ok": False,
                "issues": [f"备份损坏/篡改，拒绝：{exc}"]}
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    key = None
    if root is not None:
        try:
            key = _load_signing_key(Path(root))
        except BackupError as exc:
            issues.append(str(exc))
    state = _signature_state(manifest, key)
    if root is not None:
        if state.get("malformed"):
            issues.append("备份签名块畸形，拒绝")
        elif not state["signed"]:
            if not allow_unsigned_legacy:
                issues.append(
                    "备份无签名（旧版备份），拒绝；确认来源后显式"
                    " allow_unsigned_legacy 放行")
        elif key is None:
            issues.append(
                "本机签名密钥缺失，无法验签，拒绝；"
                "请恢复 data/.backup-signing-key.json")
        elif not state["signature_verified"]:
            issues.append("备份签名校验失败（被篡改或密钥不符），拒绝")
    computed_total = sum(e["size_bytes"] for e in manifest["files"])
    consistent = manifest.get("total_bytes", computed_total) \
        == computed_total
    warnings = [] if consistent else [
        "manifest total_bytes 与文件清单不一致"
        f"（清单 {manifest.get('total_bytes')}，"
        f"逐条合计 {computed_total}）"]
    return {**base, "ok": not issues,
            "manifest": manifest, "files": manifest["files"],
            "signed": state["signed"],
            "signature_verified": state["signature_verified"],
            "key_id": state["key_id"],
            "manifest_consistent": consistent,
            "warnings": warnings,
            "issues": issues}


def _extract_verified(zip_path: Path, target: Path, *,
                      root: Path | None = None,
                      passphrase: str | None = None,
                      allow_unsigned_legacy: bool = False) -> dict:
    """校验（含验签/解密）后安全解压到 target，返回清单。"""
    report = verify_backup(
        zip_path, root=root, passphrase=passphrase,
        allow_unsigned_legacy=allow_unsigned_legacy)
    if not report["ok"]:
        raise BackupError(
            "备份校验未通过，拒绝解压：" + "；".join(report["issues"]))
    if not report.get("manifest_consistent", True):
        raise BackupError(
            "备份清单 total_bytes 对账不一致，拒绝解压："
            + "；".join(report.get("warnings") or []))
    target = Path(target)
    plain_path = Path(zip_path)
    tmp_dir = None
    if report["encrypted"]:
        tmp_dir = Path(tempfile.mkdtemp(prefix=".xg-backup-extract-"))
        plain_path = tmp_dir / "backup.zip"
        _decrypt_file(Path(zip_path), plain_path, passphrase)
    try:
        return _extract_zip_entries(plain_path, target, report)
    except (zlib.error, EOFError, zipfile.BadZipFile) as exc:
        raise BackupError(
            f"备份压缩流损坏/篡改，拒绝解压：{exc}") from exc
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _extract_zip_entries(zip_path: Path, target: Path,
                         report: dict) -> dict:
    """逐条流式解压（R4 M6）：边写同目录 tmp 边算 sha256，
    与 manifest 比对一致才改名落盘；不符中止且不留目标文件，
    整条目不入内存。manifest 取自已验签/校验的 report，
    解压时包被换也会被哈希比对拦下。"""
    with zipfile.ZipFile(zip_path) as archive:
        for entry in report["manifest"]["files"]:
            _validate_arcname(entry["arcname"], entry["kind"])
            parts = PurePosixPath(entry["arcname"]).parts
            _check_parent_chain(target, parts[:-1])
            dest = target.joinpath(*parts)
            if _is_link_or_junction(dest):
                raise BackupError(
                    "解压目标是符号链接/junction，拒绝："
                    f"{_safe_echo(entry['arcname'])}")
            if dest.exists():
                raise BackupError(
                    f"解压目标已存在，拒绝覆盖："
                    f"{_safe_echo(entry['arcname'])}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            _check_parent_chain(target, parts[:-1])
            fd, tmp = _open_excl_tmp(dest, "extract")
            try:
                digest = hashlib.sha256()
                size = 0
                with archive.open(entry["arcname"]) as src, \
                        os.fdopen(fd, "wb") as dst:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > entry["size_bytes"]:
                            raise BackupError(
                                "备份条目大小与清单不一致，中止解压："
                                f"{_safe_echo(entry['arcname'])}")
                        digest.update(chunk)
                        dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                if size != entry["size_bytes"] \
                        or digest.hexdigest() != entry["sha256"]:
                    raise BackupError(
                        "备份条目 sha256 与清单不一致，中止解压"
                        f"（未落盘）：{_safe_echo(entry['arcname'])}")
                if _is_link_or_junction(dest) or dest.exists():
                    raise BackupError(
                        "解压目标在解压期间出现，拒绝覆盖："
                        f"{_safe_echo(entry['arcname'])}")
                os.replace(tmp, dest)
            finally:
                if tmp.exists():
                    tmp.unlink()
    return report["manifest"]


def _check_extracted(target: Path, manifest: dict) -> dict:
    """对解压结果逐库 integrity + 审计链 + JSON 解析校验。"""
    from .observability import verify_audit_chains
    integrity = []
    json_ok = []
    issues: list[str] = []
    for entry in manifest["files"]:
        path = target.joinpath(*PurePosixPath(entry["arcname"]).parts)
        if entry["kind"] == "sqlite":
            try:
                _sqlite_integrity(path)
                integrity.append({"arcname": entry["arcname"],
                                  "integrity": "ok"})
            except BackupError as exc:
                issues.append(str(exc))
        else:
            try:
                json.loads(path.read_text(encoding="utf-8"))
                json_ok.append(entry["arcname"])
            except (OSError, UnicodeDecodeError,
                    json.JSONDecodeError, RecursionError) as exc:
                issues.append(
                    f"{entry['arcname']} JSON 解析失败 "
                    f"{type(exc).__name__}")
    chains = verify_audit_chains(target / "data")
    for chain in chains:
        if not chain["ok"]:
            issues.append(
                f"审计链 {chain['table']} 校验失败："
                + "；".join(chain["issues"]))
    return {"integrity": integrity, "json_files": json_ok,
            "audit_chains": chains, "issues": issues}


def restore_drill(zip_path: Path,
                  target_dir: Path | None = None, *,
                  root: Path | None = None,
                  passphrase: str | None = None,
                  allow_unsigned_legacy: bool = False) -> dict:
    """恢复演练：解压到全新目录并全量校验，绝不触碰现网。

    给 root 时强制验签（CLI 恒给）；加密包须给 passphrase。
    """
    if target_dir is None:
        target = Path(tempfile.mkdtemp(prefix="xg-restore-drill-"))
        # mkdtemp 已建目录；演练要求空目录即可
    else:
        target = Path(target_dir)
        if _is_link_or_junction(target):
            raise BackupError("演练目录不能是符号链接/junction")
        if target.exists() and any(target.iterdir()):
            raise BackupError("演练目录必须不存在或为空目录")
        target.mkdir(parents=True, exist_ok=True)
    manifest = _extract_verified(
        Path(zip_path), target, root=root, passphrase=passphrase,
        allow_unsigned_legacy=allow_unsigned_legacy)
    checks = _check_extracted(target, manifest)
    state = _signature_state(
        manifest,
        _load_signing_key(Path(root)) if root is not None else None)
    return {"ok": not checks["issues"], "drill_dir": str(target),
            "manifest": manifest, "signed": state["signed"],
            "signature_verified": state["signature_verified"],
            "encrypted": is_encrypted_backup(Path(zip_path)),
            **checks}


def _is_sensitive_arcname(arc: str) -> bool:
    """恢复预览敏感文件口径（R4 M10 补齐）：配置/技能/插件/
    流水线、全部 sqlite、data/tasks.json、data/*_state.json、
    data/paper_trading/ 下文件。"""
    if arc.startswith(("config/", "skills/", "plugins/",
                       "pipelines/", "data/paper_trading/")):
        return True
    if arc.endswith(".sqlite3") or arc == "data/tasks.json":
        return True
    return arc.startswith("data/") and "/" not in arc[5:] \
        and arc.endswith("_state.json")


def plan_restore(zip_path: Path, root: Path, *,
                 passphrase: str | None = None,
                 allow_unsigned_legacy: bool = False) -> dict:
    """Preview a restore: classify overwrite/new/unchanged and
    flag sensitive files; returns manifest digest for confirmation.
    Signature is verified against the local key first (forged
    manifest hashes fail); preview + digest confirmation remains
    the informed-consent gate on top."""
    root = Path(root)
    verify = verify_backup(
        Path(zip_path), root=root, passphrase=passphrase,
        allow_unsigned_legacy=allow_unsigned_legacy)
    if not verify["ok"]:
        raise BackupError(
            "备份校验未通过：" + "；".join(verify["issues"]))
    if not verify.get("manifest_consistent", True):
        raise BackupError(
            "备份清单 total_bytes 对账不一致，拒绝恢复预览："
            + "；".join(verify.get("warnings") or []))
    manifest = verify["manifest"]
    digest = _sha256_bytes(json.dumps(
        manifest, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    overwrite, new, unchanged, sensitive = [], [], [], []
    for entry in manifest["files"]:
        arc = entry["arcname"]
        dest = root.joinpath(*PurePosixPath(arc).parts)
        if _is_sensitive_arcname(arc):
            sensitive.append(arc)
        if not dest.is_file():
            new.append(arc)
        elif _sha256_file(dest) == entry["sha256"]:
            unchanged.append(arc)
        else:
            overwrite.append(arc)
    return {"manifest_digest": digest,
            "confirm_code": digest[:12],
            "overwrite": overwrite, "new": new,
            "unchanged": unchanged, "sensitive": sensitive,
            "signed": verify["signed"],
            "signature_verified": verify["signature_verified"],
            "encrypted": verify["encrypted"],
            "file_count": manifest.get(
                "file_count", len(manifest["files"]))}


def restore_backup(zip_path: Path, root: Path, *,
                   force: bool = False,
                   confirm_digest: str | None = None,
                   backup_dir: Path | None = None,
                   keep: int = DEFAULT_KEEP,
                   passphrase: str | None = None,
                   allow_unsigned_legacy: bool = False) -> dict:
    """真实恢复：须 force=True，强制验签（旧无签名包须显式
    allow_unsigned_legacy），先自动备份当前（轮转排除正在恢复
    的源包，R4 M5），加密包须给 passphrase，错误口令在覆盖前
    拒绝。

    原子性（R4 M7）：全部文件先在目标同目录 staging 为临时名
    并校验 sha256、同时留现网回滚副本，全部准备成功才批量
    os.replace；sqlite 侧车在对应 replace 成功后才删。任一
    replace 失败则尽量回滚已覆盖文件，异常报告已覆盖清单与
    回滚结果；准备阶段失败不覆盖任何现网文件。
    """
    if not force:
        raise BackupError(
            "真实恢复须显式 force=True（CLI --force）；"
            "先做恢复演练 drill 确认备份可用")
    root = Path(root)
    if not root.is_dir():
        raise BackupError("平台根目录不存在")
    verify = verify_backup(
        Path(zip_path), root=root, passphrase=passphrase,
        allow_unsigned_legacy=allow_unsigned_legacy)
    if not verify["ok"]:
        raise BackupError(
            "备份校验未通过，拒绝恢复：" + "；".join(verify["issues"]))
    if not verify.get("manifest_consistent", True):
        raise BackupError(
            "备份清单 total_bytes 对账不一致，拒绝真实恢复："
            + "；".join(verify.get("warnings") or []))
    if not verify["manifest"]["files"]:
        raise BackupError("备份清单为空，拒绝真实恢复")
    if confirm_digest is not None:
        plan = plan_restore(
            Path(zip_path), root, passphrase=passphrase,
            allow_unsigned_legacy=allow_unsigned_legacy)
        if confirm_digest not in (plan["manifest_digest"],
                                  plan["confirm_code"]):
            raise BackupError(
                "恢复确认码与备份清单不一致（预览后包可能已被换），"
                "拒绝恢复；请重新 plan 后确认")
    pre = create_backup(
        root, backup_dir, keep=keep,
        exclude_from_rotation=Path(zip_path))
    staging = Path(tempfile.mkdtemp(prefix=".xg-restore-", dir=root))
    prepared: list[dict] = []
    try:
        manifest = _extract_verified(
            Path(zip_path), staging, root=root,
            passphrase=passphrase,
            allow_unsigned_legacy=allow_unsigned_legacy)
        checks = _check_extracted(staging, manifest)
        if checks["issues"]:
            raise BackupError(
                "恢复前校验未通过，拒绝覆盖现网："
                + "；".join(checks["issues"]))
        # ---- 准备阶段：同盘 staging + 校验 + 回滚副本，零覆盖
        try:
            for entry in manifest["files"]:
                parts = PurePosixPath(entry["arcname"]).parts
                source = staging.joinpath(*parts)
                dest = root.joinpath(*parts)
                _check_parent_chain(root, parts[:-1])
                if _is_link_or_junction(dest):
                    raise BackupError(
                        "恢复目标是符号链接/junction，拒绝："
                        f"{_safe_echo(entry['arcname'])}")
                if dest.exists() and not dest.is_file():
                    raise BackupError(
                        "恢复目标不是普通文件，拒绝："
                        f"{_safe_echo(entry['arcname'])}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                _check_parent_chain(root, parts[:-1])
                if entry["kind"] == "sqlite":
                    for suffix in _SIDECAR_SUFFIXES:
                        sidecar = dest.with_name(dest.name + suffix)
                        if _is_link_or_junction(sidecar):
                            raise BackupError(
                                "恢复目标侧车是符号链接/junction，"
                                f"拒绝：{_safe_echo(sidecar.name)}")
                token = uuid.uuid4().hex
                tmp = dest.with_name(f".{dest.name}.restore-{token}")
                _copy_file_nofollow(source, tmp)
                if _sha256_file(tmp) != entry["sha256"]:
                    tmp.unlink(missing_ok=True)
                    raise BackupError(
                        "恢复 staging 哈希不一致，拒绝覆盖："
                        f"{_safe_echo(entry['arcname'])}")
                rollback = None
                if dest.is_file():
                    rollback = dest.with_name(
                        f".{dest.name}.rollback-{token}")
                    _copy_file_nofollow(dest, rollback)
                prepared.append({
                    "entry": entry, "dest": dest, "tmp": tmp,
                    "rollback": rollback,
                    "existed": dest.is_file()})
        except Exception as exc:
            for item in prepared:
                item["tmp"].unlink(missing_ok=True)
                if item["rollback"] is not None:
                    item["rollback"].unlink(missing_ok=True)
            if isinstance(exc, BackupError):
                raise BackupError(
                    f"恢复准备阶段失败，未覆盖任何现网文件：{exc}"
                ) from exc
            raise BackupError(
                "恢复准备阶段失败，未覆盖任何现网文件："
                f"{type(exc).__name__}") from exc
        # ---- 替换阶段：批量 replace，侧车后删，失败回滚
        replaced: list[dict] = []
        sidecars_removed: list[str] = []
        warnings: list[str] = []
        try:
            for item in prepared:
                entry, dest = item["entry"], item["dest"]
                parts = PurePosixPath(entry["arcname"]).parts
                _check_parent_chain(root, parts[:-1])
                if _is_link_or_junction(dest):
                    raise BackupError(
                        "恢复目标变为符号链接/junction，中止："
                        f"{_safe_echo(entry['arcname'])}")
                os.replace(item["tmp"], dest)
                replaced.append(item)
                if entry["kind"] == "sqlite":
                    for suffix in _SIDECAR_SUFFIXES:
                        sidecar = dest.with_name(dest.name + suffix)
                        if _is_link_or_junction(sidecar):
                            warnings.append(
                                "侧车是链接，未删除："
                                f"{_safe_echo(sidecar.name)}")
                        elif sidecar.is_file():
                            try:
                                sidecar.unlink()
                                sidecars_removed.append(sidecar.name)
                            except OSError as exc:
                                warnings.append(
                                    f"侧车删除失败 {sidecar.name}："
                                    f"{type(exc).__name__}")
        except Exception as exc:
            rollback_failed = []
            for item in reversed(replaced):
                try:
                    if item["rollback"] is not None:
                        os.replace(item["rollback"], item["dest"])
                    elif not item["existed"]:
                        item["dest"].unlink(missing_ok=True)
                except OSError:
                    rollback_failed.append(item["entry"]["arcname"])
            for item in prepared:
                item["tmp"].unlink(missing_ok=True)
                if item["rollback"] is not None:
                    item["rollback"].unlink(missing_ok=True)
            overwritten = [i["entry"]["arcname"] for i in replaced]
            raise BackupError(
                "真实恢复中途失败："
                f"{type(exc).__name__} {exc}；已覆盖清单："
                f"{overwritten}；回滚"
                + (f"失败 {rollback_failed}，请用恢复前备份 "
                   f"{pre['path']} 手工恢复"
                   if rollback_failed else "完成")
            ) from exc
        for item in prepared:
            if item["rollback"] is not None:
                item["rollback"].unlink(missing_ok=True)
        restored = [i["entry"]["arcname"] for i in replaced]
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {"ok": True, "restored": restored,
            "pre_restore_backup": pre["path"],
            "sidecars_removed": sidecars_removed,
            "warnings": warnings,
            "manifest": manifest}


# ------------------------------------------------------------ 数据清理
_AUDIT_TABLES = {
    "tool_audit": "tool_audit.sqlite3",
    "coordination_audit": "coordination_audit.sqlite3",
    "write_audit": "approvals.sqlite3",
}
_TEMP_PATTERNS = ("*.tmp", "*.temp", "*.bak", "*~")


def _db_rows(db_path: Path, query: str, params: tuple = ()) -> list:
    if not db_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(
                Path(db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(query, params).fetchall()
    except sqlite3.Error:
        return []


def _table_exists(db_path: Path, table: str) -> bool:
    rows = _db_rows(
        db_path,
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,))
    return bool(rows)


def plan_cleanup(root: Path, *, now: datetime | None = None,
                 audit_retention_days: int = 180,
                 alert_retention_days: int = 90,
                 temp_retention_days: int = 7) -> dict:
    """清理计划（只读统计）：过期记忆/旧审计/旧告警/临时文件。"""
    for name, days in (
            ("audit_retention_days", audit_retention_days),
            ("alert_retention_days", alert_retention_days),
            ("temp_retention_days", temp_retention_days)):
        if type(days) is not int or not 0 <= days <= 36_500:
            raise BackupError(
                f"{name} 须为 0..36500 的整数天数（负保留期拒绝）")
    root = Path(root)
    data_dir = root / "data"
    moment = now or _now()
    audit_cutoff = (moment - timedelta(
        days=audit_retention_days)).isoformat()
    alert_cutoff = (moment - timedelta(
        days=alert_retention_days)).isoformat()
    temp_cutoff = (moment - timedelta(
        days=temp_retention_days)).timestamp()

    expired = 0
    memory_db = data_dir / "agent_memory.sqlite3"
    if _table_exists(memory_db, "agent_memories"):
        rows = _db_rows(
            memory_db,
            "SELECT COUNT(*) AS n FROM agent_memories "
            "WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (moment.isoformat(),))
        expired = int(rows[0]["n"]) if rows else 0

    audit_old: dict[str, int] = {}
    for table, filename in _AUDIT_TABLES.items():
        db_path = data_dir / filename
        if _table_exists(db_path, table):
            rows = _db_rows(
                db_path,
                f"SELECT COUNT(*) AS n FROM {table} WHERE at < ?",
                (audit_cutoff,))
            audit_old[table] = int(rows[0]["n"]) if rows else 0

    old_alerts = 0
    state_db = data_dir / "agent_state.sqlite3"
    if _table_exists(state_db, "platform_alerts"):
        rows = _db_rows(
            state_db,
            "SELECT COUNT(*) AS n FROM platform_alerts "
            "WHERE acknowledged=1 AND ack_at IS NOT NULL AND ack_at < ?",
            (alert_cutoff,))
        old_alerts = int(rows[0]["n"]) if rows else 0

    temp_files: list[dict] = []
    if data_dir.is_dir():
        seen: set[Path] = set()
        for pattern in _TEMP_PATTERNS:
            for path in data_dir.rglob(pattern):
                if path in seen or path.is_symlink() \
                        or not path.is_file():
                    continue
                if "backups" in path.relative_to(data_dir).parts:
                    continue
                seen.add(path)
                stat = path.stat()
                if stat.st_mtime < temp_cutoff:
                    temp_files.append({
                        "path": str(path.relative_to(root)),
                        "size_bytes": stat.st_size})
        # 孤儿 SQLite 侧车：主库已不存在才算临时垃圾
        for suffix in _SIDECAR_SUFFIXES:
            for path in data_dir.glob(f"*.sqlite3{suffix}"):
                main = data_dir / path.name[: -len(suffix)]
                if not main.exists() and path.is_file() \
                        and not path.is_symlink():
                    temp_files.append({
                        "path": str(path.relative_to(root)),
                        "size_bytes": path.stat().st_size})

    return {
        "generated_at": moment.isoformat(),
        "policy": {
            "audit_retention_days": audit_retention_days,
            "alert_retention_days": alert_retention_days,
            "temp_retention_days": temp_retention_days},
        "expired_memories": expired,
        "audit_rows_to_archive": audit_old,
        "acknowledged_alerts_to_delete": old_alerts,
        "temp_files": temp_files,
        "temp_bytes": sum(f["size_bytes"] for f in temp_files),
    }


def apply_cleanup(root: Path, *, dry_run: bool = True,
                  now: datetime | None = None,
                  audit_retention_days: int = 180,
                  alert_retention_days: int = 90,
                  temp_retention_days: int = 7) -> dict:
    """执行清理；dry_run=True（默认）只出计划、零改动。

    旧审计只导出归档 JSONL（data/archive/）不删行，保哈希链。
    """
    root = Path(root)
    plan = plan_cleanup(
        root, now=now, audit_retention_days=audit_retention_days,
        alert_retention_days=alert_retention_days,
        temp_retention_days=temp_retention_days)
    result = {"dry_run": dry_run, "plan": plan, "applied": {}}
    if dry_run:
        return result
    data_dir = root / "data"
    moment = now or _now()
    applied: dict = {}

    memory_db = data_dir / "agent_memory.sqlite3"
    if plan["expired_memories"] and _table_exists(
            memory_db, "agent_memories"):
        with closing(sqlite3.connect(memory_db, timeout=10)) as db:
            cursor = db.execute(
                "DELETE FROM agent_memories WHERE expires_at IS NOT NULL "
                "AND expires_at <= ?", (moment.isoformat(),))
            db.commit()
            applied["expired_memories_deleted"] = cursor.rowcount

    total_audit = sum(plan["audit_rows_to_archive"].values())
    if total_audit:
        archive_dir = data_dir / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        stamp = moment.strftime("%Y%m%d-%H%M%S")
        archive_path = archive_dir / f"audit-archive-{stamp}.jsonl"
        cutoff = (moment - timedelta(
            days=audit_retention_days)).isoformat()
        written = 0
        with archive_path.open("x", encoding="utf-8") as handle:
            for table, filename in _AUDIT_TABLES.items():
                db_path = data_dir / filename
                if not _table_exists(db_path, table):
                    continue
                for row in _db_rows(
                        db_path,
                        f"SELECT * FROM {table} WHERE at < ? "
                        "ORDER BY at", (cutoff,)):
                    record = {"table": table, **dict(row)}
                    handle.write(json.dumps(
                        record, ensure_ascii=False, default=str) + "\n")
                    written += 1
        applied["audit_archive"] = {
            "path": str(archive_path.relative_to(root)),
            "rows": written,
            "sha256": _sha256_file(archive_path),
            "note": "审计行仅归档导出不删除，保哈希链完整"}

    state_db = data_dir / "agent_state.sqlite3"
    if plan["acknowledged_alerts_to_delete"] and _table_exists(
            state_db, "platform_alerts"):
        cutoff = (moment - timedelta(
            days=alert_retention_days)).isoformat()
        with closing(sqlite3.connect(state_db, timeout=10)) as db:
            cursor = db.execute(
                "DELETE FROM platform_alerts WHERE acknowledged=1 "
                "AND ack_at IS NOT NULL AND ack_at < ?", (cutoff,))
            db.commit()
            applied["acknowledged_alerts_deleted"] = cursor.rowcount

    removed_files = []
    for item in plan["temp_files"]:
        path = root / item["path"]
        # 复核仍在 data/ 内、非链接、仍是计划内文件
        try:
            path.resolve().relative_to(data_dir.resolve())
        except (ValueError, OSError):
            continue
        if path.is_file() and not path.is_symlink():
            path.unlink()
            removed_files.append(item["path"])
    applied["temp_files_removed"] = removed_files
    result["applied"] = applied
    return result


def collect_backups(data_dir: Path) -> dict:
    """仪表盘用：备份清单摘要，缺失/损坏降级。"""
    folder = Path(data_dir) / "backups"
    items = []
    try:
        for path in list_backups(folder):
            stat = path.stat()
            items.append({
                "name": _safe_echo(path.name),
                "size_bytes": stat.st_size,
                # 魔数判定，不信扩展名（R4）。
                "encrypted": is_encrypted_backup(path),
                "modified": datetime.fromtimestamp(
                    stat.st_mtime).astimezone().strftime(
                        "%Y-%m-%d %H:%M:%S")})
    except OSError as exc:
        return {"backups": [], "error": type(exc).__name__}
    items.reverse()
    return {"backups": items[:20], "total": len(items),
            "latest": items[0]["name"] if items else None}
