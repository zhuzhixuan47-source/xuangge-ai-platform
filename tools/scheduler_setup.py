#!/usr/bin/env python3
"""调度器真自动化准备 CLI（只生成脚本，不直接安装）。

    py tools\\scheduler_setup.py scripts [--interval-minutes 5]
        生成 data\\install_scheduler_task.ps1 与
        data\\uninstall_scheduler_task.ps1（不执行）；
        Cameron 审阅后自己运行安装脚本，计划任务才生效。
    py tools\\scheduler_setup.py status [--json]
        调度心跳：上次 tick / 下次预计 / 是否停滞。
    py tools\\scheduler_setup.py check-stale [--stale-minutes 30]
        长时间未 tick 进告警中心（同一次停滞只报一次）。
    py tools\\scheduler_setup.py rule-pack [--json]
        显式添加默认巡检规则包（每日备份/健康告警巡检/
        队列空闲报告），幂等，同名已存在跳过不覆盖。

不直接安装计划任务、不启动 Listener/SCM、不发网络请求。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.automation_rules import RuleEngine  # noqa: E402
from xg_platform.scheduler_setup import (  # noqa: E402
    check_scheduler_stale, collect_scheduler_health,
    format_scheduler_health, install_default_rule_pack,
    write_scheduler_scripts)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None,
                        help="平台根目录（默认仓库根）")
    parser.add_argument("--data-dir", default=None)
    sub = parser.add_subparsers(dest="command")
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument("--json", action="store_true",
                             default=argparse.SUPPRESS)
    scripts = sub.add_parser(
        "scripts", help="生成计划任务安装/卸载脚本（不执行）",
        parents=[json_parent])
    scripts.add_argument("--interval-minutes", type=int, default=5,
                         help="tick 间隔分钟（默认 5）")
    sub.add_parser("status", help="调度心跳状态",
                   parents=[json_parent])
    stale = sub.add_parser(
        "check-stale", help="未 tick 停滞检查并告警",
        parents=[json_parent])
    stale.add_argument("--stale-minutes", type=int, default=30,
                       help="停滞阈值分钟（默认 30）")
    sub.add_parser("rule-pack", help="添加默认巡检规则包（幂等）",
                   parents=[json_parent])
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else ROOT
    data_dir = Path(args.data_dir) if args.data_dir else root / "data"
    command = args.command or "status"
    as_json = bool(getattr(args, "json", False))

    try:
        if command == "scripts":
            result = write_scheduler_scripts(
                root, data_dir,
                interval_minutes=args.interval_minutes)
            if as_json:
                print(json.dumps(result, ensure_ascii=False,
                                 indent=2))
            else:
                print("计划任务脚本已生成（未执行、未安装）：")
                for name, info in result["scripts"].items():
                    print(f"- {info['path']}（{info['bytes']} 字节，"
                          f"sha256 {info['sha256'][:16]}…）")
                print(f"任务名 {result['task_name']}，每 "
                      f"{result['interval_minutes']} 分钟 tick 一次。")
                print("审阅脚本后自己运行安装（当前用户身份，"
                      "不需要管理员）：")
                print("  powershell -ExecutionPolicy Bypass -File "
                      f"{data_dir}\\install_scheduler_task.ps1")
                print("卸载：powershell -ExecutionPolicy Bypass "
                      f"-File {data_dir}\\uninstall_scheduler_task.ps1")
            return 0
        if command == "status":
            health = collect_scheduler_health(data_dir)
            print(json.dumps(health, ensure_ascii=False, indent=2)
                  if as_json else format_scheduler_health(health))
            return 0
        if command == "check-stale":
            if not 1 <= args.stale_minutes <= 7 * 24 * 60:
                print("❌ --stale-minutes 须为 1..10080",
                      file=sys.stderr)
                return 2
            result = check_scheduler_stale(
                data_dir,
                stale_after_seconds=args.stale_minutes * 60)
            if as_json:
                print(json.dumps(result, ensure_ascii=False,
                                 indent=2))
            else:
                print(format_scheduler_health(result["health"]))
                print("⚠ 已进告警中心（/alerts 查看）。"
                      if result["alerted"] else "未停滞，无需告警。")
            return 1 if result["alerted"] else 0
        if command == "rule-pack":
            engine = RuleEngine(data_dir / "agent_state.sqlite3",
                                root=root, data_dir=data_dir)
            result = install_default_rule_pack(engine)
            if as_json:
                print(json.dumps(result, ensure_ascii=False,
                                 indent=2))
            else:
                for item in result["added"]:
                    print(f"规则已添加：{item['name']}"
                          f"({item['rule_id']})")
                for name in result["skipped"]:
                    print(f"规则已存在，跳过（不覆盖）：{name}")
                print("评估：py tools\\rules.py tick（或等计划任务"
                      "周期 tick）。")
            return 0
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
