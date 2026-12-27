#!/usr/bin/env python3
"""文档完整性校验与 API 参考生成（离线、零成本）。

    py tools\\docs_check.py check          手册示例/链接/架构/API/迁移全校验
    py tools\\docs_check.py generate-api   由源码重新生成 docs/API_REFERENCE.md
    py tools\\docs_check.py check --json   机器可读输出

check 真只读（静态 AST 分析，不执行工具、不发网络请求、不启动
Listener/SCM）；generate-api 只原子写 docs/API_REFERENCE.md，
root 不存在/无 src/xg_platform/零公开模块时报错退出非 0 且不建
目录树，坏模块落盘标注后仍退出 1（不 fail-open）。
退出码：校验通过 0、发现问题 1、参数非法 2。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.documentation import (  # noqa: E402
    check_documentation, write_api_reference)

_INVISIBLE = frozenset(
    "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2066\u2067\u2068\u2069\ufeff\u00ad\u061c")


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _clean(value: object, limit: int = 300) -> str:
    """剥控制符/bidi/零宽并限长，防异常文本伪造 CLI 输出。"""
    text = "".join(
        " " if (ord(ch) < 32 or 127 <= ord(ch) <= 159
                or ch in _INVISIBLE) else ch
        for ch in str(value))
    return " ".join(text.split())[:limit]


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(
        description="文档完整性校验与 API 参考生成（离线）")
    parser.add_argument("command", choices=("check", "generate-api"))
    parser.add_argument("--root", default=None,
                        help="项目根目录（默认本仓库）")
    parser.add_argument("--json", action="store_true",
                        help="机器可读 JSON 输出")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else ROOT
    try:
        if args.command == "generate-api":
            result = write_api_reference(root)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(f"已生成 {result['path']}（{result['lines']} 行，"
                      f"{result['bytes']} 字节）")
                for problem in result.get("problems", []):
                    print(f"- 模块 {_clean(problem['module'], 120)} "
                          f"{_clean(problem['detail'])}")
            return 1 if result.get("problems") else 0
        result = check_documentation(root)
    except (OSError, ValueError) as exc:
        print(f"文档检查失败：{type(exc).__name__}: {_clean(exc)}",
              file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        manual = result["manual"]
        print(f"文档校验 v{result['version']}："
              f"{'通过' if result['ok'] else '发现问题'}")
        print(f"手册覆盖工具 {manual['tools_documented']}/"
              f"{manual['tools_total']}，示例 "
              f"{manual['examples_checked']} 条，选项 "
              f"{manual['options_checked']} 个，短选项 "
              f"{manual.get('short_options_checked', 0)} 个，子命令 "
              f"{manual['subcommands_checked']} 个；"
              f"API 参考{'新鲜' if result['api_fresh'] else '已漂移'}；"
              f"文档 {result['docs_checked']} 份")
        for problem in result["problems"]:
            print(f"- {problem}")
        if result.get("problems_truncated"):
            print(f"（问题共 {result['problems_total']} 条，"
                  f"仅展示前 {len(result['problems'])} 条）")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
