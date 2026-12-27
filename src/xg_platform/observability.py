"""智能体可观测性：健康检查、审计哈希链、统一告警中心。

零成本、离线、只读自检（告警落本地 SQLite）。不启动 Listener/SCM，
不发网络请求，不读凭据值。

审计哈希链：tool_audit / coordination_audit / write_audit /
console_audit / federation_audit 每行带
chain_seq（连续序号）、prev_hash（前条 row_hash）、row_hash
（sha256(prev_hash + seq + 不可变字段规范 JSON)）。校验可发现
篡改、中间删除、插入与重排。历史行只在链列新建（首次迁移）
时按 rowid 顺序一次性回填建链；链列已存在时出现的 NULL 哈希
行不回填（防插入后洗白），校验报 issue 且拒绝继续追加。
尾部删除/整链重算对无锚点链不可检出：仅 federation_audit 有
DB 外 HMAC 检查点锚点（链头 rows/head_seq/head_hash，密钥与
检查点均为独立文件），其尾删/删库/重算可检出；其余链不宣称
尾删可检出。
tool_audit 的 status/finished_at/output_chars 为完成时更新字段，
不纳入哈希（纳入不可变字段：audit_id/at/agent/tool/capability/
arguments_digest）；其余表全字段纳入。

覆盖范围口径（R8 M7）：哈希链仅覆盖上述五张审计表
（tool_audit / coordination_audit / write_audit /
console_audit / federation_audit）。goal_audit、rule_audit、
intake_audit 等业务审计表不在链内，其行篡改/删除不由哈希链
检出，不得宣称「全部审计防篡改」。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GENESIS_HASH = "0" * 64

# table -> (db filename, hash fields)
AUDIT_CHAINS = {
    "tool_audit": ("tool_audit.sqlite3",
                   ("audit_id", "at", "agent_id", "tool_id",
                    "capability", "arguments_digest")),
    "coordination_audit": ("coordination_audit.sqlite3",
                           ("at", "event", "from_role", "to_role",
                            "envelope_id", "detail")),
    "write_audit": ("approvals.sqlite3",
                    ("audit_id", "at", "request_id", "event",
                     "actor", "detail")),
    "console_audit": ("console_audit.sqlite3",
                      ("audit_id", "at", "kind", "endpoint",
                       "status", "detail")),
    # 联邦委托/共享决策留痕（v0.5）：detail 只存脱敏预览+摘要，
    # 任务原文/记忆内容/密钥永不入链。
    "federation_audit": ("federation_audit.sqlite3",
                         ("audit_id", "at", "event", "peer_instance",
                          "decision", "detail_preview",
                          "detail_digest")),
}

SEVERITIES = ("info", "warning", "critical")

# 审计链覆盖范围明示（R8 M7）：仅 AUDIT_CHAINS 五表入链；
# goal/rule/intake 等业务审计表不在链内。文案口径，不改
# 哈希字段（改字段会破既有链）。
AUDIT_CHAIN_COVERAGE_NOTE = (
    "审计哈希链仅覆盖 tool_audit/coordination_audit/write_audit/"
    "console_audit/federation_audit 五表；goal_audit、rule_audit、"
    "intake_audit 等业务审计表不在链内，其篡改/删除不由哈希链检出")

# 回显清洗：ANSI 转义、控制字符、零宽/bidi 字符。告警与健康
# 详情会进控制台/日志/播报，原文中的双向控制符可视觉伪造
# 内容、零宽字符可藏匿文本（R8 M7）。
_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|"
    r"[@-Z\\-_])")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069"
    "\u061c\u180e\ufeff\u00ad]")


def _clean_text(text: object) -> str:
    """剥 ANSI/控制/零宽/bidi 字符（保留制表符）；非字符串转 str。"""
    cleaned = text if isinstance(text, str) else str(text)
    cleaned = _ANSI_RE.sub("", cleaned)
    cleaned = _CONTROL_RE.sub("", cleaned)
    return _INVISIBLE_RE.sub("", cleaned)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row_hash(prev_hash: str, seq: int, payload: dict) -> str:
    raw = json.dumps(
        {"prev": prev_hash, "seq": seq, "fields": payload},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ------------------------------------------------------------ 哈希链
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _check_ident(name: str) -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"非法表/列名 {name!r}")
    return name


def readonly_uri(path: str | Path) -> str:
    """只读 SQLite URI：Path.as_uri 正确转义特殊字符（# ? 空格等）。"""
    return Path(path).expanduser().resolve().as_uri() + "?mode=ro"


def ensure_chain_columns(db: sqlite3.Connection, table: str,
                         hash_fields: tuple[str, ...]) -> bool:
    """加链列；仅链列新建时一次性回填历史行（幂等）。

    链列已全部存在时 NULL 哈希行不回填——那是迁移后插入的
    未入链行，回填等于洗白；verify_chain 报 issue，chain_values
    拒绝追加。调用方负责事务/提交。返回是否发生迁移回填。
    """
    _check_ident(table)
    for field_name in hash_fields:
        _check_ident(field_name)
    columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if not columns:
        return False
    newly_added = False
    for name, kind in (("chain_seq", "INTEGER"),
                       ("prev_hash", "TEXT"), ("row_hash", "TEXT")):
        if name not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            newly_added = True
    # chain_seq 唯一索引：存量重复时建索引失败不崩溃（verify 报
    # 序号问题、chain_values 拒绝追加），修复重复后下次 ensure
    # 自动补建。NULL 不受唯一约束，NULL 行由校验口径处理。
    try:
        db.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS "
            f"idx_{table}_chain_seq_unique ON {table}(chain_seq)")
    except sqlite3.Error:
        pass
    # NULL 行部分索引：正常链上恒为空，chain_values 的洗白
    # 检查走此索引点查而非全表 SUM 扫描（R2）。
    try:
        db.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table}_chain_null "
            f"ON {table}(chain_seq) WHERE chain_seq IS NULL "
            "OR prev_hash IS NULL OR row_hash IS NULL")
    except sqlite3.Error:
        pass
    if not newly_added:
        return False
    rows = db.execute(
        f"SELECT rowid, {', '.join(hash_fields)} FROM {table} "
        "WHERE row_hash IS NULL ORDER BY rowid").fetchall()
    if not rows:
        return True
    last = db.execute(
        f"SELECT chain_seq, row_hash FROM {table} "
        "WHERE row_hash IS NOT NULL ORDER BY chain_seq DESC LIMIT 1"
    ).fetchone()
    seq = int(last[0]) if last and type(last[0]) is int else 0
    prev = str(last[1]) if last and isinstance(last[1], str) \
        else GENESIS_HASH
    for row in rows:
        seq += 1
        payload = {f: row[i + 1] for i, f in enumerate(hash_fields)}
        digest = _row_hash(prev, seq, payload)
        db.execute(
            f"UPDATE {table} SET chain_seq=?, prev_hash=?, row_hash=? "
            "WHERE rowid=?", (seq, prev, digest, row[0]))
        prev = digest
    return True


def chain_values(db: sqlite3.Connection, table: str,
                 payload: dict) -> tuple[int, str, str]:
    """为新行计算 (chain_seq, prev_hash, row_hash)。须在写事务内调用。

    发现 NULL 哈希行/序号断裂/坏类型一律拒绝追加（fail-closed），
    不在被篡改或未入链行之后继续建链洗白。
    """
    _check_ident(table)
    # R2：拆分聚合使查询走索引——NULL 检查走部分索引
    # idx_<table>_chain_null（旧库无此索引时退化为扫描，
    # 口径不变），MIN/MAX 走 chain_seq 唯一索引两端，
    # COUNT(*) 走最小索引。语义与原单查询完全一致。
    null_rows = int(db.execute(
        f"SELECT COUNT(*) FROM {table} WHERE chain_seq IS NULL "
        "OR prev_hash IS NULL OR row_hash IS NULL").fetchone()[0])
    if null_rows:
        raise ValueError(
            f"{table} 存在 {null_rows} 行 NULL 哈希未入链行，"
            "拒绝追加（疑似插入洗白）")
    count, distinct_count = db.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT chain_seq) "
        f"FROM {table}").fetchone()
    count, distinct_count = int(count), int(distinct_count)
    if distinct_count != count:
        # 重复序号+缺口可骗过 min/max/count 三查（如 1,2,2,4）：
        # distinct 不等即拒绝追加，不在坏链后继续建链。
        raise ValueError(
            f"{table} chain_seq 重复/缺口（rows={count} "
            f"distinct={distinct_count}），拒绝追加")
    if count:
        low = db.execute(
            f"SELECT MIN(chain_seq) FROM {table}").fetchone()[0]
        high = db.execute(
            f"SELECT MAX(chain_seq) FROM {table}").fetchone()[0]
        if type(low) is not int or type(high) is not int \
                or low != 1 or high != count:
            raise ValueError(
                f"{table} chain_seq 不连续（rows={count} "
                f"min={low!r} max={high!r}），拒绝追加")
    last = db.execute(
        f"SELECT chain_seq, row_hash FROM {table} "
        "ORDER BY chain_seq DESC LIMIT 1").fetchone()
    if last is None:
        seq, prev = 1, GENESIS_HASH
    else:
        if type(last[0]) is not int or not isinstance(last[1], str) \
                or not _HASH_RE.match(last[1]):
            raise ValueError(f"{table} 链头类型损坏，拒绝追加")
        seq, prev = int(last[0]) + 1, str(last[1])
    return seq, prev, _row_hash(prev, seq, payload)


def verify_chain(db: sqlite3.Connection, table: str,
                 hash_fields: tuple[str, ...]) -> dict:
    """校验哈希链：序号连续、prev 链接、row_hash 重算一致。

    坏行类型（NULL/文本序号/非哈希字符串等）报 issue 不崩溃。
    无 DB 外锚点时尾部删除与整链重算不可检出（见模块 docstring，
    检查点锚点仅 federation_audit）。
    """
    _check_ident(table)
    for field_name in hash_fields:
        _check_ident(field_name)
    # 单只读事务包住列检查+COUNT+迭代：同一快照内校验，防并发
    # 追加/删除使 count 与迭代行集不一致（head 口径漂移）。
    # 已在事务内（如写路径复验）用 SAVEPOINT 嵌套，不打断外层。
    nested = db.in_transaction
    db.execute("SAVEPOINT verify_chain_sp" if nested else "BEGIN")
    try:
        return _verify_chain_snapshot(db, table, hash_fields)
    finally:
        if nested:
            db.execute("RELEASE verify_chain_sp")
        else:
            db.execute("ROLLBACK")


def _verify_chain_snapshot(db: sqlite3.Connection, table: str,
                           hash_fields: tuple[str, ...]) -> dict:
    columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if not columns:
        return {"table": table, "available": False, "ok": True,
                "rows": 0, "issues": [], "head_seq": 0,
                "head_hash": GENESIS_HASH, "truncated": False}
    if not {"chain_seq", "prev_hash", "row_hash"} <= columns:
        count = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return {"table": table, "available": True, "ok": count == 0,
                "rows": count,
                "issues": ["哈希链列缺失（旧库未迁移）"] if count else [],
                "head_seq": 0, "head_hash": GENESIS_HASH,
                "truncated": False}
    # R2：流式迭代代替 fetchall，长链校验内存 O(1)；
    # 总行数走 COUNT(*)（最小索引），issues 达上限提前停
    # 时 rows 口径与原实现一致，head 标注 truncated（部分链头，
    # 不得当作完整链头与检查点比对口径误读）。
    total_rows = int(db.execute(
        f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    cursor = db.execute(
        f"SELECT chain_seq, prev_hash, row_hash, "
        f"{', '.join(hash_fields)} FROM {table} "
        "ORDER BY chain_seq")
    issues: list[str] = []
    prev = GENESIS_HASH
    head_seq, head_hash = 0, GENESIS_HASH
    scanned = 0
    for index, row in enumerate(cursor, start=1):
        scanned = index
        seq, prev_hash, row_hash = row[0], row[1], row[2]
        if seq is None or prev_hash is None or row_hash is None:
            issues.append(
                f"第 {index} 行哈希链字段为 NULL（未入链行，"
                "疑似插入洗白）")
        if type(seq) is not int:
            issues.append(f"序号类型损坏：期望整数 {index} "
                          f"实际 {type(seq).__name__} {seq!r}")
        elif seq != index:
            issues.append(f"序号不连续：期望 {index} 实际 {seq}")
        if not isinstance(prev_hash, str) \
                or not _HASH_RE.match(prev_hash or ""):
            issues.append(f"seq={seq!r} prev_hash 类型/格式损坏")
        elif prev_hash != prev:
            issues.append(f"seq={seq} prev_hash 链接断裂")
        payload = {f: row[i + 3] for i, f in enumerate(hash_fields)}
        if not isinstance(row_hash, str) \
                or not _HASH_RE.match(row_hash or ""):
            issues.append(f"seq={seq!r} row_hash 类型/格式损坏")
        elif type(seq) is int and isinstance(prev_hash, str) \
                and row_hash != _row_hash(prev_hash, seq, payload):
            issues.append(f"seq={seq} row_hash 不匹配（疑似篡改）")
        if isinstance(row_hash, str) and _HASH_RE.match(row_hash):
            prev = row_hash
            head_hash = row_hash
        if type(seq) is int:
            head_seq = seq
        if len(issues) >= 10:
            break
    cursor.close()
    truncated = scanned < total_rows
    if truncated:
        issues.append(
            f"校验提前停止（已扫 {scanned}/{total_rows} 行，"
            "head_seq/head_hash 为部分链头 truncated）")
    return {"table": table, "available": True, "ok": not issues,
            "rows": total_rows, "issues": issues,
            "head_seq": head_seq, "head_hash": head_hash,
            "truncated": truncated}


# ---------------------------------------------- 联邦链检查点锚点
# 检查点与密钥均在 DB 外独立文件：<stem>.checkpoint.json /
# <stem>.checkpoint.key（同目录）。HMAC-SHA256 签名覆盖
# rows/head_seq/head_hash；尾删、删库（检查点尚在）、整链重算
# 都会与检查点不一致而校验失败。密钥与检查点同时被删则锚点
# 失效（残余风险，须靠文件权限/备份策略）。
_CHECKPOINT_MAX_BYTES = 16 * 1024
_CHECKPOINT_KEYS = frozenset({
    "version", "table", "rows", "head_seq", "head_hash",
    "updated_at", "hmac"})


def checkpoint_paths(db_path: str | Path) -> tuple[Path, Path]:
    db_path = Path(db_path)
    stem = db_path.name
    for suffix in (".sqlite3", ".db"):
        if stem.endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    return (db_path.parent / f"{stem}.checkpoint.json",
            db_path.parent / f"{stem}.checkpoint.key")


def _checkpoint_key_valid(key: bytes) -> bool:
    """低熵密钥拒绝：长度/可打印文本/熵/重复/顺序模式。"""
    if not 32 <= len(key) <= 1024:
        return False
    if all(32 <= b <= 126 for b in key):
        return False
    counts = Counter(key)
    entropy = -sum((n / len(key)) * math.log2(n / len(key))
                   for n in counts.values())
    if len(counts) < 18 or entropy < 4.0 \
            or max(counts.values()) > max(4, len(key) // 8):
        return False
    for period in range(1, len(key) // 2 + 1):
        if all(key[i] == key[i % period] for i in range(len(key))):
            return False
    diffs = {(key[i + 1] - key[i]) % 256 for i in range(len(key) - 1)}
    return len(diffs) != 1


def _read_bounded_file(path: Path, max_bytes: int) -> bytes:
    """单次 fd 限长读：拒链接/非普通文件/超限（只读路径用）。"""
    if path.is_symlink():
        raise ValueError("链接文件拒绝")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("不是普通文件")
        if info.st_size > max_bytes:
            raise ValueError("文件过大")
        chunks, remaining = [], max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise ValueError("文件过大")
    return raw


def _load_checkpoint_key(key_path: Path) -> bytes:
    if key_path.is_symlink():
        raise ValueError("检查点密钥是链接，拒绝")
    raw = _read_bounded_file(key_path, 1024)
    if os.name == "posix":
        mode = key_path.stat().st_mode
        if mode & 0o077:
            raise ValueError("检查点密钥权限过宽（应为 0600）")
    if not _checkpoint_key_valid(raw):
        raise ValueError("检查点密钥低熵/损坏，拒绝")
    return raw


def _ensure_checkpoint_key(key_path: Path) -> bytes:
    """密钥不存在时 O_EXCL/0600 生成随机密钥；存在则校验加载。"""
    if key_path.is_symlink():
        raise ValueError("检查点密钥是链接，拒绝")
    if key_path.exists():
        return _load_checkpoint_key(key_path)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL \
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(key_path, flags, 0o600)
    except FileExistsError:
        return _load_checkpoint_key(key_path)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        view = memoryview(key)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.name == "posix":
        os.chmod(key_path, 0o600)
    return key


def _checkpoint_payload(table: str, rows: int, head_seq: int,
                        head_hash: str) -> dict:
    return {"version": 1, "table": table, "rows": rows,
            "head_seq": head_seq, "head_hash": head_hash,
            "updated_at": _now().isoformat(timespec="seconds")}


def _checkpoint_hmac(payload: dict, key: bytes) -> str:
    body = {k: v for k, v in payload.items() if k != "hmac"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False).encode("utf-8")
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


def write_audit_checkpoint(db_path: str | Path, *, table: str,
                           rows: int, head_seq: int,
                           head_hash: str) -> Path:
    """原子写检查点（临时文件 0600 + replace）；密钥按需生成。"""
    checkpoint_path, key_path = checkpoint_paths(db_path)
    if checkpoint_path.is_symlink():
        raise ValueError("检查点文件是链接，拒绝落盘")
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    key = _ensure_checkpoint_key(key_path)
    payload = _checkpoint_payload(table, rows, head_seq, head_hash)
    payload["hmac"] = _checkpoint_hmac(payload, key)
    data = json.dumps(payload, ensure_ascii=False,
                      indent=2).encode("utf-8")
    tmp = checkpoint_path.parent / (
        f".{checkpoint_path.name}.{secrets.token_hex(16)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL \
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        if checkpoint_path.is_symlink():
            raise ValueError("检查点文件是链接，拒绝落盘")
        os.replace(tmp, checkpoint_path)
        if os.name == "posix":
            os.chmod(checkpoint_path, 0o600)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            if tmp.exists() and not tmp.is_symlink():
                tmp.unlink()
        except OSError:
            pass
    return checkpoint_path


def checkpoint_issues(db_path: str | Path, *, table: str, rows: int,
                      head_seq: int, head_hash: str) -> list[str]:
    """只读比对检查点锚点；不创建任何文件。

    口径：有行无检查点报 issue（旧库迁移由下次 record 在校验
    链后建检查点）；检查点在而 DB 行数/链头不一致（尾删/删库/
    整链重算）报 issue；密钥在而检查点缺失同样报 issue（防删
    检查点+删库洗白）；两者皆无且无行视为未初始化，不报。
    """
    checkpoint_path, key_path = checkpoint_paths(db_path)
    checkpoint_exists = checkpoint_path.is_symlink() \
        or checkpoint_path.exists()
    key_exists = key_path.is_symlink() or key_path.exists()
    if not checkpoint_exists:
        if rows > 0:
            return ["审计链有行但无检查点锚点（旧库未迁移或"
                    "检查点被删）"]
        if key_exists:
            return ["检查点密钥存在但检查点文件缺失"
                    "（疑似删检查点/删库）"]
        return []
    if not key_exists:
        return ["检查点存在但密钥缺失，无法核验锚点"]
    try:
        key = _load_checkpoint_key(key_path)
        raw = _read_bounded_file(checkpoint_path,
                                 _CHECKPOINT_MAX_BYTES)
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        return [f"检查点不可读/损坏（{exc}）"]
    if not isinstance(payload, dict) \
            or set(payload.keys()) != set(_CHECKPOINT_KEYS) \
            or payload.get("version") != 1 \
            or payload.get("table") != table \
            or type(payload.get("rows")) is not int \
            or type(payload.get("head_seq")) is not int \
            or not isinstance(payload.get("head_hash"), str) \
            or not _HASH_RE.match(payload.get("head_hash") or "") \
            or not isinstance(payload.get("hmac"), str) \
            or not _HASH_RE.match(payload.get("hmac") or ""):
        return ["检查点格式不合法"]
    if not hmac.compare_digest(payload["hmac"],
                               _checkpoint_hmac(payload, key)):
        return ["检查点 HMAC 不匹配（疑似篡改检查点）"]
    issues = []
    if payload["rows"] != rows or payload["head_seq"] != head_seq \
            or payload["head_hash"] != head_hash:
        issues.append(
            "审计链与检查点锚点不一致"
            f"（检查点 rows={payload['rows']} "
            f"head_seq={payload['head_seq']}，实际 rows={rows} "
            f"head_seq={head_seq}；疑似尾删/删库/整链重算）")
    return issues


def verify_audit_chains(data_dir: Path) -> list[dict]:
    """只读校验全部审计链；federation 同步检查点锚点口径。

    其余链无锚点：中间删除/篡改/重排可检出，尾删/整链重算
    不可检出（不宣称）。federation 删库而检查点尚在时
    available=False 但 ok=False。
    覆盖范围仅 AUDIT_CHAINS 五表；goal_audit/rule_audit/
    intake_audit 不在链内（见 AUDIT_CHAIN_COVERAGE_NOTE，
    每条结果以 coverage_note 明示）。
    """
    results = []
    for table, (filename, fields) in AUDIT_CHAINS.items():
        path = Path(data_dir) / filename
        if not path.is_file():
            result = {"table": table, "available": False,
                      "ok": True, "rows": 0, "issues": [],
                      "database": filename, "head_seq": 0,
                      "head_hash": GENESIS_HASH}
            if table == "federation_audit":
                issues = checkpoint_issues(
                    path, table=table, rows=0, head_seq=0,
                    head_hash=GENESIS_HASH)
                # 密钥/检查点残留而 DB 缺失 = 删库口径，报失败；
                # 全无文件才是未初始化。
                result["issues"] = issues
                result["ok"] = not issues
            result["coverage_note"] = AUDIT_CHAIN_COVERAGE_NOTE
            results.append(result)
            continue
        try:
            with closing(sqlite3.connect(
                    readonly_uri(path), uri=True)) as db:
                result = verify_chain(db, table, fields)
        except sqlite3.Error as exc:
            result = {"table": table, "available": True, "ok": False,
                      "rows": 0, "issues": [f"读取失败 {type(exc).__name__}"],
                      "head_seq": 0, "head_hash": GENESIS_HASH}
        if table == "federation_audit":
            issues = checkpoint_issues(
                path, table=table, rows=result["rows"],
                head_seq=result.get("head_seq", 0),
                head_hash=result.get("head_hash", GENESIS_HASH))
            if issues:
                result["issues"] = list(result["issues"]) + issues
                result["ok"] = False
        result["database"] = filename
        result["coverage_note"] = AUDIT_CHAIN_COVERAGE_NOTE
        results.append(result)
    return results


# ------------------------------------------------------------ 告警中心
class AlertStore:
    """统一告警表（data/agent_state.sqlite3 / platform_alerts）。

    同 dedupe_key 未确认告警合并计数，不刷屏；确认后同 key 可再报。
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS platform_alerts (
                    alert_id TEXT PRIMARY KEY, at TEXT NOT NULL,
                    last_at TEXT NOT NULL, source TEXT NOT NULL,
                    severity TEXT NOT NULL, category TEXT NOT NULL,
                    message TEXT NOT NULL, dedupe_key TEXT NOT NULL,
                    occurrences INTEGER NOT NULL DEFAULT 1,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    ack_at TEXT)""")
            # R2 索引：未确认列表/计数按 last_at 倒序、去重合并
            # 按 (dedupe_key, acknowledged) 点查。
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_platform_alerts_unacked "
                "ON platform_alerts(acknowledged, last_at DESC)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_platform_alerts_dedupe "
                "ON platform_alerts(dedupe_key, acknowledged)")
            db.commit()

    def raise_alert(self, *, source: str, severity: str, category: str,
                    message: str, dedupe_key: str | None = None,
                    now: datetime | None = None) -> dict:
        if severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {SEVERITIES}")
        # 入库前清洗回显文本，防 bidi/零宽/ANSI 伪造（R8 M7）。
        source = _clean_text(source)
        category = _clean_text(category)
        message = _clean_text(message)
        if dedupe_key is not None:
            dedupe_key = _clean_text(dedupe_key)
        stamp = (now or _now()).isoformat()
        key = dedupe_key or f"{source}:{category}:{message[:80]}"
        with closing(sqlite3.connect(self.db_path, timeout=30,
                                     isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            # 存量重复（历史竞态/手工插入的多条未确认同 key）
            # 全部合并进最早一条：occurrences 求和+1，其余删除，
            # 不只合并第一条留下重复刷屏。
            rows = db.execute(
                "SELECT alert_id, occurrences FROM platform_alerts "
                "WHERE dedupe_key=? AND acknowledged=0 "
                "ORDER BY at, alert_id", (key,)).fetchall()
            if rows:
                alert_id = rows[0][0]
                occurrences = sum(
                    int(r[1]) if type(r[1]) is int else 1
                    for r in rows) + 1
                db.execute(
                    "UPDATE platform_alerts SET last_at=?, message=?, "
                    "severity=?, occurrences=? WHERE alert_id=?",
                    (stamp, message[:500], severity, occurrences,
                     alert_id))
                for duplicate in rows[1:]:
                    db.execute(
                        "DELETE FROM platform_alerts "
                        "WHERE alert_id=?", (duplicate[0],))
            else:
                alert_id = f"alert-{uuid.uuid4().hex[:12]}"
                occurrences = 1
                db.execute(
                    "INSERT INTO platform_alerts VALUES "
                    "(?,?,?,?,?,?,?,?,1,0,NULL)",
                    (alert_id, stamp, stamp, source, severity, category,
                     message[:500], key))
            db.commit()
        return {"alert_id": alert_id, "occurrences": occurrences,
                "severity": severity, "category": category,
                "message": message[:500]}

    def list_alerts(self, *, unacknowledged_only: bool = False,
                    limit: int = 20) -> list[dict]:
        query = "SELECT * FROM platform_alerts"
        if unacknowledged_only:
            query += " WHERE acknowledged=0"
        query += " ORDER BY last_at DESC LIMIT ?"
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(r) for r in db.execute(query, (limit,))]
        for row in rows:  # 存量行回显清洗（R8 M7）
            for field in ("source", "category", "message"):
                if isinstance(row.get(field), str):
                    row[field] = _clean_text(row[field])
        return rows

    def acknowledge(self, alert_id: str,
                    now: datetime | None = None) -> bool:
        with closing(sqlite3.connect(self.db_path)) as db:
            updated = db.execute(
                "UPDATE platform_alerts SET acknowledged=1, ack_at=? "
                "WHERE alert_id=? AND acknowledged=0",
                ((now or _now()).isoformat(), alert_id)).rowcount
            db.commit()
        return updated == 1

    def unacknowledged_count(self) -> int:
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(
                "SELECT COUNT(*) FROM platform_alerts "
                "WHERE acknowledged=0").fetchone()[0]


def collect_alerts(data_dir: Path, limit: int = 20) -> dict:
    """合并统一告警 + 调度器告警（只读，三态诚实 R9 A-M1）。

    计数走 COUNT(*) 与 recent 列表分离（30 条未确认不再只报
    limit 条）；库损坏/不可读时 state=unavailable 且计数 None，
    绝不填 0 冒充无告警；缺库/缺表 state=uninitialized 计数 0。
    recent 截断时 truncated=True 明示。
    """
    data_dir = Path(data_dir)
    alerts: list[dict] = []
    state_db = data_dir / "agent_state.sqlite3"
    if not state_db.is_file():
        state = "unavailable" if state_db.exists() \
            or state_db.is_symlink() else "uninitialized"
        return {"alerts": [],
                "unacknowledged": None if state == "unavailable" else 0,
                "critical_unacknowledged":
                    None if state == "unavailable" else 0,
                "state": state, "truncated": False,
                **({"error": "NotRegularFile"}
                   if state == "unavailable" else {})}
    unack_total = 0
    critical_total = 0
    total_rows = 0
    seen_table = False
    try:
        with closing(sqlite3.connect(
                readonly_uri(state_db), uri=True,
                timeout=2.0)) as db:
            db.row_factory = sqlite3.Row
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "platform_alerts" in tables:
                seen_table = True
                row = db.execute(
                    "SELECT COUNT(*) AS total, "
                    "COALESCE(SUM(CASE WHEN acknowledged=0 "
                    "THEN 1 ELSE 0 END), 0) AS unack, "
                    "COALESCE(SUM(CASE WHEN acknowledged=0 "
                    "AND severity='critical' THEN 1 ELSE 0 END), 0) "
                    "AS critical FROM platform_alerts").fetchone()
                total_rows += int(row["total"])
                unack_total += int(row["unack"])
                critical_total += int(row["critical"])
                alerts += [dict(r) for r in db.execute(
                    "SELECT alert_id, last_at AS at, source, severity,"
                    " category, message, occurrences, acknowledged "
                    "FROM platform_alerts ORDER BY last_at DESC "
                    "LIMIT ?", (limit,))]
            if "scheduler_alerts" in tables:
                seen_table = True
                row = db.execute(
                    "SELECT COUNT(*) AS total, "
                    "COALESCE(SUM(CASE WHEN acknowledged=0 "
                    "THEN 1 ELSE 0 END), 0) AS unack, "
                    "COALESCE(SUM(CASE WHEN acknowledged=0 "
                    "AND severity='critical' THEN 1 ELSE 0 END), 0) "
                    "AS critical FROM scheduler_alerts").fetchone()
                total_rows += int(row["total"])
                unack_total += int(row["unack"])
                critical_total += int(row["critical"])
                alerts += [{
                    "alert_id": r["alert_id"], "at": r["at"],
                    "source": "scheduler", "severity": r["severity"],
                    "category": "scheduled_task",
                    "message": r["message"], "occurrences": 1,
                    "acknowledged": r["acknowledged"]}
                    for r in db.execute(
                        "SELECT alert_id, at, severity, message, "
                        "acknowledged FROM scheduler_alerts "
                        "ORDER BY at DESC LIMIT ?", (limit,))]
    except sqlite3.Error as exc:
        return {"alerts": [], "unacknowledged": None,
                "critical_unacknowledged": None,
                "state": "unavailable", "truncated": False,
                "error": type(exc).__name__}
    for alert in alerts:  # 存量行回显清洗（R8 M7）
        for field in ("source", "category", "message"):
            if isinstance(alert.get(field), str):
                alert[field] = _clean_text(alert[field])
    alerts.sort(key=lambda a: a.get("at") or "", reverse=True)
    return {"alerts": alerts[:limit],
            "unacknowledged": unack_total,
            "critical_unacknowledged": critical_total,
            "state": "ok" if seen_table else "uninitialized",
            "truncated": total_rows > limit}


# ------------------------------------------------------------ 健康检查
def _check(name: str, status: str, detail: str) -> dict:
    return {"name": _clean_text(name), "status": status,
            "detail": _clean_text(detail)}


def collect_health(root: Path | None = None,
                   data_dir: Path | None = None,
                   *, raise_alerts: bool = False) -> dict:
    """各组件自检 → 健康分（100 起扣）+ 问题清单。只读，不联网。"""
    root = Path(root) if root else ROOT
    data_dir = Path(data_dir) if data_dir else root / "data"
    checks: list[dict] = []

    # 磁盘空间
    try:
        usage = shutil.disk_usage(data_dir if data_dir.exists() else root)
        free_gb = usage.free / (1024 ** 3)
        status = "ok" if free_gb >= 5 else "warn" if free_gb >= 1 else "fail"
        checks.append(_check("磁盘空间", status,
                             f"可用 {free_gb:.1f} GB"))
    except OSError as exc:
        checks.append(_check("磁盘空间", "warn",
                             f"无法读取 {type(exc).__name__}"))

    # 配置有效性
    config_issues = []
    try:
        from xg_platform.registry import load_registry
        agents = load_registry(root / "config" / "agents.json")
        enabled = sum(1 for a in agents.values() if a.enabled)
        config_detail = f"agents.json {len(agents)} 个智能体（启用 {enabled}）"
    except Exception as exc:  # 配置损坏必须暴露
        config_issues.append(f"agents.json {type(exc).__name__}")
        config_detail = ""
    for name in ("write_policy.json", "web_fetch.json",
                 "code_sandbox.json", "model_providers.json"):
        path = root / "config" / name
        if not path.exists():
            continue
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config_issues.append(f"{name} 解析失败")
    checks.append(_check(
        "配置有效性", "fail" if config_issues else "ok",
        "；".join(config_issues) or config_detail))

    # 数据库完整性
    db_files = sorted(data_dir.glob("*.sqlite3")) if data_dir.is_dir() else []
    if not db_files:
        checks.append(_check("数据库完整性", "warn",
                             "data/ 下尚无数据库（未初始化）"))
    for path in db_files:
        try:
            with closing(sqlite3.connect(
                    readonly_uri(path), uri=True)) as db:
                result = db.execute(
                    "PRAGMA integrity_check").fetchone()[0]
            checks.append(_check(
                f"数据库 {path.name}",
                "ok" if result == "ok" else "fail",
                "integrity_check ok" if result == "ok" else str(result)[:200]))
        except sqlite3.Error as exc:
            checks.append(_check(f"数据库 {path.name}", "fail",
                                 f"读取失败 {type(exc).__name__}"))

    # 审计链
    for chain in verify_audit_chains(data_dir):
        if not chain["available"] and not chain["ok"]:
            # DB 缺失但检查点锚点残留（联邦删库口径）：失败。
            checks.append(_check(f"审计链 {chain['table']}", "fail",
                                 "；".join(chain["issues"][:3])
                                 or "审计库缺失但锚点残留"))
        elif not chain["available"] \
                and chain["table"] in ("console_audit",
                                       "federation_audit"):
            # 控制台手动运行、联邦离线骨架：未运行过不扣分。
            checks.append(_check(f"审计链 {chain['table']}", "ok",
                                 "未运行（暂无审计）"))
        elif not chain["available"]:
            checks.append(_check(f"审计链 {chain['table']}", "warn",
                                 f"{chain['database']} 不存在（暂无审计）"))
        elif chain["ok"]:
            checks.append(_check(f"审计链 {chain['table']}", "ok",
                                 f"{chain['rows']} 行哈希链完整"))
        else:
            checks.append(_check(f"审计链 {chain['table']}", "fail",
                                 "；".join(chain["issues"][:3])))

    # 记忆 / 知识库状态
    for label, filename, table in (
            ("长期记忆", "agent_memory.sqlite3", "agent_memories"),
            ("知识库", "knowledge.sqlite3", "knowledge_docs")):
        path = data_dir / filename
        count = None
        if path.is_file():
            try:
                with closing(sqlite3.connect(
                        readonly_uri(path), uri=True)) as db:
                    count = db.execute(
                        f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                count = None
        checks.append(_check(
            label, "ok" if count is not None else "warn",
            f"{count} 条" if count is not None else "未初始化/不可读"))

    # 调度心跳：从未 tick = 自动调度未挂载（可选，不扣分）；
    # 曾经 tick 后长时间停滞才扣分并可进告警中心。
    try:
        from .scheduler_setup import collect_scheduler_health
        sched = collect_scheduler_health(data_dir)
        if sched["status"] == "never":
            checks.append(_check(
                "调度心跳", "ok",
                "从未 tick（自动调度未挂载，可选；"
                "tools/scheduler_setup.py scripts 生成挂载脚本）"))
        elif sched["stale"]:
            checks.append(_check(
                "调度心跳", "warn",
                f"已 {(sched['age_seconds'] or 0) // 60} 分钟未 tick"
                f"（上次 {str(sched['last_tick_at'])[:19]}），"
                "请检查 Windows 计划任务"))
        else:
            checks.append(_check(
                "调度心跳", "ok",
                f"上次 tick {str(sched['last_tick_at'])[:19]}，"
                f"下次预计 {str(sched['next_expected_at'])[:19]}"))
    except Exception as exc:
        checks.append(_check("调度心跳", "warn",
                             f"无法读取 {type(exc).__name__}"))

    # 未确认告警（不可读时 warn 明示，不填 0 冒充无告警 R9 A-M1）
    alerts = collect_alerts(data_dir)
    if alerts.get("state") == "unavailable":
        checks.append(_check(
            "未确认告警", "warn",
            "告警数据不可读（unavailable），未确认数未知不编造"))
    else:
        checks.append(_check(
            "未确认告警",
            "fail" if alerts["critical_unacknowledged"] else
            "warn" if alerts["unacknowledged"] else "ok",
            f"{alerts['unacknowledged']} 条未确认"
            f"（critical {alerts['critical_unacknowledged']}）"))

    deductions = {"warn": 5, "fail": 20}
    score = max(0, 100 - sum(deductions.get(c["status"], 0)
                             for c in checks))
    issues = [c for c in checks if c["status"] != "ok"]
    result = {
        "score": score,
        "status": "healthy" if score >= 90 else
                  "degraded" if score >= 60 else "critical",
        "checks": checks,
        "issues": issues,
        "alerts": alerts,
        "generated_at": _now().isoformat(),
    }
    if raise_alerts and issues:
        store = AlertStore(data_dir / "agent_state.sqlite3")
        for issue in issues:
            if issue["name"] == "未确认告警":
                continue  # 避免告警自举
            store.raise_alert(
                source="health", category="health_check",
                severity="critical" if issue["status"] == "fail"
                else "warning",
                message=f"{issue['name']}：{issue['detail']}",
                dedupe_key=f"health:{issue['name']}")
    return result


def format_health(health: dict) -> str:
    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    lines = [f"平台健康分 {health['score']}/100（{health['status']}）"]
    for check in health["checks"]:
        lines.append(f"{icons.get(check['status'], '?')} "
                     f"{check['name']}：{check['detail']}")
    if health["issues"]:
        lines.append(f"问题 {len(health['issues'])} 项，"
                     "详见上 ⚠️/❌；告警中心 /alerts 查看。")
    return "\n".join(lines)
