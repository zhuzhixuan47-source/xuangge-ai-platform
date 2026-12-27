#!/usr/bin/env python3
"""知识库管理 CLI（全本地，零成本）。

    py tools\\knowledge.py list
    py tools\\knowledge.py search <关键词> [--semantic] [--include-history]
    py tools\\knowledge.py history <doc_id>   # 版本链溯源
    py tools\\knowledge.py show <doc_id>      # 单文档版本/哈希详情
    py tools\\knowledge.py memory-decay       # 记忆衰减整理建议（只建议）
    py tools\\knowledge.py eval --sample      # 检索质量基准 Recall@K/MRR
    py tools\\knowledge.py add-file docs\\AGENT_RUNTIME.md [--title 标题]
    py tools\\knowledge.py fetch https://docs.python.org/3/ --enable

fetch 默认拒绝：必须显式 --enable（人工决定）才发请求，且仍受
域名 allowlist + SSRF 防护约束；抓取结果自动入库并标注来源。
add-file 仅限仓库内文本文件（单次 fd 限长读、大小上限、硬
链接拒绝）。同来源同类型内容变化自动生成新版本，检索默认
只看当前版，历史版用 --include-history / history 溯源；命中
复验不符标注未验证。eval --sample / memory-decay 不构造真实
知识库（按命令惰性构造）。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.knowledge_base import KnowledgeBase  # noqa: E402
# R2 惰性导入：agent_core（全量模块图）/retrieval_eval/
# semantic_search/web_fetch 只在对应命令内导入，list/search/
# history/show 等常用命令不付重模块导入成本。

_TEXT_SUFFIXES = {".md", ".txt", ".py", ".json", ".toml", ".yaml",
                  ".yml", ".rst"}
_MAX_CASES_BYTES = 262_144
_MAX_ADD_FILE_BYTES = 512 * 1024


def _read_repo_file_limited(raw_path: str, *, max_bytes: int,
                            suffixes: set[str]) -> tuple[Path, bytes] | None:
    """仓库内文件单次 fd 限长读。

    解析后须在仓库内、后缀白名单、原路径非链接；以
    O_RDONLY|O_NOFOLLOW 打开同一 fd 后 fstat 校验普通文件/
    大小上限/硬链接（st_nlink>1 拒绝，Windows 条件跳过因其
    st_nlink 语义不同），限长读 max_bytes+1 判超限，杜绝
    检查-读取竞态与链接/硬链接别名绕过。失败返回 None。
    """
    lexical = ROOT / raw_path
    if lexical.is_symlink():
        return None
    target = lexical.resolve()
    if ROOT not in target.parents and target != ROOT:
        return None
    if target.suffix.casefold() not in suffixes:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    fd = None
    for attempt in range(10):
        try:
            fd = os.open(target, flags)
            break
        except PermissionError:
            # Windows: 新同步文件可能被杀软/传输短暂独占，
            # 有界重试打开（仍是同一目标的 fd 校验口径）。
            if attempt == 9:
                return None
            time.sleep(0.3)
        except OSError:
            return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if os.name != "nt" and info.st_nlink > 1:
            return None  # 硬链接别名拒绝
        if info.st_size > max_bytes:
            return None
        chunks, remaining = [], max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        return None
    return target, data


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
    listing = sub.add_parser("list", help="知识库统计与最近条目")
    listing.add_argument("--include-history", action="store_true",
                         help="最近条目含历史版本")
    search = sub.add_parser("search", help="全文/语义检索")
    search.add_argument("query")
    search.add_argument("--semantic", action="store_true",
                        help="TF-IDF 语义混合召回（知识库+长期记忆）")
    search.add_argument("--include-history", action="store_true",
                        help="含历史版本（默认只看当前版）")
    search.add_argument("--limit", type=int, default=10)
    related = sub.add_parser("related", help="相关文档推荐")
    related.add_argument("doc_id", type=int)
    related.add_argument("--limit", type=int, default=5)
    history = sub.add_parser("history", help="文档版本链溯源")
    history.add_argument("doc_id", type=int)
    show = sub.add_parser("show", help="单文档版本/哈希溯源详情")
    show.add_argument("doc_id", type=int)
    decay = sub.add_parser(
        "memory-decay", help="记忆重要性衰减与整理建议（只建议不删除）")
    decay.add_argument("--namespace", default=None)
    decay.add_argument("--half-life-days", type=float, default=90.0)
    decay.add_argument("--limit", type=int, default=20)
    decay.add_argument("--json", action="store_true")
    evaluate = sub.add_parser(
        "eval", help="混合检索质量评估（Recall@K/Precision/MRR/nDCG）")
    evaluate.add_argument("--sample", action="store_true",
                          help="合成语料基准（不碰真实 data）")
    evaluate.add_argument("--cases", default=None,
                          help="仓库内标注集 JSON（对真实知识库/记忆评估）")
    evaluate.add_argument("--json", action="store_true")
    add = sub.add_parser("add-file", help="仓库内文档入库")
    add.add_argument("path")
    add.add_argument("--title", default="")
    fetch = sub.add_parser("fetch", help="抓取 allowlist 网页并入库")
    fetch.add_argument("url")
    fetch.add_argument("--enable", action="store_true",
                       help="显式开启 transport（人工决定）")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
    # 按命令惰性构造：eval --sample / memory-decay 不碰真实
    # knowledge 库（不建文件、不迁移）。
    _kb: list[KnowledgeBase] = []

    def kb() -> KnowledgeBase:
        if not _kb:
            _kb.append(KnowledgeBase(data_dir / "knowledge.sqlite3"))
        return _kb[0]

    if args.command == "list":
        print(f"知识库共 {kb().count()} 条（含历史版），"
              f"当前版 {kb().current_count()} 条"
              f"（FTS5 {'可用' if kb().fts_available else '不可用，LIKE 降级'}）")
        for row in kb().recent(
                10, include_history=args.include_history):
            mark = "" if row.get("is_current", True) else "（历史版）"
            print(f"- doc {row['doc_id']} "
                  f"{row['title'] or '（无标题）'} — {row['source']} "
                  f"v{row.get('version', 1)}{mark} "
                  f"[{row['source_type']}] {row['fetched_at'][:19]}")
        return 0
    if args.command == "search":
        if not 1 <= args.limit <= 50:
            print("拒绝：--limit 须在 1..50。", file=sys.stderr)
            return 2
        if args.semantic:
            # 不建库口径：知识/记忆库不存在时该来源报空，
            # 不为一次只读检索创建数据库文件或 data 目录。
            from xg_platform.semantic_search import hybrid_search
            knowledge = kb() if (
                data_dir / "knowledge.sqlite3").is_file() else None
            memory = None
            if (data_dir / "agent_memory.sqlite3").is_file():
                from xg_platform.agent_core import AgentMemoryStore
                memory = AgentMemoryStore(
                    data_dir / "agent_memory.sqlite3")
            hits = hybrid_search(
                args.query, knowledge_base=knowledge,
                memory_store=memory, limit=args.limit,
                include_history=args.include_history)
            if not hits:
                print(f"语义检索「{args.query}」无命中。")
                return 0
            print(f"语义检索「{args.query}」命中 {len(hits)} 条"
                  "（知识库+长期记忆）：")
            for index, hit in enumerate(hits, 1):
                tags = (f" 标签：{'/'.join(hit.tags[:5])}"
                        if hit.tags else "")
                print(f"{hit.citation(index)}"
                      f"（相似度 {hit.score:.2f}）{tags}\n"
                      f"  {hit.snippet[:300]}")
            return 0
        hits = kb().search(args.query, limit=args.limit,
                         include_history=args.include_history)
        if not hits:
            print(f"知识库检索「{args.query}」无命中。")
            return 0
        print(f"知识库检索「{args.query}」命中 {len(hits)} 条：")
        for index, hit in enumerate(hits, 1):
            print(f"{hit.citation(index)}\n  {hit.snippet[:300]}")
        return 0
    if args.command == "related":
        if not 1 <= args.limit <= 50:
            print("拒绝：--limit 须在 1..50。", file=sys.stderr)
            return 2
        doc = kb().get(args.doc_id)
        if doc is None:
            print(f"拒绝：doc {args.doc_id} 不存在。", file=sys.stderr)
            return 2
        print(f"与 doc {args.doc_id}「{doc['title']}」相关的文档：")
        if doc["tags"]:
            print(f"  标签：{'/'.join(doc['tags'])}")
        hits = kb().related(args.doc_id, limit=args.limit)
        if not hits:
            print("  （暂无相关文档）")
            return 0
        for index, hit in enumerate(hits, 1):
            print(f"{hit.citation(index)}"
                  f"（相似度 {hit.score:.2f}）\n"
                  f"  {hit.snippet[:300]}")
        return 0
    if args.command == "history":
        chain = kb().history(doc_id=args.doc_id)
        if not chain:
            print(f"拒绝：doc {args.doc_id} 不存在。", file=sys.stderr)
            return 2
        print(f"来源 {chain[0]['source']} 版本链"
              f"（共 {len(chain)} 版，旧→新）：")
        for item in chain:
            mark = "当前版" if item["is_current"] else "历史版"
            if not item.get("verified", True):
                mark += "·未验证"
            supersedes = (f" 取代 doc {item['supersedes_doc_id']}"
                          if item["supersedes_doc_id"] else "")
            print(f"- v{item['version']} doc {item['doc_id']} [{mark}]"
                  f"{supersedes} #{item['content_hash'][:12]} "
                  f"{item['fetched_at'][:19]} "
                  f"{item['title'] or '（无标题）'}")
            if item["summary"]:
                print(f"  摘要：{item['summary'][:200]}")
        return 0
    if args.command == "show":
        doc = kb().get(args.doc_id)
        if doc is None:
            print(f"拒绝：doc {args.doc_id} 不存在。", file=sys.stderr)
            return 2
        mark = "当前版" if doc["is_current"] else "历史版"
        if not doc.get("verified", True):
            mark += "·未验证"
        print(f"doc {doc['doc_id']}（{doc['ref_id']}）"
              f"「{doc['title'] or '（无标题）'}」")
        print(f"  来源：{doc['source']} [{doc['source_type']}]")
        print(f"  版本：v{doc['version']} [{mark}]"
              + (f"，取代 doc {doc['supersedes_doc_id']}"
                 if doc["supersedes_doc_id"] else ""))
        print(f"  内容哈希：{doc['content_hash']}")
        print(f"  抓取/入库：{doc['fetched_at'][:19]}")
        if doc["tags"]:
            print(f"  标签：{'/'.join(doc['tags'])}")
        if doc["summary"]:
            print(f"  摘要：{doc['summary'][:500]}")
        return 0
    if args.command == "memory-decay":
        if not 1 <= args.limit <= 200:
            print("拒绝：--limit 须在 1..200。", file=sys.stderr)
            return 2
        # half-life 先校验（记忆库不存在也校验）：nan/inf/负数/
        # 超界一律拒绝，保证 JSON 输出合法（无 NaN/Infinity）。
        if not math.isfinite(args.half_life_days) \
                or not 1.0 <= args.half_life_days <= 3650.0:
            print("拒绝：--half-life-days 须为 [1, 3650] 内有限数。",
                  file=sys.stderr)
            return 2
        memory_path = data_dir / "agent_memory.sqlite3"
        if not memory_path.is_file():
            report = {"total_memories": 0, "flagged": 0,
                      "counts": {}, "suggestions": [],
                      "action": "suggestions_only_no_delete",
                      "half_life_days": args.half_life_days}
        else:
            try:
                from xg_platform.agent_core import AgentMemoryStore
                report = AgentMemoryStore(memory_path).decay_report(
                    half_life_days=args.half_life_days,
                    limit=args.limit, namespace=args.namespace)
            except ValueError as exc:
                print(f"拒绝：{exc}", file=sys.stderr)
                return 2
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        if report.get("truncated"):
            print("（记忆超过扫描上限，报告已截断）")
        print(f"记忆共 {report['total_memories']} 条，"
              f"待整理建议 {report['flagged']} 条"
              f"（半衰期 {report['half_life_days']:g} 天，"
              "只建议不删除）：")
        for item in report["suggestions"]:
            print(f"- [{'/'.join(item['reasons'])}] "
                  f"{item['namespace']} 有效重要性 "
                  f"{item['effective_importance']:.3f}"
                  f"（原始 {item['importance']:.2f}，"
                  f"{item['age_days']} 天未访问，"
                  f"访问 {item['access_count']} 次）"
                  f"\n  {item['preview']}")
        if not report["suggestions"]:
            print("  （暂无整理建议）")
        return 0
    if args.command == "eval":
        from xg_platform.retrieval_eval import (
            evaluate_retrieval, evaluate_sample_benchmark, make_cases)
        if args.sample and args.cases:
            print("拒绝：--sample 与 --cases 二选一。", file=sys.stderr)
            return 2
        if args.cases:
            loaded = _read_repo_file_limited(
                args.cases, max_bytes=_MAX_CASES_BYTES,
                suffixes={".json"})
            if loaded is None:
                print("拒绝：标注集须为仓库内 ≤256KB 的 JSON 文件"
                      "（非链接/硬链接）。", file=sys.stderr)
                return 2
            try:
                cases = make_cases(json.loads(
                    loaded[1].decode("utf-8")))
            except (ValueError, RecursionError, UnicodeError) as exc:
                print(f"拒绝：标注集无效：{exc}", file=sys.stderr)
                return 2
            from xg_platform.agent_core import AgentMemoryStore
            memory_path = data_dir / "agent_memory.sqlite3"
            memory = AgentMemoryStore(memory_path) \
                if memory_path.is_file() else None
            report = evaluate_retrieval(
                cases, knowledge_base=kb(), memory_store=memory)
        else:
            report = evaluate_sample_benchmark()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        scope = ("合成基准" if report.get("benchmark")
                 else "标注集")
        print(f"检索质量评估（{scope}，{report['queries']} 条查询，"
              f"K={report['ks']}）：")
        for name, mode in report["modes"].items():
            metrics = mode["metrics"]
            cells = " ".join(
                f"R@{k}={metrics[f'recall@{k}']:.2f}"
                for k in report["ks"])
            print(f"- {name}: {cells} MRR={metrics['mrr']:.2f} "
                  f"nDCG@{max(report['ks'])}="
                  f"{metrics[f'ndcg@{max(report['ks'])}']:.2f}"
                  + ("（降级）" if mode.get("degraded") else ""))
        print(f"最佳模式（按 Recall@{max(report['ks'])}）："
              f"{report['best_mode_by_recall']}")
        print(report["note"])
        return 0
    if args.command == "add-file":
        loaded = _read_repo_file_limited(
            args.path, max_bytes=_MAX_ADD_FILE_BYTES,
            suffixes=_TEXT_SUFFIXES)
        if loaded is None:
            print("拒绝：仅限仓库内 ≤512KB 文本文件"
                  "（非链接/硬链接）。", file=sys.stderr)
            return 2
        target, raw = loaded
        content = raw.decode("utf-8", errors="replace")
        relative = target.relative_to(ROOT).as_posix()
        try:
            doc_id = kb().add_document(
                title=args.title or relative, source_label=relative,
                content=content)
        except ValueError as exc:
            print(f"拒绝：{exc}", file=sys.stderr)
            return 2
        doc = kb().get(doc_id)
        version = f" v{doc['version']}" if doc else ""
        print(f"已入库 doc {doc_id}{version}：{relative}"
              f"（{len(content)} 字）")
        if doc:
            if doc["tags"]:
                print(f"  自动标签：{'/'.join(doc['tags'])}")
            if doc["summary"]:
                print(f"  自动摘要：{doc['summary'][:300]}")
        return 0
    if args.command == "fetch":
        from xg_platform.web_fetch import (
            WebFetchConfig, WebFetchDeniedError, WebFetchError,
            WebFetcher)
        config = WebFetchConfig.from_file()
        fetcher = WebFetcher(WebFetchConfig(
            allowed_domains=config.allowed_domains,
            transport_enabled=args.enable is True))
        try:
            result = fetcher.fetch(args.url)
        except (WebFetchDeniedError, WebFetchError, RuntimeError) as exc:
            print(f"抓取拒绝/失败：{exc}", file=sys.stderr)
            return 2
        doc_id = kb().add_fetch_result(result)
        print(f"已抓取并入库 doc {doc_id}：{result.title or '（无标题）'}"
              f" — {result.final_url}")
        print(result.summary[:500])
        return 0
    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
