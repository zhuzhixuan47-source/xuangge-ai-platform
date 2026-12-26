#!/usr/bin/env python3
"""事件驱动自动化规则 CLI（离线、零成本）。

    py tools\\rules.py list [--json]
    py tools\\rules.py add --name 每日备份 --event schedule \\
        --daily-at 03:00 --action create_backup
    py tools\\rules.py add --name 告警巡检 --event alert_raised \\
        --severity critical --action enqueue_task \\
        --payload 查看项目结构
    py tools\\rules.py add --name 健康报告 --event health_below \\
        --threshold 80 --action generate_report
    py tools\\rules.py enable|disable|remove <rule_id或名称>
    py tools\\rules.py tick [--json]     单步评估（挂计划任务周期跑）

事件：alert_raised/task_failed/health_below/schedule/queue_idle/
scheduler_stale。
动作白名单：enqueue_task/generate_report/create_backup/
notify_alert（只读/受控，不绕审批门/能力边界）。
条件/参数也可用 --condition/--params 传 JSON 对象。
默认无规则不自动执行；tick 不常驻、不启动 Listener/SCM、
不发网络请求。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.automation_rules import (  # noqa: E402
    RuleEngine, RuleError, collect_rules, format_rules)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _json_arg(raw: str | None, label: str) -> dict:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise RuleError(f"{label} 不是合法 JSON：{exc}")
    if not isinstance(value, dict):
        raise RuleError(f"{label} 须为 JSON 对象")
    return value


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None,
                        help="平台根目录（默认仓库根）")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command")
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument("--json", action="store_true",
                             default=argparse.SUPPRESS)
    sub.add_parser("list", help="规则列表", parents=[json_parent])
    add = sub.add_parser("add", help="添加规则",
                         parents=[json_parent])
    add.add_argument("--name", required=True)
    add.add_argument("--event", required=True,
                     help="alert_raised/task_failed/health_below/"
                          "schedule/queue_idle/scheduler_stale")
    add.add_argument("--action", required=True,
                     help="enqueue_task/generate_report/"
                          "create_backup/notify_alert")
    add.add_argument("--condition", default=None,
                     help="条件 JSON 对象")
    add.add_argument("--params", default=None, help="参数 JSON 对象")
    add.add_argument("--severity", default=None,
                     help="alert_raised 过滤 / notify_alert 级别")
    add.add_argument("--source", default=None, help="事件来源过滤")
    add.add_argument("--category", default=None, help="告警类别过滤")
    add.add_argument("--threshold", type=int, default=None,
                     help="health_below 健康分阈值")
    add.add_argument("--stale-seconds", type=int, default=None,
                     help="scheduler_stale 未 tick 阈值秒（默认 1800）")
    add.add_argument("--interval", type=int, default=None,
                     help="schedule 间隔秒数（>=300）")
    add.add_argument("--daily-at", default=None,
                     help="schedule 每日时刻 HH:MM")
    add.add_argument("--payload", default=None,
                     help="enqueue_task 任务文本")
    add.add_argument("--title", default=None)
    add.add_argument("--priority", type=int, default=None)
    add.add_argument("--message", default=None,
                     help="notify_alert 消息")
    add.add_argument("--keep", type=int, default=None,
                     help="create_backup 保留份数")
    add.add_argument("--output", default=None,
                     help="generate_report 输出路径 "
                          "data/reports/<名称>.md")
    add.add_argument("--cooldown", type=int, default=3600,
                     help="冷却秒数（默认 3600，下限 60）")
    add.add_argument("--daily-limit", type=int, default=10,
                     help="每日触发上限（默认 10）")
    add.add_argument("--disabled", action="store_true",
                     help="添加后先禁用")
    for name in ("enable", "disable", "remove"):
        cmd = sub.add_parser(name)
        cmd.add_argument("rule")
    sub.add_parser("tick", help="单步评估全部启用规则",
                   parents=[json_parent])
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else ROOT
    data_dir = Path(args.data_dir) if args.data_dir else root / "data"
    engine = RuleEngine(data_dir / "agent_state.sqlite3",
                        root=root, data_dir=data_dir)
    command = args.command or "list"

    try:
        if command == "list":
            data = collect_rules(data_dir)
            print(json.dumps(data, ensure_ascii=False, indent=2)
                  if args.json else format_rules(data))
            return 0
        if command == "add":
            condition = _json_arg(args.condition, "--condition")
            params = _json_arg(args.params, "--params")
            if args.event == "alert_raised":
                for key in ("severity", "source", "category"):
                    value = getattr(args, key)
                    if value:
                        condition[key] = value
            elif args.event == "task_failed" and args.source:
                condition["source"] = args.source
            elif args.event == "health_below" \
                    and args.threshold is not None:
                condition["threshold"] = args.threshold
            elif args.event == "scheduler_stale" \
                    and args.stale_seconds is not None:
                condition["stale_after_seconds"] = args.stale_seconds
            elif args.event == "schedule":
                if args.interval is not None:
                    condition["interval_seconds"] = args.interval
                if args.daily_at:
                    condition["daily_at"] = args.daily_at
            if args.action == "enqueue_task":
                if args.payload:
                    params["payload"] = args.payload
                if args.title:
                    params["title"] = args.title
                if args.priority is not None:
                    params["priority"] = args.priority
            elif args.action == "notify_alert":
                if args.message:
                    params["message"] = args.message
                if args.severity:
                    params["severity"] = args.severity
            elif args.action == "create_backup" \
                    and args.keep is not None:
                params["keep"] = args.keep
            elif args.action == "generate_report":
                if args.output:
                    params["output_path"] = args.output
                if args.title:
                    params["title"] = args.title
            rule = engine.add_rule(
                args.name, args.event, args.action,
                condition=condition, params=params,
                cooldown_seconds=args.cooldown,
                daily_limit=args.daily_limit,
                enabled=not args.disabled)
            if args.json:
                print(json.dumps(rule.to_dict(),
                                 ensure_ascii=False, indent=2))
            else:
                print(f"规则已添加：{rule.name}({rule.rule_id}) "
                      f"[{'已启用' if rule.enabled else '已禁用'}] "
                      f"当 {rule.event_type} 则 {rule.action_type}；"
                      "评估：py tools\\rules.py tick")
            return 0
        if command in ("enable", "disable"):
            rule = engine.set_enabled(args.rule,
                                      command == "enable")
            print(f"规则 {rule.name}({rule.rule_id}) 已"
                  f"{'启用' if rule.enabled else '禁用'}。")
            return 0
        if command == "remove":
            rule = engine.remove_rule(args.rule)
            print(f"规则 {rule.name}({rule.rule_id}) 已删除"
                  "（执行记录保留可审计）。")
            return 0
        if command == "tick":
            results = engine.tick()
            if args.json:
                print(json.dumps({"results": results},
                                 ensure_ascii=False, indent=2))
            elif not results:
                print("规则 tick：无规则触发。")
            else:
                for item in results:
                    print(f"- [{item['status']}] {item['name']} "
                          f"{item['event_type']} → "
                          f"{item['action_type']}："
                          f"{item.get('outcome') or item['detail']}")
            return 1 if any(r["status"] in ("failed",
                                            "rejected_invalid")
                            for r in results) else 0
    except RuleError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
