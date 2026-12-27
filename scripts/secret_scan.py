"""全仓密钥/敏感信息形态扫描（GPT 审阅 P0-2 证据脚本）。

用法：py scripts\\secret_scan.py [--root .] [--json]

只输出命中类型、文件与行号，绝不打印命中的原文。命中按路径
分类：tests/ 下为测试夹具（fixture），其余为 needs_review，
须人工判定；脚本本身不判定真伪。退出码：无 needs_review
命中为 0，有为 1，参数错误为 2。

证据边界：本脚本只扫当前工作树，不扫 Git 历史 blob。
历史全量扫描的可执行方案见 docs/GPT_REVIEW_P0_P1.md
（clone 后用 gitleaks/trufflehog 扫全部历史）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PATTERNS: dict[str, re.Pattern[str]] = {
    "openai_key": re.compile(r"sk-(?:proj-)?[A-Za-z0-9_-]{20,}"),
    "github_token": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"),
    "aws_access_key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "pem_private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----"),
    "bearer_token": re.compile(r"Bearer\s+[A-Za-z0-9._-]{16,}"),
    "jwt": re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    "secret_assignment": re.compile(
        r"(?i)(?:api[_-]?key|secret|token|password|passwd)\s*[:=]\s*['\"][^'\"]{8,}['\"]"),
    "cn_id_card": re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
                             r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"),
    "cn_mobile": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
}

SKIP_DIRS = {".git", "__pycache__", "data", "backups", "node_modules",
             ".venv", "audit_inputs"}
MAX_FILE_BYTES = 4 * 1024 * 1024


def scan_tree(root: Path) -> dict:
    files_scanned = 0
    skipped_binary = 0
    hits: list[dict] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.stat().st_size > MAX_FILE_BYTES:
            skipped_binary += 1
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            skipped_binary += 1
            continue
        files_scanned += 1
        category = "fixture" if rel.parts[0] == "tests" else "needs_review"
        for lineno, line in enumerate(text.splitlines(), 1):
            for kind, pattern in PATTERNS.items():
                if pattern.search(line):
                    hits.append({"kind": kind, "path": rel.as_posix(),
                                 "line": lineno, "category": category})
    counts: dict[str, int] = {}
    for hit in hits:
        counts[hit["kind"]] = counts.get(hit["kind"], 0) + 1
    return {
        "root": str(root),
        "files_scanned": files_scanned,
        "skipped_binary_or_oversize": skipped_binary,
        "hit_counts_by_kind": counts,
        "fixture_hits": sum(1 for h in hits if h["category"] == "fixture"),
        "needs_review_hits": sum(1 for h in hits
                                 if h["category"] == "needs_review"),
        "hits": hits,
        "note": "命中原文不输出；fixture 须确认是假值，"
                "needs_review 须人工判定。本脚本不扫 Git 历史。",
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="全仓密钥形态扫描（只报位置不报原文）")
    parser.add_argument("--root", default=".", help="扫描根目录（默认当前目录）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    root = Path(args.root)
    if not root.is_dir():
        print(f"扫描根目录不存在：{root}", file=sys.stderr)
        return 2
    report = scan_tree(root.resolve())
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"扫描文件 {report['files_scanned']} 个，"
              f"跳过二进制/超限 {report['skipped_binary_or_oversize']} 个")
        print(f"命中分类：fixture={report['fixture_hits']}，"
              f"needs_review={report['needs_review_hits']}")
        for kind, count in sorted(report["hit_counts_by_kind"].items()):
            print(f"  {kind}: {count}")
        for hit in report["hits"]:
            print(f"  [{hit['category']}] {hit['kind']} "
                  f"{hit['path']}:{hit['line']}")
        print(report["note"])
    return 1 if report["needs_review_hits"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
