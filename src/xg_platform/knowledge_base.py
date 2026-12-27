"""知识库：抓取/文档内容入库 + 全文检索 + 来源标注（全本地）。

- 存储：SQLite ``data/knowledge.sqlite3``，文档表保存标题/来源
  URL 或文档标签/来源类型/正文/摘要/抓取时间/内容哈希；
  同来源同哈希重复入库只更新时间，不产生副本。
- 版本与溯源（v0.5，R4 加固）：版本分组/唯一键含
  source_type（同 source 不同来源类型互不串版）；同来源同
  类型内容变化自动生成新版本（version 递增、supersedes 指向
  上一当前版），旧版保留不删；同内容再次入库视为回退/确认，
  仅当 fetched_at 不早于当前版或显式 allow_rollback 时才切回
  当前版（防旧抓取结果回滚现行版）。检索默认只看当前版，
  ``include_history=True`` 才含历史版；每条结果带版本/当前
  标记/内容哈希，引用可溯源到确切版本。
- 读时复验（R4）：get/search/semantic/related/history 命中
  全文重算 content_hash，并以 provenance_hash 覆盖
  title/source/source_type/summary/content_hash 复算比对；
  不符标记 verified=False（引用标注未验证），不静默当可信。
  provenance 列新建时一次性回填，之后 NULL/篡改均未验证。
  超长内容（>MAX_CONTENT_CHARS）拒绝入库，不截断后哈希。
- 检索：优先 FTS5 全文索引（unicode61 分词，中文按字/词组
  OR 匹配）；FTS5 不可用时自动降级 LIKE 关键词检索。
- 每条结果带来源标注，对话入口引用时可注明出处。
- 只读打开模式供仪表盘使用，不创建 DB。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MAX_CONTENT_CHARS = 100_000
MAX_TITLE_CHARS = 300
MAX_LIKE_SCAN_ROWS = 1_000
MAX_LIKE_CONTENT_CHARS = 20_000
_SOURCE_TYPES = frozenset({"web", "document", "manual"})

from .semantic_search import (  # noqa: E402
    TfidfIndex, extract_keywords, summarize_text,
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[一-鿿]")


@dataclass(frozen=True)
class KnowledgeHit:
    doc_id: int
    title: str
    source: str
    source_type: str
    snippet: str
    fetched_at: str
    score: float = 0.0
    tags: tuple[str, ...] = ()
    version: int = 1
    is_current: bool = True
    content_hash: str = ""
    supersedes_doc_id: int | None = None
    # 读时复验结果：content_hash 全文重算 + provenance 覆盖
    # title/summary 等比对一致才 True；False 引用须标注未验证。
    verified: bool = True

    @property
    def ref_id(self) -> str:
        """检索评估/引用溯源用的稳定引用 ID。"""
        return f"knowledge:{self.doc_id}"

    def citation(self, index: int) -> str:
        mark = "" if self.is_current else "（历史版）"
        if not self.verified:
            mark += "（未验证）"
        digest = (f" #{self.content_hash[:8]}"
                  if self.content_hash else "")
        return (f"[{index}] {_sanitize_inline(self.title) or '（无标题）'}"
                f" — {_sanitize_inline(self.source)} "
                f"v{self.version}{mark}{digest}")

    def to_dict(self) -> dict:
        return {
            "doc_id": self.doc_id, "title": self.title,
            "source": self.source, "source_type": self.source_type,
            "snippet": self.snippet, "fetched_at": self.fetched_at,
            "score": self.score, "tags": list(self.tags),
            "version": self.version, "is_current": self.is_current,
            "content_hash": self.content_hash,
            "supersedes_doc_id": self.supersedes_doc_id,
            "verified": self.verified,
            "ref_id": self.ref_id,
        }


def _sanitize_inline(value: Any) -> str:
    """引用/单行展示净化：控制/格式字符替换为空格并折叠空白。"""
    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        ch if unicodedata.category(ch)[0] != "C" else " "
        for ch in value)
    return " ".join(cleaned.split())


def _reject_controls(value: str, field_name: str, *,
                     allow_newline: bool = False) -> None:
    for ch in value:
        if allow_newline and ch in ("\n", "\t"):
            continue
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs") \
                or ch in ("\u2028", "\u2029", "\ufeff"):
            raise ValueError(
                f"{field_name} must not contain control characters")


def _provenance_hash(*, title: Any, source: Any, source_type: Any,
                     summary: Any, content_hash: Any) -> str:
    """溯源哈希：覆盖标题/来源/类型/摘要/内容哈希，防展示篡改。"""
    payload = {"title": title, "source": source,
               "source_type": source_type, "summary": summary,
               "content_hash": content_hash}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_stamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _tokens(query: str) -> list[str]:
    tokens = _TOKEN_RE.findall((query or "").casefold())
    # 中文双字组提升相关性；单字保留兜底。
    han = [t for t in tokens if len(t) == 1 and "一" <= t <= "鿿"]
    bigrams = [a + b for a, b in zip(han, han[1:])]
    seen: list[str] = []
    for token in tokens + bigrams:
        if token not in seen:
            seen.append(token)
    return seen[:32]


class KnowledgeBase:
    """本地知识库（SQLite + FTS5/LIKE 降级）。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._semantic_cache: tuple | None = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_docs (
                    doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    supersedes_doc_id INTEGER,
                    is_current INTEGER NOT NULL DEFAULT 1,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    provenance_hash TEXT,
                    UNIQUE(source, source_type, content_hash))
            """)
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(knowledge_docs)")}
            if "tags_json" not in columns:
                db.execute(
                    "ALTER TABLE knowledge_docs ADD COLUMN tags_json "
                    "TEXT NOT NULL DEFAULT '[]'")
            migrated = False
            for column, ddl in (
                    ("version", "INTEGER NOT NULL DEFAULT 1"),
                    ("supersedes_doc_id", "INTEGER"),
                    ("is_current", "INTEGER NOT NULL DEFAULT 1")):
                if column not in columns:
                    db.execute(
                        "ALTER TABLE knowledge_docs ADD COLUMN "
                        f"{column} {ddl}")
                    migrated = True
            if migrated:
                self._backfill_versions(db)
            if "provenance_hash" not in columns:
                db.execute(
                    "ALTER TABLE knowledge_docs ADD COLUMN "
                    "provenance_hash TEXT")
                # 列新建时一次性回填溯源哈希（迁移口径：回填前
                # 篡改不可追溯）；此后 NULL 行读时标记未验证，
                # 不再回填洗白。
                self._backfill_provenance(db)
            self._migrate_unique_key(db)
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_source "
                "ON knowledge_docs(source, source_type, is_current)")
            # R2 索引：当前版列表/语义语料按 fetched_at 倒序
            # 取最新 N（recent/list/semantic 共用口径）。
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_current_recent "
                "ON knowledge_docs(is_current, fetched_at DESC, "
                "doc_id DESC)")
            self.fts_available = self._ensure_fts(db)
            db.commit()

    @staticmethod
    def _backfill_versions(db: sqlite3.Connection) -> None:
        """旧库迁移：按入库顺序为同 (source, source_type) 编号版本。

        每组最高 doc_id 为当前版，其余为历史版；supersedes
        指向同组前一版。只在加列迁移时跑一次，之后由 add()
        维护（含同内容回退时当前版切换，不被迁移口径覆盖）。
        """
        rows = db.execute(
            "SELECT doc_id, source, source_type FROM knowledge_docs "
            "ORDER BY source, source_type, doc_id").fetchall()
        per_group: dict[tuple[str, str], list[int]] = {}
        for doc_id, source, source_type in rows:
            if isinstance(source, str) \
                    and isinstance(source_type, str):
                per_group.setdefault(
                    (source, source_type), []).append(int(doc_id))
        for doc_ids in per_group.values():
            for index, doc_id in enumerate(doc_ids):
                db.execute(
                    "UPDATE knowledge_docs SET version=?, "
                    "supersedes_doc_id=?, is_current=? WHERE doc_id=?",
                    (index + 1,
                     doc_ids[index - 1] if index else None,
                     1 if index == len(doc_ids) - 1 else 0,
                     doc_id))

    @staticmethod
    def _backfill_provenance(db: sqlite3.Connection) -> None:
        rows = db.execute(
            "SELECT doc_id, title, source, source_type, summary, "
            "content_hash FROM knowledge_docs").fetchall()
        for doc_id, title, source, source_type, summary, digest in rows:
            db.execute(
                "UPDATE knowledge_docs SET provenance_hash=? "
                "WHERE doc_id=?",
                (_provenance_hash(
                    title=title, source=source,
                    source_type=source_type, summary=summary,
                    content_hash=digest), doc_id))

    @staticmethod
    def _migrate_unique_key(db: sqlite3.Connection) -> None:
        """唯一键迁移：UNIQUE(source, content_hash) -> 含 source_type。

        旧唯一键下同 source 同内容不同 source_type 会互相覆盖
        版本身份；重建表保留 doc_id（FTS rowid 不变）。旧键
        已保证 (source, content_hash) 唯一，故新键无重复冲突。
        """
        needs = False
        for index in db.execute(
                "PRAGMA index_list(knowledge_docs)").fetchall():
            # index_list: seq, name, unique, origin, partial
            if not index[2]:
                continue
            cols = [r[2] for r in db.execute(
                f"PRAGMA index_info({index[1]})")]
            if cols == ["source", "content_hash"]:
                needs = True
            if cols == ["source", "source_type", "content_hash"]:
                return
        if not needs:
            return
        db.execute("""
            CREATE TABLE knowledge_docs_new (
                doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                source TEXT NOT NULL,
                source_type TEXT NOT NULL,
                content TEXT NOT NULL,
                summary TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                supersedes_doc_id INTEGER,
                is_current INTEGER NOT NULL DEFAULT 1,
                tags_json TEXT NOT NULL DEFAULT '[]',
                provenance_hash TEXT,
                UNIQUE(source, source_type, content_hash))""")
        db.execute(
            "INSERT INTO knowledge_docs_new(doc_id,title,source,"
            "source_type,content,summary,content_hash,fetched_at,"
            "version,supersedes_doc_id,is_current,tags_json,"
            "provenance_hash) SELECT doc_id,title,source,source_type,"
            "content,summary,content_hash,fetched_at,version,"
            "supersedes_doc_id,is_current,tags_json,provenance_hash "
            "FROM knowledge_docs")
        db.execute("DROP TABLE knowledge_docs")
        db.execute(
            "ALTER TABLE knowledge_docs_new RENAME TO knowledge_docs")

    @staticmethod
    def _ensure_fts(db: sqlite3.Connection) -> bool:
        try:
            db.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts
                USING fts5(title, content, tokenize='unicode61')
            """)
            return True
        except sqlite3.Error:
            return False

    # ---------------------------------------------------------- 入库
    def add(self, *, title: str, source: str, content: str,
            source_type: str = "manual", summary: str = "",
            fetched_at: str | None = None,
            allow_rollback: bool = False) -> int:
        """入库一条知识，返回 doc_id；同 (source, source_type) 去重。

        同内容命中历史版时切回当前版须 fetched_at 不早于当前版，
        或显式 allow_rollback=True；否则保持当前版不变（防旧
        抓取回滚）。超长内容拒绝，不截断哈希。
        """
        if not isinstance(source_type, str) \
                or source_type not in _SOURCE_TYPES:
            raise ValueError(f"source_type must be one of {_SOURCE_TYPES}")
        if type(allow_rollback) is not bool:
            raise ValueError("allow_rollback must be bool")
        if not isinstance(source, str) or not source.strip() \
                or len(source) > 2048:
            raise ValueError("source is required (URL or document label)")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must not be empty")
        if len(content) > MAX_CONTENT_CHARS:
            raise ValueError(
                f"content exceeds {MAX_CONTENT_CHARS} chars; "
                "refusing to truncate before hashing")
        if title is not None and not isinstance(title, str):
            raise ValueError("title must be a string")
        if summary is not None and not isinstance(summary, str):
            raise ValueError("summary must be a string")
        _reject_controls(title or "", "title")
        _reject_controls(summary or "", "summary",
                         allow_newline=True)
        stamp_dt = datetime.now(timezone.utc)
        if fetched_at is not None:
            if not isinstance(fetched_at, str) \
                    or not fetched_at.strip() or len(fetched_at) > 64:
                raise ValueError("fetched_at must be a bounded string")
            parsed = _parse_stamp(fetched_at)
            if parsed is None:
                raise ValueError("fetched_at must be ISO-8601")
            if parsed > datetime.now(timezone.utc) + timedelta(days=1):
                raise ValueError("fetched_at must not be in the future")
            stamp_dt = parsed
        _reject_controls(source, "source")
        if source_type == "web" and not source.strip().startswith(
                ("https://", "http://")):
            raise ValueError("web source must be a URL")
        title = (title or "").strip()[:MAX_TITLE_CHARS]
        # 入库自动摘要（规则抽取）+ 关键词标签；显式 summary 优先。
        summary = (summary or summarize_text(
            content, max_chars=500))[:2000]
        tags = extract_keywords(f"{title}\n{content}", limit=8)
        tags_json = json.dumps(tags, ensure_ascii=False)
        stamp = fetched_at or stamp_dt.isoformat()
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        provenance = _provenance_hash(
            title=title, source=source.strip(),
            source_type=source_type, summary=summary,
            content_hash=digest)
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None, timeout=30)) as db:
            # 写事务串行化去重检查+插入：并发同文档不撞 UNIQUE。
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT doc_id, is_current, fetched_at "
                    "FROM knowledge_docs WHERE source=? "
                    "AND source_type=? AND content_hash=?",
                    (source.strip(), source_type, digest)).fetchone()
                if row is not None:
                    # Dedupe hit: 不覆盖 title/summary（防再入库
                    # 毒化展示摘要）；版本号保持首次序号。
                    doc_id = int(row[0])
                    if row[1]:
                        existing = _parse_stamp(row[2])
                        if existing is None or stamp_dt >= existing:
                            db.execute(
                                "UPDATE knowledge_docs "
                                "SET fetched_at=? WHERE doc_id=?",
                                (stamp, doc_id))
                    else:
                        current = db.execute(
                            "SELECT fetched_at FROM knowledge_docs "
                            "WHERE source=? AND source_type=? "
                            "AND is_current=1 ORDER BY version DESC, "
                            "doc_id DESC LIMIT 1",
                            (source.strip(), source_type)).fetchone()
                        current_dt = _parse_stamp(current[0]) \
                            if current else None
                        can_switch = allow_rollback or current is None \
                            or (current_dt is not None
                                and stamp_dt >= current_dt)
                        if can_switch:
                            db.execute(
                                "UPDATE knowledge_docs "
                                "SET is_current=0 WHERE source=? "
                                "AND source_type=?",
                                (source.strip(), source_type))
                            db.execute(
                                "UPDATE knowledge_docs "
                                "SET fetched_at=?, is_current=1 "
                                "WHERE doc_id=?", (stamp, doc_id))
                        # 否则 fetched_at 早于当前版：不回滚、
                        # 不改时间戳，保持现行版。
                else:
                    previous = db.execute(
                        "SELECT doc_id, version FROM knowledge_docs "
                        "WHERE source=? AND source_type=? "
                        "ORDER BY version DESC, doc_id DESC LIMIT 1",
                        (source.strip(), source_type)).fetchone()
                    version = int(previous[1]) + 1 if previous else 1
                    supersedes = int(previous[0]) if previous else None
                    db.execute(
                        "UPDATE knowledge_docs SET is_current=0 "
                        "WHERE source=? AND source_type=?",
                        (source.strip(), source_type))
                    cursor = db.execute(
                        "INSERT INTO knowledge_docs "
                        "(title, source, source_type, content, summary, "
                        "content_hash, fetched_at, tags_json, version, "
                        "supersedes_doc_id, is_current, "
                        "provenance_hash) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,1,?)",
                        (title, source.strip(), source_type, content,
                         summary, digest, stamp, tags_json, version,
                         supersedes, provenance))
                    doc_id = int(cursor.lastrowid)
                    if self.fts_available:
                        try:
                            db.execute(
                                "INSERT INTO knowledge_fts(rowid, "
                                "title, content) VALUES (?,?,?)",
                                (doc_id, title, content))
                        except sqlite3.Error:
                            self.fts_available = False
                db.commit()
            except BaseException:
                try:
                    db.rollback()
                except sqlite3.Error:
                    pass
                raise
        self._semantic_cache = None
        return doc_id

    def add_fetch_result(self, result: Any, *,
                         allow_rollback: bool = False) -> int:
        """把 web_fetch.FetchResult 入库（来源=最终 URL）。"""
        return self.add(
            title=result.title, source=result.final_url,
            content=result.text, source_type="web",
            summary=result.summary, fetched_at=result.fetched_at,
            allow_rollback=allow_rollback)

    def add_document(self, *, title: str, source_label: str,
                     content: str,
                     allow_rollback: bool = False) -> int:
        return self.add(title=title, source=source_label,
                        content=content, source_type="document",
                        allow_rollback=allow_rollback)

    # ---------------------------------------------------------- 检索
    @staticmethod
    def _version_fields(row: Any) -> dict:
        """从行里安全提取版本溯源字段（旧库/坏行降级 v1 当前版）。"""
        def _get(key: str) -> Any:
            try:
                return row[key]
            except (KeyError, IndexError, TypeError):
                return None
        version = _get("version")
        supersedes = _get("supersedes_doc_id")
        digest = _get("content_hash")
        return {
            "version": version if type(version) is int
            and version >= 1 else 1,
            "is_current": _get("is_current") != 0,
            "content_hash": digest if isinstance(digest, str)
            else "",
            "supersedes_doc_id": supersedes
            if type(supersedes) is int and supersedes >= 1 else None,
        }

    @staticmethod
    def _row_verified(row: dict) -> bool:
        """全文重算 content_hash + provenance 覆盖比对。"""
        content = row.get("content")
        digest = row.get("content_hash")
        provenance = row.get("provenance_hash")
        if not isinstance(content, str) \
                or not isinstance(digest, str) \
                or not isinstance(provenance, str):
            return False
        if hashlib.sha256(content.encode("utf-8")).hexdigest() \
                != digest:
            return False
        return provenance == _provenance_hash(
            title=row.get("title"), source=row.get("source"),
            source_type=row.get("source_type"),
            summary=row.get("summary"), content_hash=digest)

    def _attach_verification(
            self, hits: list[KnowledgeHit]) -> list[KnowledgeHit]:
        """对命中行全文复验并标记 verified（不符不剔除、标未验证）。"""
        if not hits:
            return hits
        ids = [hit.doc_id for hit in hits]
        verified: dict[int, bool] = {}
        try:
            with closing(sqlite3.connect(self.db_path)) as db:
                db.row_factory = sqlite3.Row
                columns = {row[1] for row in db.execute(
                    "PRAGMA table_info(knowledge_docs)")}
                provenance_expr = ("provenance_hash"
                                   if "provenance_hash" in columns
                                   else "NULL AS provenance_hash")
                placeholders = ",".join("?" for _ in ids)
                for row in db.execute(
                        "SELECT doc_id, title, source, source_type, "
                        "content, summary, content_hash, "
                        f"{provenance_expr} FROM knowledge_docs "
                        f"WHERE doc_id IN ({placeholders})", ids):
                    verified[int(row["doc_id"])] = \
                        self._row_verified(dict(row))
        except sqlite3.Error:
            verified = {}
        return [replace(hit, verified=verified.get(hit.doc_id, False))
                for hit in hits]

    def search(self, query: str, *, limit: int = 5,
               include_history: bool = False) -> list[KnowledgeHit]:
        """关键词检索；默认只看每来源当前版，历史版须显式包含。"""
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if type(include_history) is not bool:
            raise ValueError("include_history must be bool")
        tokens = _tokens(query)
        if not tokens:
            return []
        hits: list[KnowledgeHit] = []
        if self.fts_available:
            hits = self._search_fts(tokens, limit, include_history)
        if not hits:
            hits = self._search_like(tokens, limit, include_history)
        return self._attach_verification(hits)

    def _search_fts(self, tokens: list[str], limit: int,
                    include_history: bool = False) -> list[KnowledgeHit]:
        match = " OR ".join(
            '"' + token.replace('"', "") + '"' for token in tokens)
        current_clause = "" if include_history \
            else " AND d.is_current=1"
        try:
            with closing(sqlite3.connect(self.db_path)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute(
                    "SELECT d.doc_id, d.title, d.source, d.source_type, "
                    "d.summary, d.fetched_at, d.version, d.is_current, "
                    "d.content_hash, d.supersedes_doc_id, "
                    "bm25(knowledge_fts) AS rank "
                    "FROM knowledge_fts JOIN knowledge_docs d "
                    "ON d.doc_id = knowledge_fts.rowid "
                    f"WHERE knowledge_fts MATCH ?{current_clause} "
                    "ORDER BY rank LIMIT ?", (match, limit)).fetchall()
        except sqlite3.Error:
            self.fts_available = False
            return []
        return [KnowledgeHit(
            doc_id=r["doc_id"], title=r["title"], source=r["source"],
            source_type=r["source_type"],
            snippet=(r["summary"] or "")[:500]
            if isinstance(r["summary"], str) else "",
            fetched_at=r["fetched_at"], score=-float(r["rank"]),
            **self._version_fields(r))
            for r in rows]

    def _search_like(self, tokens: list[str], limit: int,
                     include_history: bool = False) -> list[KnowledgeHit]:
        scored: list[KnowledgeHit] = []
        current_clause = "" if include_history \
            else "WHERE is_current=1 "
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            # Bounded fallback scan: newest rows only, truncated
            # content, so a huge/corrupt DB cannot exhaust memory.
            rows = db.execute(
                "SELECT doc_id, title, source, source_type, "
                "substr(content, 1, ?) AS content, "
                "substr(summary, 1, 500) AS summary, fetched_at, "
                "version, is_current, content_hash, "
                "supersedes_doc_id FROM knowledge_docs "
                f"{current_clause}"
                "ORDER BY fetched_at DESC, doc_id DESC LIMIT ?",
                (MAX_LIKE_CONTENT_CHARS, MAX_LIKE_SCAN_ROWS)).fetchall()
        for row in rows:
            if not isinstance(row["title"], str) \
                    or not isinstance(row["content"], str):
                continue  # corrupt row: skip, never sink the search
            haystack = f"{row['title']}\n{row['content']}".casefold()
            score = sum(haystack.count(token) for token in tokens)
            if score:
                summary = row["summary"] \
                    if isinstance(row["summary"], str) else ""
                scored.append(KnowledgeHit(
                    doc_id=row["doc_id"], title=row["title"],
                    source=row["source"],
                    source_type=row["source_type"],
                    snippet=summary[:500],
                    fetched_at=row["fetched_at"], score=float(score),
                    **self._version_fields(row)))
        scored.sort(key=lambda hit: (-hit.score, hit.doc_id))
        return scored[:limit]

    # ------------------------------------------------------ 语义检索
    @staticmethod
    def _decode_tags(raw: Any) -> tuple[str, ...]:
        try:
            tags = json.loads(raw) if isinstance(raw, str) else []
        except (ValueError, RecursionError):
            return ()
        if not isinstance(tags, list):
            return ()
        return tuple(t[:64] for t in tags
                     if isinstance(t, str) and t)[:16]

    def _semantic_rows(self, *, include_history: bool = False,
                       include_doc_id: int | None = None) -> list[dict]:
        """有界加载语义索引语料；坏行跳过，旧库无 tags 列降级。

        默认只加载当前版；include_doc_id 保证相关推荐的目标
        文档（哪怕是历史版）也在语料内。
        """
        try:
            with closing(sqlite3.connect(self.db_path)) as db:
                db.row_factory = sqlite3.Row
                columns = {row[1] for row in db.execute(
                    "PRAGMA table_info(knowledge_docs)")}
                tags_expr = ("substr(tags_json, 1, 2000) AS tags_json"
                             if "tags_json" in columns
                             else "'[]' AS tags_json")
                version_expr = (
                    "version, is_current, content_hash, "
                    "supersedes_doc_id"
                    if "version" in columns else
                    "1 AS version, 1 AS is_current, "
                    "content_hash, NULL AS supersedes_doc_id")
                if include_history:
                    where, params = "", ()
                elif include_doc_id is not None:
                    where = "WHERE is_current=1 OR doc_id=? "
                    params = (include_doc_id,)
                else:
                    where, params = "WHERE is_current=1 ", ()
                rows = db.execute(
                    "SELECT doc_id, substr(title,1,300) AS title, "
                    "substr(source,1,500) AS source, source_type, "
                    "substr(content, 1, ?) AS content, "
                    "substr(summary, 1, 500) AS summary, fetched_at, "
                    f"{tags_expr}, {version_expr} FROM knowledge_docs "
                    f"{where}"
                    "ORDER BY fetched_at DESC, doc_id DESC LIMIT ?",
                    (MAX_LIKE_CONTENT_CHARS, *params,
                     MAX_LIKE_SCAN_ROWS * 2)
                ).fetchall()
        except sqlite3.Error:
            return []
        docs = []
        for row in rows:
            if not isinstance(row["content"], str) \
                    or not isinstance(row["title"], str):
                continue
            docs.append(dict(row))
        return docs

    @staticmethod
    def _doc_text(row: dict) -> str:
        tags = KnowledgeBase._decode_tags(row.get("tags_json"))
        # 标题/标签加权重复，提升主题匹配。
        return (f"{row['title']} {row['title']} "
                f"{' '.join(tags)} {row['content']}")

    def _hit_from_row(self, row: dict, score: float) -> KnowledgeHit:
        summary = row["summary"] \
            if isinstance(row.get("summary"), str) else ""
        return KnowledgeHit(
            doc_id=row["doc_id"], title=row["title"],
            source=row["source"], source_type=row["source_type"],
            snippet=summary[:500], fetched_at=row["fetched_at"],
            score=float(score),
            tags=self._decode_tags(row.get("tags_json")),
            **self._version_fields(row))

    def semantic_search(self, query: str, *, limit: int = 5,
                        min_score: float = 0.02,
                        include_history: bool = False
                        ) -> list[KnowledgeHit]:
        """TF-IDF 语义检索；无语义命中时降级关键词检索。

        默认只看当前版，历史版须显式 include_history。
        """
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if type(include_history) is not bool:
            raise ValueError("include_history must be bool")
        if not query.strip():
            return []
        rows, index, by_id = self._semantic_index(
            include_history=include_history)
        if rows and index is not None:
            hits = [self._hit_from_row(by_id[doc_id], score)
                    for doc_id, score in index.query(
                        query, limit=limit, min_score=min_score)]
            if hits:
                return self._attach_verification(hits)
        return self.search(query, limit=limit,
                           include_history=include_history)

    def _semantic_index(self, *, include_history: bool = False):
        """语义索引构建一次复用（评估多查询不重建）。

        缓存键含 DB 文件 mtime/size，add() 主动失效；外部写入
        改变文件状态后自动重建。
        """
        try:
            info = self.db_path.stat()
            stat_key = (info.st_mtime_ns, info.st_size)
        except OSError:
            stat_key = None
        cache = self._semantic_cache
        if cache is not None and cache[0] == include_history \
                and cache[1] == stat_key and stat_key is not None:
            return cache[2], cache[3], cache[4]
        rows = self._semantic_rows(include_history=include_history)
        index = TfidfIndex(
            [(row["doc_id"], self._doc_text(row)) for row in rows]) \
            if rows else None
        by_id = {row["doc_id"]: row for row in rows}
        self._semantic_cache = (
            include_history, stat_key, rows, index, by_id)
        return rows, index, by_id

    def related(self, doc_id: int, *, limit: int = 5,
                min_score: float = 0.02,
                include_history: bool = False) -> list[KnowledgeHit]:
        """相关文档推荐：与指定文档语义最相似的其他文档。

        默认只推荐当前版；目标本身是历史版时仍可作参照。
        """
        if type(doc_id) is not int or doc_id < 1:
            raise ValueError("doc_id must be a positive int")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if type(include_history) is not bool:
            raise ValueError("include_history must be bool")
        rows = self._semantic_rows(
            include_history=include_history,
            include_doc_id=doc_id)
        if not rows:
            return []
        index = TfidfIndex(
            [(row["doc_id"], self._doc_text(row)) for row in rows])
        by_id = {row["doc_id"]: row for row in rows}
        return self._attach_verification(
            [self._hit_from_row(by_id[other_id], score)
             for other_id, score in index.similar_to(
                 doc_id, limit=limit, min_score=min_score)])

    def get(self, doc_id: int) -> dict | None:
        """单文档溯源详情（含历史版）：版本/哈希/取代链/复验。

        直查 doc_id（不扫语义语料）；verified 为全文哈希 +
        provenance 复算结果。
        """
        if type(doc_id) is not int or doc_id < 1:
            raise ValueError("doc_id must be a positive int")
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(knowledge_docs)")}
            if not columns:
                return None
            tags_expr = ("substr(tags_json, 1, 2000) AS tags_json"
                         if "tags_json" in columns
                         else "'[]' AS tags_json")
            version_expr = (
                "version, is_current, supersedes_doc_id"
                if "version" in columns else
                "1 AS version, 1 AS is_current, "
                "NULL AS supersedes_doc_id")
            provenance_expr = ("provenance_hash"
                               if "provenance_hash" in columns
                               else "NULL AS provenance_hash")
            row = db.execute(
                "SELECT doc_id, title, source, source_type, content, "
                "summary, content_hash, fetched_at, "
                f"{tags_expr}, {version_expr}, {provenance_expr} "
                "FROM knowledge_docs WHERE doc_id=?",
                (doc_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        fields = self._version_fields(row)
        return {
            "doc_id": data["doc_id"],
            "title": (data["title"][:MAX_TITLE_CHARS]
                      if isinstance(data["title"], str)
                      else data["title"]),
            "source": data["source"],
            "source_type": data["source_type"],
            "summary": (data["summary"][:2000]
                        if isinstance(data["summary"], str)
                        else data["summary"]),
            "tags": list(self._decode_tags(data.get("tags_json"))),
            "fetched_at": data["fetched_at"],
            "ref_id": f"knowledge:{data['doc_id']}",
            "verified": self._row_verified(data),
            **fields}

    def history(self, *, doc_id: int | None = None,
                source: str | None = None,
                source_type: str | None = None,
                limit: int = 50, offset: int = 0) -> list[dict]:
        """某 (source, source_type) 的版本链（旧→新），溯源用。

        以 doc_id 定位其来源+类型，或直接给 source（可再给
        source_type 收窄）；分页 offset/limit，当前版必含
        （不在本页时追加到页尾，长度可为 limit+每组当前版数）。
        每项含版本/当前标记/哈希/取代对象/抓取时间/摘要/复验。
        """
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("limit must be within [1, 200]")
        if type(offset) is not int or not 0 <= offset <= 100_000:
            raise ValueError("offset must be within [0, 100000]")
        if doc_id is not None and (type(doc_id) is not int
                                   or doc_id < 1):
            raise ValueError("doc_id must be a positive int")
        if source is not None and (not isinstance(source, str)
                                   or not source.strip()
                                   or len(source) > 2048):
            raise ValueError("source must be a bounded string")
        if source_type is not None and source_type not in _SOURCE_TYPES:
            raise ValueError(
                f"source_type must be one of {_SOURCE_TYPES}")
        if doc_id is None and source is None:
            raise ValueError("doc_id or source is required")
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(knowledge_docs)")}
            provenance_expr = ("provenance_hash"
                               if "provenance_hash" in columns
                               else "NULL AS provenance_hash")
            if source is None:
                row = db.execute(
                    "SELECT source, source_type FROM knowledge_docs "
                    "WHERE doc_id=?", (doc_id,)).fetchone()
                if row is None:
                    return []
                source, source_type = row["source"], row["source_type"]
            where = "WHERE source=?"
            params: list = [source.strip()]
            if source_type is not None:
                where += " AND source_type=?"
                params.append(source_type)
            # 复验需原始 title/summary/content 全字段，展示
            # 截断在组装时做，不在 SQL 里截。
            select = (
                "SELECT doc_id, title, source, source_type, content, "
                "summary, fetched_at, version, is_current, "
                f"content_hash, supersedes_doc_id, {provenance_expr} "
                "FROM knowledge_docs ")
            rows = db.execute(
                select + where
                + " ORDER BY source_type, version, doc_id "
                "LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
            currents = db.execute(
                select + where + " AND is_current=1 "
                "ORDER BY source_type, version, doc_id",
                params).fetchall()
        seen = {row["doc_id"] for row in rows}
        ordered = list(rows) + [row for row in currents
                                if row["doc_id"] not in seen]
        chain = []
        for row in ordered:
            data = dict(row)
            item = {
                "doc_id": data["doc_id"],
                "title": (data["title"][:300]
                          if isinstance(data["title"], str)
                          else data["title"]),
                "source": data["source"],
                "source_type": data["source_type"],
                "summary": (data["summary"][:500]
                            if isinstance(data["summary"], str)
                            else data["summary"]),
                "fetched_at": data["fetched_at"],
                "verified": self._row_verified(data),
                "ref_id": f"knowledge:{data['doc_id']}",
            }
            item.update(self._version_fields(row))
            chain.append(item)
        return chain

    # ---------------------------------------------------------- 统计
    def count(self) -> int:
        """全部版本总数（含历史版）。"""
        with closing(sqlite3.connect(self.db_path)) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM knowledge_docs").fetchone()[0])

    def current_count(self) -> int:
        """当前版文档数（每来源至多一份）。"""
        with closing(sqlite3.connect(self.db_path)) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM knowledge_docs "
                "WHERE is_current=1").fetchone()[0])

    def recent(self, limit: int = 5,
               *, include_history: bool = False) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if type(include_history) is not bool:
            raise ValueError("include_history must be bool")
        where = "" if include_history else "WHERE is_current=1 "
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(r) for r in db.execute(
                "SELECT doc_id, title, source, source_type, "
                "fetched_at, version, is_current, content_hash "
                f"FROM knowledge_docs {where}"
                "ORDER BY fetched_at DESC, doc_id DESC LIMIT ?",
                (limit,))]
        for row in rows:
            row["is_current"] = row.get("is_current") != 0
        return rows


def knowledge_stats(data_dir: Path) -> dict:
    """仪表盘只读统计；DB 缺失/损坏优雅降级，不创建文件。"""
    db_path = Path(data_dir) / "knowledge.sqlite3"
    if not db_path.is_file():
        return {"available": False, "count": 0, "current_count": 0,
                "recent": [], "fts_available": None}
    try:
        with closing(sqlite3.connect(
                db_path.resolve().as_uri() + "?mode=ro",
                uri=True)) as db:
            db.row_factory = sqlite3.Row
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(knowledge_docs)")}
            version_expr = ("version, is_current"
                            if "version" in columns else
                            "1 AS version, 1 AS is_current")
            count = int(db.execute(
                "SELECT COUNT(*) FROM knowledge_docs").fetchone()[0])
            current = int(db.execute(
                "SELECT COUNT(*) FROM knowledge_docs "
                "WHERE is_current=1").fetchone()[0]) \
                if "is_current" in columns else count
            recent_where = ("WHERE is_current=1 "
                            if "is_current" in columns else "")
            recent = [dict(r) for r in db.execute(
                "SELECT doc_id, title, source, source_type, "
                f"fetched_at, {version_expr} FROM knowledge_docs "
                f"{recent_where}"
                "ORDER BY fetched_at DESC, doc_id DESC LIMIT 5")]
            for row in recent:
                row["is_current"] = row.get("is_current") != 0
            fts = db.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE name='knowledge_fts'").fetchone()[0] > 0
    except sqlite3.Error as exc:
        return {"available": False, "count": 0, "current_count": 0,
                "recent": [], "fts_available": None,
                "error": type(exc).__name__}
    return {"available": True, "count": count,
            "current_count": current, "recent": recent,
            "fts_available": bool(fts)}
