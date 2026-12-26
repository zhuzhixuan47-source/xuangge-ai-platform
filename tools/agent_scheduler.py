#!/usr/bin/env python3
"""定时只读巡检调度 CLI（单步 tick，不常驻进程）。

    py tools\\agent_scheduler.py init-default
    py tools\\agent_scheduler.py add --name 项目巡检 --daily 09:00 ^
        --goal 做一次项目巡检 --tool project.list_directory ^
        --arguments "{\\"path\\": \\".\\"}"
    py tools\\agent_scheduler.py list
    py tools\\agent_scheduler.py tick --once
    py tools\\agent_scheduler.py alerts

把 tick --once 挂到 Windows 计划任务/cron 周期运行即可自主巡检；
本工具自身不常驻、不启动 Listener/SCM。任务工具限只读 allowlist，
失败落执行记录 + 告警审计。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import build_chat_service  # noqa: E402
from xg_platform.agent_scheduler import AgentScheduler  # noqa: E402


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _service(args):
    return build_chat_service(
        root=ROOT,
        data_dir=Path(args.data_dir) if args.data_dir else None,
        registry_path=Path(args.registry) if args.registry else None)


def _print_job(job) -> None:
    schedule = f"每 {job.interval_seconds}s" \
        if job.schedule_type == "interval" else f"每日 {job.daily_time}"
    print(f"{job.job_id}  「{job.name}」 {schedule}  "
          f"{'启用' if job.enabled else '停用'}  "
          f"工具 {job.tool_id}  下次 {job.next_run_at}  "
          f"上次 {job.last_status or '未运行'}  目标：{job.goal}")


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--registry", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="添加只读巡检任务")
    add.add_argument("--name", required=True)
    add.add_argument("--goal", required=True)
    add.add_argument("--tool", default="project.list_directory")
    add.add_argument("--arguments", default="{}",
                     help='工具参数 JSON，如 {"path": ""}')
    add.add_argument("--interval", type=int, default=None,
                     help="间隔秒数（>=60）")
    add.add_argument("--daily", default=None, help="每日时刻 HH:MM")
    add.add_argument("--job-id", default=None)
    add.add_argument("--run-now", action="store_true",
                     help="下一次 tick 立即到期")

    sub.add_parser("init-default", help="创建默认巡检（每日项目+每小时系统）")
    sub.add_parser("list", help="列出定时任务")
    for name in ("enable", "disable", "remove"):
        item = sub.add_parser(name)
        item.add_argument("job_id")
    tick = sub.add_parser("tick", help="推进一格调度（不常驻）")
    tick.add_argument("--once", action="store_true", required=True,
                      help="只推进一格后退出（唯一模式）")
    tick.add_argument("--now", default=None,
                      help="ISO8601 时刻（测试/补跑用，默认当前时间）")
    sub.add_parser("alerts", help="查看未确认告警")
    sub.add_parser("runs", help="查看最近执行记录")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
    scheduler = AgentScheduler(data_dir / "agent_state.sqlite3")
    try:
        if args.command == "add":
            try:
                arguments = json.loads(args.arguments)
            except ValueError:
                print("拒绝：--arguments 不是合法 JSON。")
                return 1
            if not isinstance(arguments, dict):
                print("拒绝：--arguments 必须是 JSON 对象。")
                return 1
            job = scheduler.add_job(
                name=args.name, goal=args.goal, tool_id=args.tool,
                arguments=arguments, interval_seconds=args.interval,
                daily_time=args.daily, job_id=args.job_id,
                run_immediately=args.run_now)
            print("已添加：")
            _print_job(job)
        elif args.command == "init-default":
            defaults = (
                dict(job_id="daily-project-inspection",
                     name="每日项目巡检", daily_time="09:00",
                     goal="做一次项目巡检，查看项目结构",
                     tool_id="project.list_directory",
                     arguments={"path": ""}),
                dict(job_id="hourly-system-info", name="每小时系统信息",
                     interval_seconds=3600, goal="查看系统信息",
                     tool_id="project.system_info", arguments={}),
            )
            for spec in defaults:
                if scheduler.get_job(spec["job_id"]) is None:
                    _print_job(scheduler.add_job(**spec))
                else:
                    print(f"{spec['job_id']} 已存在，跳过。")
        elif args.command == "list":
            jobs = scheduler.list_jobs()
            if not jobs:
                print("暂无定时任务。")
            for job in jobs:
                _print_job(job)
        elif args.command in ("enable", "disable"):
            _print_job(scheduler.set_enabled(
                args.job_id, args.command == "enable"))
        elif args.command == "remove":
            print("已删除。" if scheduler.remove_job(args.job_id)
                  else "未找到该任务。")
            return 0
        elif args.command == "tick":
            now = datetime.fromisoformat(args.now) if args.now else None
            service = _service(args)
            # 调度整合：先评估自动化规则（默认无规则零执行，
            # 动作白名单+冷却/每日上限），再跑定时与队列。
            rule_results = service.tick_rules(now=now)
            for item in rule_results:
                print(f"规则 {item['name']} [{item['status']}] "
                      f"{item['event_type']} → {item['action_type']}："
                      f"{item.get('outcome') or item['detail']}")
            outcomes = service.tick_scheduler(now=now)
            if not outcomes:
                print("本格无到期定时任务。")
            failed = 0
            for outcome in outcomes:
                print(f"{outcome.job_id}「{outcome.name}」"
                      f" → {outcome.status}"
                      + (f" / 审计 {outcome.verdict}"
                         if outcome.verdict else "")
                      + f" · 下次 {outcome.next_run_at}")
                print(f"  {outcome.summary}")
                if outcome.alert_created:
                    failed += 1
                    print("  ⚠ 已生成失败告警（alerts 查看）。")
            # 调度整合：同一格再单步消费一个队列任务（不常驻）。
            queued = service.tick_queue(worker_id="scheduler-worker",
                                        now=now)
            print("调度心跳已落表（tools/scheduler_setup.py "
                  "status 查看上次/下次 tick）。")
            if queued is None:
                print("任务队列为空。")
            else:
                print(f"队列 {queued.queue_id}「{queued.title}」"
                      f" → {queued.status}")
                print(f"  {queued.summary[:300]}")
                if queued.alert_created:
                    failed += 1
                    print("  ⚠ 已生成失败告警（alerts 查看）。")
            return 1 if failed else 0
        elif args.command == "alerts":
            alerts = scheduler.alerts(unacknowledged_only=True)
            if not alerts:
                print("无未确认告警。")
            for alert in alerts:
                print(f"[{alert['at']}] {alert['severity']} "
                      f"{alert['job_id']}：{alert['message']}")
        elif args.command == "runs":
            runs = scheduler.recent_runs(10)
            if not runs:
                print("暂无执行记录。")
            for run in runs:
                print(f"[{run.started_at}] {run.job_id} → {run.status}"
                      + (f" / {run.verdict}" if run.verdict else "")
                      + f" {run.summary[:120]}")
    except ValueError as exc:
        print(f"拒绝：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
