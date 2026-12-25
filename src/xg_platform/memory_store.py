"""项目共享记忆 SQLite 存储；只保存明确提供的项目级非敏感信息。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProjectMemory:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(category)")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _session(self):
        db = self._connect()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def add(self, category: str, content: str, *, source: str,
            tags: list[str] | None = None) -> dict:
        if not all(isinstance(value, str) for value in (category, content, source)):
            raise ValueError("category, content and source must be strings")
        if not category.strip() or not content.strip() or not source.strip():
            raise ValueError("category, content and source are required")
        if len(content) > 20_000 or len(source) > 500:
            raise ValueError("memory entry exceeds size limit")
        if tags is not None and (
            not isinstance(tags, list) or len(tags) > 30
            or not all(isinstance(tag, str) and tag.strip()
                       and len(tag) <= 128 for tag in tags)
        ):
            raise ValueError("tags must be a list of non-empty strings")
        now = _now()
        item = {
            "id": str(uuid.uuid4()),
            "category": category.strip(),
            "content": content.strip(),
            "source": source.strip(),
            "tags": tags or [],
            "created_at": now,
            "updated_at": now,
        }
        with self._session() as db:
            db.execute(
                "INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?, ?)",
                (item["id"], item["category"], item["content"], item["source"],
                 json.dumps(item["tags"], ensure_ascii=False), now, now),
            )
        return item

    def search(self, query: str, *, category: str | None = None,
               limit: int = 20) -> list[dict]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("search query must not be empty")
        if category is not None and not isinstance(category, str):
            raise ValueError("category must be a string")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        # Escape LIKE wildcards so %/_ in the query match literally.
        escaped = query.strip().replace("\\", "\\\\") \
            .replace("%", "\\%").replace("_", "\\_")
        sql = ("SELECT * FROM memories WHERE content LIKE ? "
               "ESCAPE '\\'")
        args: list[object] = [f"%{escaped}%"]
        if category:
            sql += " AND category = ?"
            args.append(category)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        # Over-fetch so corrupt rows can be skipped, still bounded.
        args.append(limit * 4)
        with self._session() as db:
            rows = db.execute(sql, args).fetchall()
        return self._decode_rows(rows, limit)

    def list_recent(self, *, limit: int = 20) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        with self._session() as db:
            rows = db.execute(
                "SELECT * FROM memories ORDER BY updated_at DESC LIMIT ?",
                (limit * 4,)
            ).fetchall()
        return self._decode_rows(rows, limit)

    @classmethod
    def _decode_rows(cls, rows, limit: int) -> list[dict]:
        decoded = []
        for row in rows:
            item = cls._decode(row)
            if item is None:
                continue  # corrupt row: skip, never sink the search
            decoded.append(item)
            if len(decoded) >= limit:
                break
        return decoded

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict | None:
        item = dict(row)
        try:
            tags = json.loads(item.pop("tags_json"))
        except (TypeError, ValueError):
            return None
        if not isinstance(tags, list) or not all(
                isinstance(tag, str) for tag in tags):
            return None
        item["tags"] = tags
        return item
