"""智能体核心能力：多角色协作、任务 DAG 调度、长期记忆（全离线）。

在既有地基之上补三件套，不改变安全边界：
- 多智能体协作：总经理(commander)以任务信封派单，审计员
  (safety_supervisor)只读独立复核并给 PASS/FAIL；审计员不能派发
  执行任务（角色权限隔离），全流程写入协调审计表。
- 任务分解与调度：子任务 DAG（依赖校验/环检测）、拓扑调度、
  失败重试与跳过策略、进度状态机；Mock 规划器确定性生成分解。
- 智能体记忆：SQLite 长期记忆（重要性/过期/标签），关键词召回
  评分，任务完成自动沉淀经验，下次任务召回注入上下文。

工具执行仍走 ReadOnlyAgentLoop（ticket/审计/成本门控），写操作
保持 fail-closed；模型输出永不构成授权。本模块不联网、不启动
Listener/SCM。
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import unicodedata
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .agent_runtime import AgentRuntime
from .observability import AUDIT_CHAINS, chain_values, ensure_chain_columns
from .readonly_agent_loop import ReadOnlyAgentLoop
from .semantic_search import TfidfIndex

ROLE_GENERAL_MANAGER = "general_manager"
ROLE_AUDITOR = "auditor"
# 逻辑角色 -> 注册表智能体。审计员映射到 policy 模式的安全监督：
# 它在 AgentRuntime 中被禁止作为普通执行器，天然只读。
ROLE_AGENTS = {
    ROLE_GENERAL_MANAGER: "commander",
    ROLE_AUDITOR: "safety_supervisor",
}
# 审计员只允许复核类能力，任何执行/写能力一律拒绝。
AUDITOR_ALLOWED_CAPABILITIES = frozenset({"task.review", "memory.read"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _tokens(text: str) -> set[str]:
    lowered = text.casefold()
    tokens = set(re.findall(r"[a-z0-9_]+", lowered))
    for run in re.findall(r"[一-鿿]+", lowered):
        tokens.update(run[i:i + 2] for i in range(len(run) - 1))
        tokens.update(run)
    return tokens


# ---------------------------------------------------------------- 记忆
# 角色记忆命名空间：每个专业角色独立区 + 全员共享区。旧记忆与
# 未指定命名空间的写入一律归共享区（向后兼容）；召回指定角色时
# 只看该角色区 + 共享区，绝不串到其他角色的私有经验。
SHARED_MEMORY_NAMESPACE = "shared"
_NAMESPACE_RE = re.compile(r"[a-z][a-z0-9_]{1,63}")


def validate_memory_namespace(namespace: str) -> str:
    if not isinstance(namespace, str) \
            or not _NAMESPACE_RE.fullmatch(namespace):
        raise ValueError(
            "memory namespace must match [a-z][a-z0-9_]{1,63}")
    return namespace


@dataclass(frozen=True)
class MemoryRecord:
    memory_id: str
    content: str
    tags: tuple[str, ...]
    importance: float
    source: str
    created_at: str
    expires_at: str | None
    score: float = 0.0
    namespace: str = SHARED_MEMORY_NAMESPACE
    # 衰减后的有效重要性（召回评分口径）；原始 importance 永不改写。
    effective_importance: float | None = None


# 记忆重要性衰减默认半衰期（天）：久未访问的记忆召回权重渐降，
# 但原始重要性不改写、不自动删除，整理只出建议（见 decay_report）。
DEFAULT_MEMORY_HALF_LIFE_DAYS = 90.0


def _parse_moment(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(
        tzinfo=timezone.utc)


def effective_importance(importance: float, *, created_at: Any,
                         last_accessed_at: Any = None,
                         access_count: Any = 0,
                         now: datetime | None = None,
                         half_life_days: float =
                         DEFAULT_MEMORY_HALF_LIFE_DAYS) -> float:
    """有效重要性 = 原始重要性 × 时间衰减 × 访问加成（封顶 1）。

    年龄以最近访问（无则创建）起算；半衰期默认 90 天；
    访问次数加成每次 +2%、上限 +40%，常被召回的经验衰减更慢。
    输入异常一律降级为原始重要性，绝不崩溃召回。
    """
    if isinstance(importance, bool) or not isinstance(
            importance, (int, float)) \
            or not math.isfinite(importance):
        return 0.0
    base = min(max(float(importance), 0.0), 1.0)
    if isinstance(half_life_days, bool) or not isinstance(
            half_life_days, (int, float)) \
            or not math.isfinite(half_life_days) \
            or half_life_days <= 0:
        return base
    if now is not None and not isinstance(now, datetime):
        return base  # now 类型坏：降级原始重要性，不崩溃召回
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    anchor = _parse_moment(last_accessed_at) \
        or _parse_moment(created_at)
    if anchor is None:
        return base
    age_days = max((moment - anchor).total_seconds() / 86400.0, 0.0)
    decay = 0.5 ** (age_days / float(half_life_days))
    accesses = access_count if type(access_count) is int else 0
    accesses = min(max(accesses, 0), 1_000_000)  # 钳制坏计数
    boost = 1.0 + min(accesses, 20) * 0.02
    return round(min(base * decay * boost, 1.0), 6)


def _checked_now(now: datetime | None) -> datetime:
    """now 类型校验：非 datetime 直接拒绝（衰减/召回口径）。"""
    if now is not None and not isinstance(now, datetime):
        raise ValueError("now must be a datetime or None")
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _row_expired(row, moment: datetime) -> bool:
    expires = _parse_moment(row["expires_at"]) \
        if "expires_at" in row.keys() else None
    return expires is not None and expires <= moment


class AgentMemoryStore:
    """长期记忆：重要性、过期、标签、关键词召回与角色命名空间隔离。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._semantic_cache: tuple | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_memories (
                    id TEXT PRIMARY KEY, content TEXT NOT NULL,
                    tags_json TEXT NOT NULL, importance REAL NOT NULL,
                    source TEXT NOT NULL, created_at TEXT NOT NULL,
                    expires_at TEXT, access_count INTEGER NOT NULL DEFAULT 0,
                    last_accessed_at TEXT,
                    namespace TEXT NOT NULL DEFAULT 'shared')
            """)
            # 旧库迁移：无 namespace 列时补列，历史记忆归共享区。
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(agent_memories)")}
            if "namespace" not in columns:
                db.execute(
                    "ALTER TABLE agent_memories ADD COLUMN namespace "
                    "TEXT NOT NULL DEFAULT 'shared'")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_agent_memories_namespace "
                "ON agent_memories(namespace)")
            # R2 索引：命名空间召回按 created_at 倒序取最新 2000、
            # purge_expired 按 expires_at 删除（部分索引只含带
            # 过期时间的行，常驻无过期记忆不占索引）。
            db.execute(
                "CREATE INDEX IF NOT EXISTS "
                "idx_agent_memories_ns_created ON agent_memories"
                "(namespace, created_at DESC)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS "
                "idx_agent_memories_expires ON agent_memories"
                "(expires_at) WHERE expires_at IS NOT NULL")
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def remember(self, content: str, *, tags: list[str] | None = None,
                 importance: float = 0.5, source: str = "agent",
                 ttl_days: float | None = None,
                 namespace: str = SHARED_MEMORY_NAMESPACE,
                 now: datetime | None = None) -> MemoryRecord:
        if not isinstance(content, str) or not content.strip():
            raise ValueError("memory content must not be empty")
        if len(content) > 20_000:
            raise ValueError("memory content exceeds size limit")
        if isinstance(importance, bool) \
                or not isinstance(importance, (int, float)) \
                or not math.isfinite(importance) \
                or not 0.0 <= importance <= 1.0:
            raise ValueError("importance must be within [0, 1]")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a non-empty string")
        if ttl_days is not None and (
                isinstance(ttl_days, bool)
                or not isinstance(ttl_days, (int, float))
                or not math.isfinite(ttl_days)):
            raise ValueError("ttl_days must be a finite number")
        # A bare string must not be split into per-character tags.
        if tags is None:
            tags = []
        if not isinstance(tags, (list, tuple)) or len(tags) > 30 \
                or not all(isinstance(t, str) and t.strip()
                           and len(t) <= 128 for t in tags):
            raise ValueError("tags must be a list of non-empty strings")
        tags = list(tags)
        namespace = validate_memory_namespace(namespace)
        moment = now or _now()
        expires = (moment + timedelta(days=ttl_days)).isoformat() \
            if ttl_days is not None else None
        record = MemoryRecord(
            memory_id=str(uuid.uuid4()), content=content.strip(),
            tags=tuple(tags), importance=float(importance), source=source,
            created_at=moment.isoformat(), expires_at=expires,
            namespace=namespace,
            effective_importance=float(importance))
        with closing(self._connect()) as db:
            db.execute(
                "INSERT INTO agent_memories(id,content,tags_json,"
                "importance,source,created_at,expires_at,access_count,"
                "last_accessed_at,namespace) "
                "VALUES (?,?,?,?,?,?,?,0,NULL,?)",
                (record.memory_id, record.content,
                 json.dumps(list(record.tags), ensure_ascii=False),
                 record.importance, record.source, record.created_at,
                 record.expires_at, record.namespace))
            db.commit()
        self._semantic_cache = None
        return record

    # 召回候选行：私有/共享分别限额再合并（共享区洪泛不挤占
    # 私有区名额，反之亦然）；过期过滤下推 SQL 后再 LIMIT，
    # 过期行不挤占限额（read_only 同样过滤、只是不 purge）。
    # julianday 比较保时区/分数秒语义；非 ISO 坏 expires_at
    # 不在 SQL 误杀，留给 Python _row_expired 精确判定。
    _RECALL_CANDIDATE_LIMIT = 2000
    _UNEXPIRED_SQL = (
        "(expires_at IS NULL "
        "OR expires_at NOT GLOB "
        "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*' "
        "OR julianday(expires_at) IS NULL "
        "OR julianday(expires_at) > julianday(?))")

    def _recall_rows(self, db, *, namespace, include_shared,
                     moment) -> list:
        stamp = moment.isoformat()
        limit = self._RECALL_CANDIDATE_LIMIT
        if namespace is None:
            return db.execute(
                "SELECT * FROM agent_memories WHERE "
                + self._UNEXPIRED_SQL
                + " ORDER BY created_at DESC LIMIT ?",
                (stamp, limit)).fetchall()
        namespaces = [namespace]
        if include_shared and namespace != SHARED_MEMORY_NAMESPACE:
            namespaces.append(SHARED_MEMORY_NAMESPACE)
        merged: dict[str, object] = {}
        for name in namespaces:
            for row in db.execute(
                    "SELECT * FROM agent_memories "
                    "WHERE namespace=? AND " + self._UNEXPIRED_SQL
                    + " ORDER BY created_at DESC LIMIT ?",
                    (name, stamp, limit)).fetchall():
                merged.setdefault(row["id"], row)
        return sorted(merged.values(),
                      key=lambda r: str(r["created_at"]),
                      reverse=True)

    def recall(self, query: str, *, tags: list[str] | None = None,
               limit: int = 5, now: datetime | None = None,
               min_score: float = 0.0,
               namespace: str | None = None,
               include_shared: bool = True,
               read_only: bool = False) -> list[MemoryRecord]:
        """关键词+标签+重要性评分召回；过期记忆不召回。

        namespace=None 为旧口径（全部）；指定角色时只召回该角色区
        （include_shared 时加共享区），其他角色私有记忆永不串入。
        read_only=True（评估口径）：不 purge 过期、不刷
        access_count/last_accessed_at，过期行仅过滤不删除。
        """
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if query is not None and not isinstance(query, str):
            raise ValueError("query must be a string")
        if tags is not None and (
                not isinstance(tags, (list, tuple))
                or not all(isinstance(t, str) for t in tags)):
            raise ValueError("tags must be a list of strings")
        if isinstance(min_score, bool) \
                or not isinstance(min_score, (int, float)) \
                or not math.isfinite(min_score):
            raise ValueError("min_score must be a finite number")
        if namespace is not None:
            namespace = validate_memory_namespace(namespace)
        if type(include_shared) is not bool:
            raise ValueError("include_shared must be bool")
        if type(read_only) is not bool:
            raise ValueError("read_only must be bool")
        moment = _checked_now(now)
        if not read_only:
            self.purge_expired(now=moment)
        query_tokens = _tokens(query or "")
        wanted_tags = {t.casefold() for t in (tags or [])}
        with closing(self._connect()) as db:
            rows = self._recall_rows(
                db, namespace=namespace,
                include_shared=include_shared, moment=moment)
            scored: list[MemoryRecord] = []
            for row in rows:
                if _row_expired(row, moment):
                    continue  # 过期不召回（只读模式不 purge）
                decoded = self._decode_row(row)
                if decoded is None:
                    continue  # corrupt row: skip, never sink recall
                row_tags = decoded
                overlap = len(query_tokens & _tokens(row["content"]))
                tag_hits = len(wanted_tags
                               & {t.casefold() for t in row_tags})
                if overlap == 0 and tag_hits == 0:
                    continue
                effective = self._row_effective(row, moment)
                score = overlap * 2.0 + tag_hits * 3.0 + effective
                if score < min_score:
                    continue
                scored.append(MemoryRecord(
                    memory_id=row["id"], content=row["content"],
                    tags=row_tags, importance=float(row["importance"]),
                    source=row["source"], created_at=row["created_at"],
                    expires_at=row["expires_at"], score=score,
                    namespace=self._row_namespace(row),
                    effective_importance=effective))
            scored.sort(key=lambda r: (-r.score, r.created_at))
            top = scored[:limit]
            if not read_only:
                for record in top:
                    db.execute(
                        "UPDATE agent_memories SET access_count="
                        "access_count+1, last_accessed_at=? WHERE id=?",
                        (moment.isoformat(), record.memory_id))
                db.commit()
        return top

    def semantic_recall(self, query: str, *, limit: int = 5,
                        now: datetime | None = None,
                        namespace: str | None = None,
                        include_shared: bool = True,
                        min_score: float = 0.02,
                        read_only: bool = False) -> list[MemoryRecord]:
        """TF-IDF 语义召回：相似度 + 重要性微加权。

        命名空间隔离与 recall 同口径（指定角色只看本区+共享区）；
        过期不召回、坏行跳过；无语义命中降级关键词 recall。
        read_only=True（评估口径）：不 purge、不刷访问计数，
        索引构建一次缓存复用（文件状态/过期集变化才重建）。
        """
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if namespace is not None:
            namespace = validate_memory_namespace(namespace)
        if type(include_shared) is not bool:
            raise ValueError("include_shared must be bool")
        if type(read_only) is not bool:
            raise ValueError("read_only must be bool")
        if not query.strip():
            return []
        moment = _checked_now(now)
        if not read_only:
            self.purge_expired(now=moment)
        with closing(self._connect()) as db:
            rows = self._recall_rows(
                db, namespace=namespace,
                include_shared=include_shared, moment=moment)
            healthy: list[tuple[Any, tuple[str, ...]]] = []
            for row in rows:
                if _row_expired(row, moment):
                    continue
                decoded = self._decode_row(row)
                if decoded is not None:
                    healthy.append((row, decoded))
            if not healthy:
                return []
            # 索引复用：键 = 命名空间口径 + 文件状态 + 健康行
            # ID/过期集指纹；评估只读多查询只构建一次。
            try:
                info = self.path.stat()
                stat_key = (info.st_mtime_ns, info.st_size)
            except OSError:
                stat_key = None
            fingerprint = (
                namespace, include_shared, stat_key,
                tuple(row["id"] for row, _tags in healthy))
            cache = self._semantic_cache
            if cache is not None and cache[0] == fingerprint \
                    and stat_key is not None:
                index = cache[1]
            else:
                index = TfidfIndex([
                    (row["id"],
                     f"{row['content']} {' '.join(tags)}")
                    for row, tags in healthy])
                self._semantic_cache = (fingerprint, index)
            by_id = {row["id"]: (row, tags)
                     for row, tags in healthy}
            scored: list[MemoryRecord] = []
            for memory_id, similarity in index.query(
                    query, limit=limit, min_score=min_score):
                row, tags = by_id[memory_id]
                effective = self._row_effective(row, moment)
                score = similarity + effective * 0.05
                scored.append(MemoryRecord(
                    memory_id=row["id"], content=row["content"],
                    tags=tags, importance=float(row["importance"]),
                    source=row["source"],
                    created_at=row["created_at"],
                    expires_at=row["expires_at"],
                    score=round(score, 6),
                    namespace=self._row_namespace(row),
                    effective_importance=effective))
            if not scored:
                return self.recall(
                    query, limit=limit, now=moment,
                    namespace=namespace,
                    include_shared=include_shared,
                    read_only=read_only)
            scored.sort(key=lambda r: (-r.score, r.created_at))
            top = scored[:limit]
            if not read_only:
                for record in top:
                    db.execute(
                        "UPDATE agent_memories SET access_count="
                        "access_count+1, last_accessed_at=? WHERE id=?",
                        (moment.isoformat(), record.memory_id))
                db.commit()
        return top


    @staticmethod
    def _decode_row(row) -> tuple[str, ...] | None:
        """Tags tuple for a healthy row, None for a corrupt row."""
        try:
            tags = json.loads(row["tags_json"])
        except (TypeError, ValueError, RecursionError):
            return None
        if not isinstance(tags, list) or len(tags) > 32 or any(
                len(t) > 128 for t in tags if isinstance(t, str)) or not all(
                isinstance(t, str) for t in tags):
            return None
        namespace = row["namespace"] if "namespace" in row.keys() \
            else SHARED_MEMORY_NAMESPACE
        if not isinstance(namespace, str) \
                or not _NAMESPACE_RE.fullmatch(namespace):
            return None
        if not isinstance(row["content"], str) \
                or not isinstance(row["id"], str) \
                or not isinstance(row["source"], str) \
                or isinstance(row["importance"], bool) \
                or not isinstance(row["importance"], (int, float)) \
                or not math.isfinite(row["importance"]) \
                or not 0.0 <= row["importance"] <= 1.0 \
                or not isinstance(row["created_at"], str):
            return None
        return tuple(tags)

    def purge_expired(self, *, now: datetime | None = None) -> int:
        moment = _checked_now(now).isoformat()
        with closing(self._connect()) as db:
            cursor = db.execute(
                "DELETE FROM agent_memories WHERE expires_at IS NOT NULL "
                "AND expires_at <= ?", (moment,))
            db.commit()
            return cursor.rowcount

    @staticmethod
    def _row_namespace(row) -> str:
        value = row["namespace"] if "namespace" in row.keys() \
            else SHARED_MEMORY_NAMESPACE
        return value if isinstance(value, str) \
            and _NAMESPACE_RE.fullmatch(value) \
            else SHARED_MEMORY_NAMESPACE

    def count(self, namespace: str | None = None) -> int:
        with closing(self._connect()) as db:
            if namespace is None:
                return int(db.execute(
                    "SELECT COUNT(*) FROM agent_memories").fetchone()[0])
            namespace = validate_memory_namespace(namespace)
            return int(db.execute(
                "SELECT COUNT(*) FROM agent_memories WHERE namespace=?",
                (namespace,)).fetchone()[0])

    def namespace_counts(self) -> dict[str, int]:
        """各命名空间记忆条数（坏命名空间行归共享区口径不计入）。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT namespace, COUNT(*) FROM agent_memories "
                "GROUP BY namespace").fetchall()
        return {row[0]: int(row[1]) for row in rows
                if isinstance(row[0], str)
                and _NAMESPACE_RE.fullmatch(row[0])}

    @staticmethod
    def _row_effective(row, moment: datetime,
                       half_life_days: float =
                       DEFAULT_MEMORY_HALF_LIFE_DAYS) -> float:
        keys = row.keys() if hasattr(row, "keys") else ()
        return effective_importance(
            row["importance"], created_at=row["created_at"],
            last_accessed_at=row["last_accessed_at"]
            if "last_accessed_at" in keys else None,
            access_count=row["access_count"]
            if "access_count" in keys else 0,
            now=moment, half_life_days=half_life_days)

    def recent(self, limit: int = 10,
               namespace: str | None = None,
               now: datetime | None = None) -> list[MemoryRecord]:
        """最近沉淀的记忆（不计召回、不改访问计数）。"""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if namespace is not None:
            namespace = validate_memory_namespace(namespace)
        moment = _checked_now(now)
        with closing(self._connect()) as db:
            if namespace is None:
                rows = db.execute(
                    "SELECT * FROM agent_memories ORDER BY created_at "
                    "DESC, id DESC LIMIT ?", (limit * 4,)).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM agent_memories WHERE namespace=? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (namespace, limit * 4)).fetchall()
        records = []
        for row in rows:
            tags = self._decode_row(row)
            if tags is None:
                continue  # corrupt row: skip, never sink the listing
            records.append(MemoryRecord(
                memory_id=row["id"], content=row["content"],
                tags=tags, importance=float(row["importance"]),
                source=row["source"], created_at=row["created_at"],
                expires_at=row["expires_at"],
                namespace=self._row_namespace(row),
                effective_importance=self._row_effective(
                    row, moment)))
            if len(records) >= limit:
                break
        return records

    def decay_report(self, *, now: datetime | None = None,
                     half_life_days: float =
                     DEFAULT_MEMORY_HALF_LIFE_DAYS,
                     limit: int = 50,
                     namespace: str | None = None) -> dict:
        """记忆衰减与整理建议（只建议、绝不删除/改写）。

        逐条算有效重要性，标记：已过期仍在库、长期未访问且
        有效重要性极低（归档候选）、低价值待复核、内容重复、
        无标签老记忆、高重要性久未验证。报告只读：不清理过期、
        不改重要性、不动访问计数，处置须人工决定。
        """
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("limit must be within [1, 200]")
        if isinstance(half_life_days, bool) or not isinstance(
                half_life_days, (int, float)) \
                or not math.isfinite(half_life_days) \
                or not 1.0 <= half_life_days <= 3650.0:
            raise ValueError(
                "half_life_days must be within [1, 3650]")
        if namespace is not None:
            namespace = validate_memory_namespace(namespace)
        moment = _checked_now(now)
        with closing(self._connect()) as db:
            if namespace is None:
                rows = db.execute(
                    "SELECT * FROM agent_memories "
                    "ORDER BY created_at ASC LIMIT 2001").fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM agent_memories WHERE namespace=? "
                    "ORDER BY created_at ASC LIMIT 2001",
                    (namespace,)).fetchall()
        truncated = len(rows) > 2000
        rows = rows[:2000]
        healthy = []
        for row in rows:
            tags = self._decode_row(row)
            if tags is not None:
                healthy.append((row, tags))
        # 内容重复：归一化文本相同保留重要性最高/最新一条，
        # 其余标重复待复核（同命名空间内判定，不跨角色区）。
        groups: dict[tuple[str, str], list] = {}
        for row, tags in healthy:
            normalized = " ".join(row["content"].casefold().split())
            groups.setdefault(
                (self._row_namespace(row), normalized),
                []).append(row)
        duplicate_ids: set[str] = set()
        for members in groups.values():
            if len(members) < 2:
                continue
            keeper = max(members, key=lambda r: (
                float(r["importance"]), r["created_at"], r["id"]))
            duplicate_ids.update(
                r["id"] for r in members if r["id"] != keeper["id"])
        counts: dict[str, int] = {}
        suggestions = []
        for row, tags in healthy:
            keys = row.keys()
            access_count = row["access_count"] \
                if "access_count" in keys \
                and type(row["access_count"]) is int else 0
            access_count = min(max(access_count, 0), 1_000_000)
            last_accessed = row["last_accessed_at"] \
                if "last_accessed_at" in keys else None
            effective = self._row_effective(
                row, moment, float(half_life_days))
            anchor = _parse_moment(last_accessed) \
                or _parse_moment(row["created_at"])
            age_days = round(max(
                (moment - anchor).total_seconds() / 86400.0, 0.0), 1) \
                if anchor else None
            expires = _parse_moment(row["expires_at"])
            reasons: list[str] = []
            # 坏时间戳标记：created/last_accessed/expires 任一
            # 非空但不可解析，衰减锚点不可信，须人工复核。
            if _parse_moment(row["created_at"]) is None \
                    or (last_accessed is not None
                        and _parse_moment(last_accessed) is None) \
                    or (row["expires_at"] is not None
                        and expires is None):
                reasons.append("bad_timestamp")
            if expires is not None and expires <= moment:
                reasons.append("expired_present")
            if row["id"] in duplicate_ids:
                reasons.append("duplicate_content")
            if age_days is not None and age_days >= 180 \
                    and access_count == 0 and effective < 0.05:
                reasons.append("archive_candidate")
            elif effective < 0.15 and age_days is not None \
                    and age_days >= 90:
                reasons.append("low_effective_importance")
            if not tags and age_days is not None and age_days >= 90:
                reasons.append("untagged_old")
            if float(row["importance"]) >= 0.8 \
                    and age_days is not None and age_days >= 180 \
                    and access_count == 0:
                reasons.append("verify_still_valid")
            if not reasons:
                continue
            for reason in reasons:
                counts[reason] = counts.get(reason, 0) + 1
            suggestions.append({
                "memory_id": row["id"],
                "ref_id": f"memory:{row['id']}",
                "namespace": self._row_namespace(row),
                "preview": " ".join(
                    "".join(
                        ch if unicodedata.category(ch)[0] != "C"
                        else " "
                        for ch in row["content"]).split())[:120],
                "tags": list(tags),
                "importance": float(row["importance"]),
                "effective_importance": effective,
                "age_days": age_days,
                "access_count": access_count,
                "last_accessed_at": last_accessed,
                "expires_at": row["expires_at"],
                "reasons": reasons,
                "suggestion": "人工复核后决定保留/归档/删除，"
                              "平台不自动处置",
            })
        suggestions.sort(key=lambda item: (
            item["effective_importance"], item["memory_id"]))
        return {
            "generated_at": moment.isoformat(),
            "half_life_days": float(half_life_days),
            "total_memories": len(healthy),
            "scanned": len(rows),
            "truncated": truncated,
            "flagged": len(suggestions),
            "counts": counts,
            "action": "suggestions_only_no_delete",
            "suggestions": suggestions[:limit],
        }


# ------------------------------------------------------------ 任务信封
@dataclass(frozen=True)
class TaskEnvelope:
    """角色间派单信封：目标/上下文/验收标准缺一不可。"""
    envelope_id: str
    from_role: str
    to_role: str
    goal: str
    capability: str
    context: dict[str, Any] = field(default_factory=dict)
    acceptance: tuple[str, ...] = ()
    parent_task_id: str = ""

    def __post_init__(self) -> None:
        if self.from_role not in ROLE_AGENTS or \
                self.to_role not in ROLE_AGENTS:
            raise ValueError("unknown role in envelope")
        if not self.goal.strip() or not self.capability.strip():
            raise ValueError("envelope goal/capability must not be empty")
        if not self.acceptance:
            raise ValueError("envelope requires acceptance criteria")
        if len(json.dumps(self.context, ensure_ascii=False)) > 20_000:
            raise ValueError("envelope context exceeds size limit")


@dataclass(frozen=True)
class AuditVerdict:
    verdict: str               # PASS | FAIL
    checks: tuple[tuple[str, bool], ...]
    summary: str
    auditor_agent_id: str


class RolePermissionError(PermissionError):
    pass


class CoordinationAudit:
    """协调审计：派单/复核全流程 append-only 落表。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS coordination_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
                    event TEXT NOT NULL, from_role TEXT, to_role TEXT,
                    envelope_id TEXT, detail TEXT NOT NULL)
            """)
            ensure_chain_columns(
                db, "coordination_audit",
                AUDIT_CHAINS["coordination_audit"][1])
            db.commit()

    def record(self, event: str, *, from_role: str = "",
               to_role: str = "", envelope_id: str = "",
               detail: str = "") -> None:
        stamp = _now().isoformat()
        detail = detail[:2000]
        with closing(sqlite3.connect(self.path, timeout=30,
                                     isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            seq, prev_hash, row_hash = chain_values(
                db, "coordination_audit",
                {"at": stamp, "event": event, "from_role": from_role,
                 "to_role": to_role, "envelope_id": envelope_id,
                 "detail": detail})
            db.execute(
                "INSERT INTO coordination_audit"
                "(at,event,from_role,to_role,envelope_id,detail,"
                "chain_seq,prev_hash,row_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (stamp, event, from_role, to_role,
                 envelope_id, detail, seq, prev_hash, row_hash))
            db.commit()

    def events(self) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(
                "SELECT * FROM coordination_audit ORDER BY id")]


class MultiAgentCoordinator:
    """总经理派单、审计员只读复核；角色权限隔离。"""

    def __init__(self, runtime: AgentRuntime, audit: CoordinationAudit):
        self.runtime = runtime
        self.audit = audit
        for role, agent_id in ROLE_AGENTS.items():
            agent = runtime.agents.get(agent_id)
            if agent is None or not agent.enabled:
                raise RolePermissionError(
                    f"role {role} agent {agent_id} missing/disabled")
        auditor = runtime.agents[ROLE_AGENTS[ROLE_AUDITOR]]
        if auditor.mode != "policy" or \
                "task.review" not in auditor.permissions:
            raise RolePermissionError(
                "auditor must be policy mode with task.review")

    def delegate(self, envelope: TaskEnvelope) -> TaskEnvelope:
        """校验派单权限并留审计；不执行任何工具。"""
        if envelope.from_role == ROLE_AUDITOR:
            self.audit.record(
                "delegate_denied", from_role=envelope.from_role,
                to_role=envelope.to_role,
                envelope_id=envelope.envelope_id,
                detail="auditor is read-only and cannot delegate execution")
            raise RolePermissionError(
                "auditor is read-only and cannot delegate execution tasks")
        if envelope.to_role == ROLE_AUDITOR and \
                envelope.capability not in AUDITOR_ALLOWED_CAPABILITIES:
            self.audit.record(
                "delegate_denied", from_role=envelope.from_role,
                to_role=envelope.to_role,
                envelope_id=envelope.envelope_id,
                detail=f"auditor capability {envelope.capability} denied")
            raise RolePermissionError(
                "auditor only accepts review/read capabilities")
        self.audit.record(
            "delegated", from_role=envelope.from_role,
            to_role=envelope.to_role, envelope_id=envelope.envelope_id,
            detail=f"goal={envelope.goal[:200]} "
                   f"capability={envelope.capability}")
        return envelope

    def audit_review(self, envelope: TaskEnvelope, *, output: str,
                     audit_id: str | None,
                     required_markers: tuple[str, ...] = ()
                     ) -> AuditVerdict:
        """审计员独立复核：只读检查产出与验收标准，不修改任何状态
        （协调审计除外）。"""
        if envelope.to_role != ROLE_AUDITOR:
            raise RolePermissionError("review envelope must target auditor")
        if envelope.from_role == ROLE_AUDITOR or \
                envelope.capability not in AUDITOR_ALLOWED_CAPABILITIES:
            self.audit.record(
                "audit_review_denied", from_role=envelope.from_role,
                to_role=envelope.to_role,
                envelope_id=envelope.envelope_id,
                detail=f"capability {envelope.capability} denied")
            raise RolePermissionError(
                "auditor only reviews task.review/memory.read")
        checks = (
            ("output_nonempty", bool(output and output.strip())),
            ("audit_id_present", bool(audit_id)),
            ("acceptance_defined", bool(envelope.acceptance)),
            ("required_markers_present",
             all(marker in (output or "") for marker in required_markers)),
        )
        verdict = "PASS" if all(ok for _, ok in checks) else "FAIL"
        summary = (f"审计员复核 {verdict}："
                   + "；".join(f"{name}={'ok' if ok else 'missing'}"
                               for name, ok in checks))
        self.audit.record(
            "audit_review", from_role=ROLE_GENERAL_MANAGER,
            to_role=ROLE_AUDITOR, envelope_id=envelope.envelope_id,
            detail=summary)
        return AuditVerdict(
            verdict=verdict, checks=checks, summary=summary,
            auditor_agent_id=ROLE_AGENTS[ROLE_AUDITOR])


# ------------------------------------------------------------ DAG 调度
NODE_PENDING = "pending"
NODE_RUNNING = "running"
NODE_SUCCEEDED = "succeeded"
NODE_FAILED = "failed"
NODE_SKIPPED = "skipped"
NODE_BLOCKED = "blocked"


@dataclass(frozen=True)
class NodeSpec:
    node_id: str
    title: str
    agent_id: str
    capability: str
    depends_on: tuple[str, ...] = ()
    tool_id: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    acceptance: tuple[str, ...] = ("产出非空",)
    max_retries: int = 0
    on_failure: str = "skip_dependents"  # skip_dependents|fail_fast|continue

    def __post_init__(self) -> None:
        if not self.node_id.strip() or not self.title.strip():
            raise ValueError("node id/title must not be empty")
        if self.max_retries < 0 or self.max_retries > 5:
            raise ValueError("max_retries must be within [0, 5]")
        if self.on_failure not in {"skip_dependents", "fail_fast",
                                   "continue"}:
            raise ValueError("unknown on_failure policy")


@dataclass
class NodeOutcome:
    node_id: str
    state: str = NODE_PENDING
    attempts: int = 0
    output: str = ""
    detail: str = ""
    audit_id: str | None = None
    history: list[str] = field(default_factory=list)

    def transition(self, state: str) -> None:
        self.state = state
        self.history.append(state)


class NodeExecutionError(RuntimeError):
    """节点执行失败；retryable=False 时不重试。"""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


def validate_dag(nodes: tuple[NodeSpec, ...]) -> tuple[NodeSpec, ...]:
    """校验唯一性/依赖存在/无环，返回拓扑序。"""
    if not nodes:
        raise ValueError("at least one node is required")
    by_id: dict[str, NodeSpec] = {}
    for node in nodes:
        if node.node_id in by_id:
            raise ValueError(f"duplicate node id: {node.node_id}")
        by_id[node.node_id] = node
    for node in nodes:
        for dep in node.depends_on:
            if dep not in by_id:
                raise ValueError(f"unknown dependency {dep} of {node.node_id}")
            if dep == node.node_id:
                raise ValueError("node cannot depend on itself")
    ordered: list[NodeSpec] = []
    marks: dict[str, int] = {}

    def visit(node: NodeSpec) -> None:
        mark = marks.get(node.node_id, 0)
        if mark == 1:
            raise ValueError("dependency cycle detected")
        if mark == 2:
            return
        marks[node.node_id] = 1
        for dep in node.depends_on:
            visit(by_id[dep])
        marks[node.node_id] = 2
        ordered.append(node)

    for node in nodes:
        visit(node)
    return tuple(ordered)


class DagScheduler:
    """拓扑调度：重试、失败策略、进度状态机。executor 由调用方注入，
    返回 (output, audit_id)，失败抛 NodeExecutionError。"""

    def __init__(self, executor: Callable[
            [NodeSpec, dict[str, NodeOutcome]], tuple[str, str | None]]):
        self.executor = executor

    def run(self, nodes: tuple[NodeSpec, ...], *,
            on_progress: Callable[[NodeOutcome], None] | None = None
            ) -> dict[str, NodeOutcome]:
        ordered = validate_dag(nodes)
        outcomes = {n.node_id: NodeOutcome(n.node_id) for n in ordered}
        aborted = False
        for node in ordered:
            outcome = outcomes[node.node_id]
            if aborted:
                outcome.transition(NODE_SKIPPED)
                outcome.detail = "fail_fast aborted"
                continue
            dep_states = [outcomes[d].state for d in node.depends_on]
            if any(s in (NODE_FAILED, NODE_SKIPPED, NODE_BLOCKED)
                   for s in dep_states):
                # 依赖失败：除非全部失败依赖都声明 continue，否则跳过。
                blockers = [d for d in node.depends_on
                            if outcomes[d].state != NODE_SUCCEEDED]
                node_by_id = {n.node_id: n for n in ordered}
                if all(node_by_id[d].on_failure == "continue"
                       for d in blockers):
                    pass  # 继续执行
                else:
                    outcome.transition(NODE_SKIPPED)
                    outcome.detail = f"dependency not succeeded: {blockers}"
                    if on_progress:
                        on_progress(outcome)
                    continue
            outcome.transition(NODE_RUNNING)
            while True:
                outcome.attempts += 1
                try:
                    output, audit_id = self.executor(node, outcomes)
                except NodeExecutionError as exc:
                    outcome.detail = str(exc)
                    if exc.retryable and \
                            outcome.attempts <= node.max_retries:
                        continue
                    outcome.transition(NODE_FAILED)
                    if node.on_failure == "fail_fast":
                        aborted = True
                    break
                outcome.output = output
                outcome.audit_id = audit_id
                outcome.transition(NODE_SUCCEEDED)
                break
            if on_progress:
                on_progress(outcome)
        return outcomes


class MockPlanner:
    """确定性 Mock 规划器：复合任务 -> 只读执行/汇总/审计三节点 DAG。
    真实模型接入后可替换分解来源，调度与安全门不变。"""

    def decompose(self, *, goal: str, tool_id: str,
                  arguments: dict[str, Any],
                  executor_agent: str = "engineering",
                  recalled: list[MemoryRecord] | None = None,
                  adjustment: Any = None
                  ) -> tuple[NodeSpec, ...]:
        memory_note = ""
        if recalled:
            memory_note = f"（召回 {len(recalled)} 条相关记忆）"
        extra_verify = bool(getattr(adjustment, "extra_verification",
                                    False))
        retries = int(getattr(adjustment, "max_retries", 0) or 0)
        retries = max(0, min(retries, 5))
        nodes = [
            NodeSpec(
                node_id="execute", title=f"只读执行：{goal}{memory_note}",
                agent_id=executor_agent, capability="project.read",
                tool_id=tool_id, arguments=dict(arguments),
                acceptance=("工具执行成功", "产出非空", "有审计记录"),
                max_retries=retries),
        ]
        summarize_deps = ("execute",)
        if extra_verify:
            # 历史复盘显示同类任务常失败：增加验证节点（只收紧）。
            nodes.append(NodeSpec(
                node_id="verify",
                title="验证执行产出（历史失败率偏高，复盘调整）",
                agent_id=ROLE_AGENTS[ROLE_AUDITOR],
                capability="task.review", depends_on=("execute",),
                acceptance=("产出非空", "审计记录齐全")))
            summarize_deps = ("execute", "verify")
        nodes.append(NodeSpec(
            node_id="summarize", title="总经理汇总产出",
            agent_id=ROLE_AGENTS[ROLE_GENERAL_MANAGER],
            capability="task.summarize", depends_on=summarize_deps,
            acceptance=("汇总非空",)))
        nodes.append(NodeSpec(
            node_id="audit", title="审计员独立复核",
            agent_id=ROLE_AGENTS[ROLE_AUDITOR],
            capability="task.review",
            depends_on=("execute", "summarize"),
            acceptance=("给出 PASS/FAIL",)))
        return tuple(nodes)


# ------------------------------------------------------------ 复合服务
@dataclass(frozen=True)
class CompositeResult:
    task_id: str
    status: str                # completed | audit_failed | failed
    verdict: str | None
    node_states: dict[str, str]
    output: str
    audit_id: str | None
    recalled_memory_ids: tuple[str, ...]
    stored_memory_id: str | None
    summary: str
    review_id: str | None = None


class CompositeAgentService:
    """端到端：召回记忆 -> 分解 DAG -> 多角色执行 -> 审计 -> 沉淀。"""

    def __init__(self, *, runtime: AgentRuntime,
                 readonly_loop: ReadOnlyAgentLoop,
                 memory: AgentMemoryStore,
                 coordinator: MultiAgentCoordinator,
                 planner: MockPlanner | None = None,
                 improvement: Any = None):
        self.runtime = runtime
        self.loop = readonly_loop
        self.memory = memory
        self.coordinator = coordinator
        self.planner = planner or MockPlanner()
        self.improvement = improvement

    def run_composite(self, *, task_id: str, goal: str, tool_id: str,
                      arguments: dict[str, Any],
                      model_fixture: Any = None,
                      executor_agent: str = "engineering",
                      tags: list[str] | None = None,
                      memory_namespace: str | None = None,
                      store_experience: bool = True
                      ) -> CompositeResult:
        # 指定命名空间时召回只看该角色区+共享区，经验沉淀进该区；
        # 不指定保持旧口径（全部召回、沉淀共享区）。
        if memory_namespace is not None:
            memory_namespace = validate_memory_namespace(
                memory_namespace)
        recalled = self.memory.recall(
            goal, tags=tags, limit=5, namespace=memory_namespace)
        adjustment = self.improvement.planner_adjustment(tool_id) \
            if self.improvement is not None else None
        nodes = self.planner.decompose(
            goal=goal, tool_id=tool_id, arguments=arguments,
            executor_agent=executor_agent, recalled=recalled,
            adjustment=adjustment)
        verdict_holder: dict[str, AuditVerdict] = {}

        def executor(node: NodeSpec,
                     outcomes: dict[str, NodeOutcome]
                     ) -> tuple[str, str | None]:
            if node.node_id == "execute":
                envelope = TaskEnvelope(
                    envelope_id=f"{task_id}:execute",
                    from_role=ROLE_GENERAL_MANAGER,
                    to_role=ROLE_GENERAL_MANAGER, goal=node.title,
                    capability=node.capability,
                    context={"tool_id": node.tool_id,
                             "recalled": [r.memory_id for r in recalled]},
                    acceptance=node.acceptance, parent_task_id=task_id)
                self.coordinator.delegate(envelope)
                result = self.loop.run(
                    agent_id=node.agent_id, task_id=f"{task_id}:execute",
                    goal=goal, tool_id=node.tool_id or "",
                    arguments=node.arguments,
                    model_fixture=model_fixture)
                if result.status != "completed":
                    raise NodeExecutionError(
                        f"readonly loop {result.status}: {result.summary}",
                        retryable=False)
                return result.output, result.audit_id
            if node.node_id == "verify":
                execute_outcome = outcomes["execute"]
                if not execute_outcome.output.strip() or \
                        not execute_outcome.audit_id:
                    raise NodeExecutionError(
                        "验证失败：执行产出为空或缺审计记录",
                        retryable=False)
                return ("验证通过：产出非空且审计记录齐全"
                        f"（audit_id={execute_outcome.audit_id}）"), None
            if node.node_id == "summarize":
                plan = self.runtime.dispatch(
                    node.agent_id, task_id=f"{task_id}:summarize",
                    goal=f"汇总任务「{goal}」的只读产出",
                    capability=node.capability,
                    memory_context=tuple(
                        {"source": r.source, "content": r.content}
                        for r in recalled))
                if plan.status != "planned_only":
                    raise NodeExecutionError(
                        f"summarize blocked: {plan.status}",
                        retryable=False)
                return plan.summary, None
            if node.node_id == "audit":
                envelope = TaskEnvelope(
                    envelope_id=f"{task_id}:audit",
                    from_role=ROLE_GENERAL_MANAGER, to_role=ROLE_AUDITOR,
                    goal=f"复核任务「{goal}」产出",
                    capability="task.review",
                    context={"parent_task_id": task_id},
                    acceptance=nodes[0].acceptance,
                    parent_task_id=task_id)
                self.coordinator.delegate(envelope)
                verdict = self.coordinator.audit_review(
                    envelope, output=outcomes["execute"].output,
                    audit_id=outcomes["execute"].audit_id)
                verdict_holder["verdict"] = verdict
                if verdict.verdict != "PASS":
                    raise NodeExecutionError(
                        verdict.summary, retryable=False)
                return verdict.summary, None
            raise NodeExecutionError(
                f"unknown node {node.node_id}", retryable=False)

        outcomes = DagScheduler(executor).run(nodes)

        def _review(status: str, verdict_value: str | None,
                    summary_text: str) -> str | None:
            if self.improvement is None or not store_experience:
                return None
            record = self.improvement.review(
                task_id=task_id, kind="composite", category=tool_id,
                status=status, verdict=verdict_value,
                summary=summary_text, goal=goal,
                recalled_memories=len(recalled),
                steps=len(outcomes),
                memory_namespace=memory_namespace
                or SHARED_MEMORY_NAMESPACE)
            return record.review_id
        states = {nid: o.state for nid, o in outcomes.items()}
        verdict = verdict_holder.get("verdict")
        execute = outcomes["execute"]
        if execute.state != NODE_SUCCEEDED:
            return CompositeResult(
                task_id=task_id, status="failed",
                verdict=verdict.verdict if verdict else None,
                node_states=states, output="", audit_id=None,
                recalled_memory_ids=tuple(r.memory_id for r in recalled),
                stored_memory_id=None,
                summary=f"执行节点未成功：{execute.detail}",
                review_id=_review(
                    "failed",
                    verdict.verdict if verdict else None,
                    f"执行节点未成功：{execute.detail}"))
        if outcomes["audit"].state != NODE_SUCCEEDED:
            return CompositeResult(
                task_id=task_id, status="audit_failed",
                verdict=verdict.verdict if verdict else "FAIL",
                node_states=states, output=execute.output,
                audit_id=execute.audit_id,
                recalled_memory_ids=tuple(r.memory_id for r in recalled),
                stored_memory_id=None,
                summary="审计未通过，经验不沉淀。",
                review_id=_review("audit_failed", "FAIL",
                                  "审计未通过，经验不沉淀。"))
        stored = self.memory.remember(
            f"任务「{goal}」经 {tool_id} 只读执行成功并通过审计；"
            f"产出摘要：{execute.output[:200]}",
            tags=(tags or []) + ["experience", tool_id],
            importance=0.7, source=f"composite:{task_id}",
            namespace=memory_namespace or SHARED_MEMORY_NAMESPACE) \
            if store_experience else None
        return CompositeResult(
            task_id=task_id, status="completed", verdict="PASS",
            node_states=states, output=execute.output,
            audit_id=execute.audit_id,
            recalled_memory_ids=tuple(r.memory_id for r in recalled),
            stored_memory_id=stored.memory_id if stored else None,
            summary="复合任务完成：分解→执行→汇总→审计 PASS→记忆沉淀。",
            review_id=_review(
                "completed", "PASS",
                "复合任务完成：分解→执行→汇总→审计 PASS→记忆沉淀。"))
