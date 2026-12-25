#!/usr/bin/env python3
"""任务队列 CLI（入队排队、单步 tick 消费，不常驻进程）。

    py tools\\queue.py submit 查看项目结构 [--priority 10] [--title 巡检]
    py tools\\queue.py list [--status queued] [--json]
    py tools\\queue.py status <queue_id> [--json]
    py tools\\queue.py cancel <queue_id>
    py tools\\queue.py tick [--once]
    py tools\\queue.py recover [--stale-seconds 3600]

tick 每次只认领并执行优先级最高的一个任务（同级 FIFO），执行走
对话服务既有安全门（写意图拦截、ticket/审计、审批门不变）；
失败自动进告警中心。把 tick 挂到 Windows 计划任务/cron 周期
运行即可异步排队干活；本工具自身不常驻、不启动 Listener/SCM。
"""
from __future__ import annotations

# 防标准库影子：本文件名为 queue.py，tools/ 在 sys.path 时
# `import queue`（如 concurrent.futures）会误载本文件。被当作
# queue 模块导入时，转而加载并冒充真正的标准库 queue。
if __name__ == "queue":
    import importlib.util as _ilu
    import sys as _sys
    import sysconfig as _sysconfig
    from pathlib import Path as _Path
    _spec = _ilu.spec_from_file_location(
        "queue", _Path(_sysconfig.get_path("stdlib")) / "queue.py")
    _stdlib_queue = _ilu.module_from_spec(_spec)
    _sys.modules["queue"] = _stdlib_queue
    _spec.loader.exec_module(_stdlib_queue)
    globals().update(_stdlib_queue.__dict__)
else:
    import argparse
    import json
    import sys
    from pathlib import Path

    ROOT = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(ROOT / "src"))

    from xg_platform.task_queue import TaskQueue  # noqa: E402


    def _utf8_stdio() -> None:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass


    def _print_task(task) -> None:
        print(f"{task.queue_id}  [{task.status}]  优先级 {task.priority}  "
              f"「{task.title}」  来源 {task.source}  "
              f"入队 {task.created_at}"
              + (f"  结果 {task.result_status}"
                 if task.result_status else ""))
        if task.summary:
            print(f"  {task.summary[:300]}")


    def main(argv: list[str] | None = None) -> int:
        _utf8_stdio()
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--data-dir", default=None)
        parser.add_argument("--registry", default=None)
        sub = parser.add_subparsers(dest="command", required=True)

        submit = sub.add_parser("submit", help="提交任务入队")
        submit.add_argument("payload", nargs="+", help="任务文本")
        submit.add_argument("--priority", type=int, default=0,
                            help="优先级 -100..100，越大越先（默认 0）")
        submit.add_argument("--title", default=None)
        submit.add_argument("--idempotency-key", default=None,
                            help="同 key 的 queued/running 任务不重复入队")

        listing = sub.add_parser("list", help="查看队列（排队顺序）")
        listing.add_argument("--status", default=None)
        listing.add_argument("--limit", type=int, default=20)
        listing.add_argument("--json", action="store_true")

        status = sub.add_parser("status", help="查询单个任务结果")
        status.add_argument("queue_id")
        status.add_argument("--json", action="store_true")

        cancel = sub.add_parser("cancel", help="取消 queued 任务")
        cancel.add_argument("queue_id")

        tick = sub.add_parser("tick", help="单步消费一个任务（不常驻）")
        tick.add_argument("--once", action="store_true",
                          help="只执行一个后退出（唯一模式）")
        tick.add_argument("--worker-id", default="cli-worker")

        recover = sub.add_parser(
            "recover", help="回收 stale running（标记失败，不重放）")
        recover.add_argument("--stale-seconds", type=int, default=3600)

        args = parser.parse_args(argv)
        data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
        queue = TaskQueue(data_dir / "agent_state.sqlite3")
        try:
            if args.command == "submit":
                task = queue.submit(
                    " ".join(args.payload), title=args.title,
                    priority=args.priority, source="cli",
                    idempotency_key=args.idempotency_key)
                print("已入队：")
                _print_task(task)
            elif args.command == "list":
                tasks = queue.list_tasks(status=args.status,
                                         limit=args.limit)
                if args.json:
                    print(json.dumps(
                        {"counts": queue.counts(),
                         "tasks": [t.to_dict() for t in tasks]},
                        ensure_ascii=False, indent=2))
                    return 0
                counts = queue.counts()
                print(f"队列：queued {counts['queued']} · "
                      f"running {counts['running']} · "
                      f"done {counts['done']} · "
                      f"failed {counts['failed']} · "
                      f"cancelled {counts['cancelled']}")
                if not tasks:
                    print("暂无任务。用 submit 入队。")
                for task in tasks:
                    _print_task(task)
            elif args.command == "status":
                task = queue.get(args.queue_id)
                if task is None:
                    print(f"未找到队列任务 {args.queue_id}。")
                    return 1
                if args.json:
                    print(json.dumps(task.to_dict(),
                                     ensure_ascii=False, indent=2))
                    return 0
                _print_task(task)
                print(f"  任务：{task.payload}")
                if task.output:
                    print("--- 产出 ---")
                    print(task.output[:3000])
                if task.audit_id:
                    print(f"审计记录: {task.audit_id}")
            elif args.command == "cancel":
                task = queue.cancel(args.queue_id)
                print("已取消（未执行）：")
                _print_task(task)
            elif args.command == "tick":
                from xg_platform.agent_chat import build_chat_service
                service = build_chat_service(
                    root=ROOT, data_dir=data_dir,
                    registry_path=Path(args.registry)
                    if args.registry else None)
                outcome = service.tick_queue(worker_id=args.worker_id)
                if outcome is None:
                    print("队列为空，本格无任务可执行。")
                    return 0
                print(f"{outcome.queue_id}「{outcome.title}」"
                      f" → {outcome.status}"
                      + (f" / 审计 {outcome.verdict}"
                         if outcome.verdict else ""))
                print(f"  {outcome.summary[:500]}")
                if outcome.alert_created:
                    print("  ⚠ 已生成失败告警（/alerts 查看）。")
                return 0 if outcome.status == "done" else 1
            elif args.command == "recover":
                recovered = queue.recover_stale(
                    stale_after_seconds=args.stale_seconds)
                if not recovered:
                    print("无 stale running 任务需回收。")
                for task in recovered:
                    print(f"已回收 {task.queue_id}「{task.title}」"
                          "→ failed（结果未知，未自动重放，已告警）")
        except ValueError as exc:
            print(f"拒绝：{exc}")
            return 1
        return 0


    if __name__ == "__main__":
        raise SystemExit(main())
