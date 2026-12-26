"""知识库：抓取/文档内容入库 + 全文检索 + 来源标注（全本地）。

- 存储：SQLite ``data/knowledge.sqlite3``，文档表保存标题/来源
  URL 或文档标签/来源类型/正文/摘要/抓取时间/内容哈希；
  同来源同哈希重复入库只更新时间，不产生副本。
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
from contextlib import closing
from dataclasses import dataclass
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

    def citation(self, index: int) -> str:
        return f"[{index}] {self.title or '（无标题）'} — {self.source}"

    def to_dict(self) -> dict:
        return {
            "doc_id": self.doc_id, "title": self.title,
            "source": self.source, "source_type": self.source_type,
            "snippet": self.snippet, "fetched_at": self.fetched_at,
            "score": self.score, "tags": list(self.tags),
        }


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
                    UNIQUE(source, content_hash))
            """)
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(knowledge_docs)")}
            if "tags_json" not in columns:
                db.execute(
                    "ALTER TABLE knowledge_docs ADD COLUMN tags_json "
                    "TEXT NOT NULL DEFAULT '[]'")
            self.fts_available = self._ensure_fts(db)
            db.commit()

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
            fetched_at: str | None = None) -> int:
        """入库一条知识，返回 doc_id；同来源同内容去重。"""
        if not isinstance(source_type, str) \
                or source_type not in _SOURCE_TYPES:
            raise ValueError(f"source_type must be one of {_SOURCE_TYPES}")
        if not isinstance(source, str) or not source.strip() \
                or len(source) > 2048:
            raise ValueError("source is required (URL or document label)")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must not be empty")
        if title is not None and not isinstance(title, str):
            raise ValueError("title must be a string")
        if summary is not None and not isinstance(summary, str):
            raise ValueError("summary must be a string")
        if fetched_at is not None:
            if not isinstance(fetched_at, str) \
                    or not fetched_at.strip() or len(fetched_at) > 64:
                raise ValueError("fetched_at must be a bounded string")
            try:
                parsed = datetime.fromisoformat(
                    fetched_at.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(
                    "fetched_at must be ISO-8601") from None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed > datetime.now(timezone.utc) + timedelta(days=1):
                raise ValueError("fetched_at must not be in the future")
        if any(ord(ch) < 32 for ch in source):
            raise ValueError("source must not contain control characters")
        if source_type == "web" and not source.strip().startswith(
                ("https://", "http://")):
            raise ValueError("web source must be a URL")
        content = content[:MAX_CONTENT_CHARS]
        title = (title or "").strip()[:MAX_TITLE_CHARS]
        # 入库自动摘要（规则抽取）+ 关键词标签；显式 summary 优先。
        summary = (summary or summarize_text(
            content, max_chars=500))[:2000]
        tags = extract_keywords(f"{title}\n{content}", limit=8)
        tags_json = json.dumps(tags, ensure_ascii=False)
        stamp = fetched_at or datetime.now(timezone.utc).isoformat()
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None, timeout=30)) as db:
            # 写事务串行化去重检查+插入：并发同文档不撞 UNIQUE。
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT doc_id FROM knowledge_docs "
                "WHERE source=? AND content_hash=?",
                (source.strip(), digest)).fetchone()
            if row is not None:
                # Dedupe hit: refresh stamp only. Overwriting
                # title/summary here would let a re-add poison the
                # displayed summary without changing content.
                db.execute(
                    "UPDATE knowledge_docs SET fetched_at=? "
                    "WHERE doc_id=?", (stamp, row[0]))
                doc_id = int(row[0])
            else:
                cursor = db.execute(
                    "INSERT INTO knowledge_docs "
                    "(title, source, source_type, content, summary, "
                    "content_hash, fetched_at, tags_json) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (title, source.strip(), source_type, content,
                     summary, digest, stamp, tags_json))
                doc_id = int(cursor.lastrowid)
                if self.fts_available:
                    try:
                        db.execute(
                            "INSERT INTO knowledge_fts(rowid, title, "
                            "content) VALUES (?,?,?)",
                            (doc_id, title, content))
                    except sqlite3.Error:
                        self.fts_available = False
            db.commit()
        return doc_id

    def add_fetch_result(self, result: Any) -> int:
        """把 web_fetch.FetchResult 入库（来源=最终 URL）。"""
        return self.add(
            title=result.title, source=result.final_url,
            content=result.text, source_type="web",
            summary=result.summary, fetched_at=result.fetched_at)

    def add_document(self, *, title: str, source_label: str,
                     content: str) -> int:
        return self.add(title=title, source=source_label,
                        content=content, source_type="document")

    # ---------------------------------------------------------- 检索
    def search(self, query: str, *, limit: int = 5) -> list[KnowledgeHit]:
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        tokens = _tokens(query)
        if not tokens:
            return []
        hits: list[KnowledgeHit] = []
        if self.fts_available:
            hits = self._search_fts(tokens, limit)
        if not hits:
            hits = self._search_like(tokens, limit)
        return hits

    def _search_fts(self, tokens: list[str],
                    limit: int) -> list[KnowledgeHit]:
        match = " OR ".join(
            '"' + token.replace('"', "") + '"' for token in tokens)
        try:
            with closing(sqlite3.connect(self.db_path)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute(
                    "SELECT d.doc_id, d.title, d.source, d.source_type, "
                    "d.summary, d.fetched_at, bm25(knowledge_fts) AS rank "
                    "FROM knowledge_fts JOIN knowledge_docs d "
                    "ON d.doc_id = knowledge_fts.rowid "
                    "WHERE knowledge_fts MATCH ? "
                    "ORDER BY rank LIMIT ?", (match, limit)).fetchall()
        except sqlite3.Error:
            self.fts_available = False
            return []
        return [KnowledgeHit(
            doc_id=r["doc_id"], title=r["title"], source=r["source"],
            source_type=r["source_type"], snippet=r["summary"][:500],
            fetched_at=r["fetched_at"], score=-float(r["rank"]))
            for r in rows]

    def _search_like(self, tokens: list[str],
                     limit: int) -> list[KnowledgeHit]:
        scored: list[KnowledgeHit] = []
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            # Bounded fallback scan: newest rows only, truncated
            # content, so a huge/corrupt DB cannot exhaust memory.
            rows = db.execute(
                "SELECT doc_id, title, source, source_type, "
                "substr(content, 1, ?) AS content, "
                "substr(summary, 1, 500) AS summary, fetched_at "
                "FROM knowledge_docs "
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
                    fetched_at=row["fetched_at"], score=float(score)))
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

    def _semantic_rows(self) -> list[dict]:
        """有界加载语义索引语料；坏行跳过，旧库无 tags 列降级。"""
        try:
            with closing(sqlite3.connect(self.db_path)) as db:
                db.row_factory = sqlite3.Row
                columns = {row[1] for row in db.execute(
                    "PRAGMA table_info(knowledge_docs)")}
                tags_expr = ("substr(tags_json, 1, 2000) AS tags_json"
                             if "tags_json" in columns
                             else "'[]' AS tags_json")
                rows = db.execute(
                    "SELECT doc_id, substr(title,1,300) AS title, "
                    "substr(source,1,500) AS source, source_type, "
                    "substr(content, 1, ?) AS content, "
                    "substr(summary, 1, 500) AS summary, fetched_at, "
                    f"{tags_expr} FROM knowledge_docs "
                    "ORDER BY fetched_at DESC, doc_id DESC LIMIT ?",
                    (MAX_LIKE_CONTENT_CHARS, MAX_LIKE_SCAN_ROWS * 2)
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
            tags=self._decode_tags(row.get("tags_json")))

    def semantic_search(self, query: str, *, limit: int = 5,
                        min_score: float = 0.02) -> list[KnowledgeHit]:
        """TF-IDF 语义检索；无语义命中时降级关键词检索。"""
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if not query.strip():
            return []
        rows = self._semantic_rows()
        if rows:
            index = TfidfIndex(
                [(row["doc_id"], self._doc_text(row))
                 for row in rows])
            by_id = {row["doc_id"]: row for row in rows}
            hits = [self._hit_from_row(by_id[doc_id], score)
                    for doc_id, score in index.query(
                        query, limit=limit, min_score=min_score)]
            if hits:
                return hits
        return self.search(query, limit=limit)

    def related(self, doc_id: int, *, limit: int = 5,
                min_score: float = 0.02) -> list[KnowledgeHit]:
        """相关文档推荐：与指定文档语义最相似的其他文档。"""
        if type(doc_id) is not int or doc_id < 1:
            raise ValueError("doc_id must be a positive int")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        rows = self._semantic_rows()
        if not rows:
            return []
        index = TfidfIndex(
            [(row["doc_id"], self._doc_text(row)) for row in rows])
        by_id = {row["doc_id"]: row for row in rows}
        return [self._hit_from_row(by_id[other_id], score)
                for other_id, score in index.similar_to(
                    doc_id, limit=limit, min_score=min_score)]

    def get(self, doc_id: int) -> dict | None:
        if type(doc_id) is not int or doc_id < 1:
            raise ValueError("doc_id must be a positive int")
        for row in self._semantic_rows():
            if row["doc_id"] == doc_id:
                return {
                    "doc_id": row["doc_id"], "title": row["title"],
                    "source": row["source"],
                    "source_type": row["source_type"],
                    "summary": row["summary"],
                    "tags": list(self._decode_tags(
                        row.get("tags_json"))),
                    "fetched_at": row["fetched_at"]}
        return None


    # ---------------------------------------------------------- 统计
    def count(self) -> int:
        with closing(sqlite3.connect(self.db_path)) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM knowledge_docs").fetchone()[0])

    def recent(self, limit: int = 5) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(
                "SELECT doc_id, title, source, source_type, fetched_at "
                "FROM knowledge_docs ORDER BY fetched_at DESC, "
                "doc_id DESC LIMIT ?", (limit,))]


def knowledge_stats(data_dir: Path) -> dict:
    """仪表盘只读统计；DB 缺失/损坏优雅降级，不创建文件。"""
    db_path = Path(data_dir) / "knowledge.sqlite3"
    if not db_path.is_file():
        return {"available": False, "count": 0, "recent": [],
                "fts_available": None}
    try:
        with closing(sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            count = int(db.execute(
                "SELECT COUNT(*) FROM knowledge_docs").fetchone()[0])
            recent = [dict(r) for r in db.execute(
                "SELECT doc_id, title, source, source_type, fetched_at "
                "FROM knowledge_docs ORDER BY fetched_at DESC, "
                "doc_id DESC LIMIT 5")]
            fts = db.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE name='knowledge_fts'").fetchone()[0] > 0
    except sqlite3.Error as exc:
        return {"available": False, "count": 0, "recent": [],
                "fts_available": None, "error": type(exc).__name__}
    return {"available": True, "count": count, "recent": recent,
            "fts_available": bool(fts)}
