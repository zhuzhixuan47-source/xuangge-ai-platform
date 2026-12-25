#!/usr/bin/env python3
"""知识库管理 CLI（全本地，零成本）。

    py tools\\knowledge.py list
    py tools\\knowledge.py search <关键词>
    py tools\\knowledge.py add-file docs\\AGENT_RUNTIME.md [--title 标题]
    py tools\\knowledge.py fetch https://docs.python.org/3/ --enable

fetch 默认拒绝：必须显式 --enable（人工决定）才发请求，且仍受
域名 allowlist + SSRF 防护约束；抓取结果自动入库并标注来源。
add-file 仅限仓库内文本文件。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.knowledge_base import KnowledgeBase  # noqa: E402
from xg_platform.web_fetch import (  # noqa: E402
    WebFetchConfig, WebFetchDeniedError, WebFetchError, WebFetcher,
)

_TEXT_SUFFIXES = {".md", ".txt", ".py", ".json", ".toml", ".yaml",
                  ".yml", ".rst"}


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None,
                        help="data directory (default: <repo>/data)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="知识库统计与最近条目")
    search = sub.add_parser("search", help="全文检索")
    search.add_argument("query")
    add = sub.add_parser("add-file", help="仓库内文档入库")
    add.add_argument("path")
    add.add_argument("--title", default="")
    fetch = sub.add_parser("fetch", help="抓取 allowlist 网页并入库")
    fetch.add_argument("url")
    fetch.add_argument("--enable", action="store_true",
                       help="显式开启 transport（人工决定）")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
    kb = KnowledgeBase(data_dir / "knowledge.sqlite3")

    if args.command == "list":
        print(f"知识库共 {kb.count()} 条"
              f"（FTS5 {'可用' if kb.fts_available else '不可用，LIKE 降级'}）")
        for row in kb.recent(10):
            print(f"- {row['title'] or '（无标题）'} — {row['source']} "
                  f"[{row['source_type']}] {row['fetched_at'][:19]}")
        return 0
    if args.command == "search":
        hits = kb.search(args.query, limit=10)
        if not hits:
            print(f"知识库检索「{args.query}」无命中。")
            return 0
        print(f"知识库检索「{args.query}」命中 {len(hits)} 条：")
        for index, hit in enumerate(hits, 1):
            print(f"{hit.citation(index)}\n  {hit.snippet[:300]}")
        return 0
    if args.command == "add-file":
        target = (ROOT / args.path).resolve()
        if ROOT not in target.parents and target != ROOT:
            print("拒绝：仅限仓库内文件。", file=sys.stderr)
            return 2
        if target.suffix.casefold() not in _TEXT_SUFFIXES \
                or not target.is_file() or target.is_symlink():
            print("拒绝：仅限仓库内文本文件。", file=sys.stderr)
            return 2
        # Windows: a freshly synced file may be briefly held
        # exclusively (antivirus/transfer); retry the read a
        # bounded number of times before giving up.
        content = None
        for attempt in range(10):
            try:
                content = target.read_text(
                    encoding="utf-8", errors="replace")
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.3)
        relative = target.relative_to(ROOT).as_posix()
        doc_id = kb.add_document(
            title=args.title or relative, source_label=relative,
            content=content)
        print(f"已入库 doc {doc_id}：{relative}（{len(content)} 字）")
        return 0
    if args.command == "fetch":
        config = WebFetchConfig.from_file()
        fetcher = WebFetcher(WebFetchConfig(
            allowed_domains=config.allowed_domains,
            transport_enabled=args.enable is True))
        try:
            result = fetcher.fetch(args.url)
        except (WebFetchDeniedError, WebFetchError, RuntimeError) as exc:
            print(f"抓取拒绝/失败：{exc}", file=sys.stderr)
            return 2
        doc_id = kb.add_fetch_result(result)
        print(f"已抓取并入库 doc {doc_id}：{result.title or '（无标题）'}"
              f" — {result.final_url}")
        print(result.summary[:500])
        return 0
    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
