#!/usr/bin/env python3
"""导出可移植发布包（核心代码 zip + 校验清单，不执行安装）。

    py tools\\export_package.py              导出到 data\\releases\\
    py tools\\export_package.py --json
    py tools\\export_package.py verify <zip> 校验清单哈希与排除口径

白名单打包：不含 data/ 运行数据、不含密钥类文件与含密钥值的
JSON；包内附 RELEASE_MANIFEST.json 逐文件 sha256，旁边生成
.zip.sha256 校验文件。不安装、不启动 Listener/SCM、不联网。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.release_package import (  # noqa: E402
    ReleasePackageError, export_package, verify_package)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None)
    parser.add_argument("--output-dir", default=None,
                        help="必须位于 <root>/data/ 内，默认 data/releases")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command")
    verify = sub.add_parser("verify")
    verify.add_argument("zip_path")
    args = parser.parse_args(argv)

    if args.command == "verify":
        result = verify_package(Path(args.zip_path))
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif result["ok"]:
            print(f"✅ 发布包校验通过 v{result.get('version')}，"
                  f"{result['file_count']} 个文件哈希一致，"
                  "无数据/密钥文件。")
        else:
            print("❌ 发布包校验失败：")
            for issue in result["issues"]:
                print(f"- {issue}")
        return 0 if result["ok"] else 1

    try:
        result = export_package(
            Path(args.root) if args.root else None,
            Path(args.output_dir) if args.output_dir else None)
    except ReleasePackageError as exc:
        print(f"导出拒绝：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"✅ 可移植包已导出 v{result['version']}："
              f"{result['zip_path']}")
        print(f"   {result['file_count']} 个文件，"
              f"源码 {result['total_bytes']} 字节，"
              f"zip {result['zip_bytes']} 字节")
        print(f"   sha256 {result['zip_sha256']}")
        print(f"   排除统计 {result['excluded']}；"
              "不含运行数据与密钥，未执行安装。")
        print(f"   校验：py tools\\export_package.py verify "
              f"{result['zip_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
