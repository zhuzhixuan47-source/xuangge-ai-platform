#!/usr/bin/env python3
"""生产就绪准备：上线清单 / 演练脚本生成 / UNKNOWN 处置 / 就绪聚合。

    py tools\\production_readiness.py checklist      上线清单
    py tools\\production_readiness.py scripts        生成演练/安装/回滚脚本到 data/（只生成不执行）
    py tools\\production_readiness.py scripts --verify  比对脚本与 manifest 哈希
    py tools\\production_readiness.py unknown-scan   只读扫描 UNKNOWN 存量
    py tools\\production_readiness.py unknown-validate --file bundle.json
    py tools\\production_readiness.py readiness      上线前检查聚合（只读）

不启动生产 Listener/SCM、不安装/启动/停止任何服务、不发网络请求。
安装/回滚脚本默认 dry-run，真正执行须 Cameron 单独批准后手动运行。
拒绝/校验未通过退出码 2；readiness 有硬 blocker 退出码 1。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.production_readiness import (  # noqa: E402
    build_launch_checklist, collect_production_readiness,
    format_production_readiness, load_unknown_bundle,
    scan_unknown_requests, validate_unknown_evidence,
    verify_production_scripts, write_production_scripts)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None)
    parser.add_argument("--data-dir", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("checklist", "unknown-scan", "readiness"):
        child = sub.add_parser(name)
        child.add_argument("--json", action="store_true")
    scripts_parser = sub.add_parser("scripts")
    scripts_parser.add_argument("--json", action="store_true")
    scripts_parser.add_argument(
        "--verify", action="store_true",
        help="比对 data/ 脚本与 production_scripts_manifest.json 哈希")
    validate = sub.add_parser("unknown-validate")
    validate.add_argument("--file", required=True)
    validate.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else None
    data_dir = Path(args.data_dir) if args.data_dir else None
    try:
        if args.command == "checklist":
            checklist = build_launch_checklist()
            if args.json:
                _print_json(checklist)
            else:
                print(f"生产上线清单 v{checklist['version']}"
                      f"（{len(checklist['items'])} 项，校验"
                      f"{'通过' if checklist['validation']['ok'] else '未通过'}；"
                      "全部手动执行，批准门在安装前）")
                phase = None
                for item in checklist["items"]:
                    if item["phase"] != phase:
                        phase = item["phase"]
                        print(f"\n【{phase}】")
                    print(f"- [{item['gate']}] {item['title']}")
                    print(f"  证据：{item['evidence']}")
                    if item["command"]:
                        print(f"  命令：{item['command']}")
                    if item["rollback"]:
                        print(f"  回滚：{item['rollback']}")
                print("\n生产 Listener/SCM 状态未实测（unknown，"
                      "本工具不启动）；安装/启动须 Cameron 单独批准。")
            return 0 if checklist["validation"]["ok"] else 2
        if args.command == "scripts":
            if args.verify:
                result = verify_production_scripts(root, data_dir)
                if args.json:
                    _print_json(result)
                else:
                    for name, info in result["scripts"].items():
                        print(f"{name}："
                              f"{'哈希一致' if info['match'] else '不一致/缺失'}"
                              f" sha256 {info['sha256']}")
                    for problem in result["problems"]:
                        print(f"- {problem}")
                    print("脚本完整性校验："
                          + ("通过" if result["ok"] else "未通过"))
                return 0 if result["ok"] else 2
            result = write_production_scripts(root, data_dir)
            if args.json:
                _print_json(result)
            else:
                for name, info in result["scripts"].items():
                    print(f"已生成 {info['path']}"
                          f"（{info['bytes']} 字节，"
                          f"sha256 {info['sha256']}）")
                print(f"哈希清单 {result['manifest']['path']}"
                      f"（sha256 {result['manifest']['sha256']}）；"
                      "用 scripts --verify 复核")
                print("只生成未执行：演练脚本只读；安装/回滚默认 "
                      "dry-run，须 Cameron 单独批准后手动运行。")
            return 0
        if args.command == "unknown-scan":
            scan = scan_unknown_requests(
                data_dir or ((root or ROOT) / "data"))
            if args.json:
                _print_json(scan)
            else:
                print(f"UNKNOWN_QUARANTINED 存量："
                      f"{scan['unknown_quarantined']} 项"
                      f"（未关闭 {scan['non_closed']}，"
                      f"围栏锁存={scan['quarantine_fenced']}，只读扫描）")
                for ledger in scan["ledgers"]:
                    print(f"- {ledger['file']}："
                          f"{ledger.get('states', ledger.get('error'))}")
                if scan.get("truncated"):
                    print("⚠️ 扫描截断，存量可能低估")
                for blocker in scan.get("blockers", []):
                    print(f"blocker：{blocker}")
            return 1 if scan.get("blockers") else 0
        if args.command == "unknown-validate":
            result = validate_unknown_evidence(
                load_unknown_bundle(args.file))
            if args.json:
                _print_json(result)
            else:
                print("证据包结构校验："
                      + ("通过" if result["structure_ok"] else "未通过")
                      + "（结构校验通过不构成清除依据，保持隔离 "
                      "keep_quarantined；"
                      "永不自动清除、永不重放）")
                for problem in result["problems"]:
                    print(f"- {problem}")
                print(result["note"])
            return 0 if result["ok"] else 2
        report = collect_production_readiness(root, data_dir)
        if args.json:
            _print_json(report)
        else:
            print(format_production_readiness(report))
        return 1 if report["hard_blockers"] else 0
    except (ValueError, OSError) as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
