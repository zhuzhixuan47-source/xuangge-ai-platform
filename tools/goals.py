"""目标管理 CLI：create / list / run / status（自主任务循环，零成本）。

用法：
  py tools/goals.py create --title 巡检 --description "查看项目结构；查看系统信息" --accept "src" --max-steps 10 --max-cost 0.10
      [--lifetime-max-steps 100 --lifetime-max-cost 1.0]
      终身预算为跨运行累计上限（默认单次预算 10 倍，硬顶
      500 步/50 USD），耗尽后拒绝再跑，须显式调高才可继续
  py tools/goals.py list
  py tools/goals.py run <goal_id>
  py tools/goals.py status <goal_id>
  py tools/goals.py recover [--stale-seconds 3600]
      回收进程中断遗留的 running 目标（结果未知，不自动重放）
  py tools/goals.py plan <goal_id>   预览子目标树/依赖/预算分配
      （含相似成功路径复用判定，不执行）
  py tools/goals.py templates        成功路径模板库列表
run 默认开启自主性深化：子目标树自规划、每步产出自检低分
换策略重试（有界）、相似成功路径复用；--no-autonomy 关闭。
run 走 AgentChatService（分解/只读执行/审计/记忆），单次与终身
步数/成本预算双硬上限，超限自动停并上报；调单次预算不自动放大
终身预算，run --lifetime-max-steps/--lifetime-max-cost 显式调整。
不启动 Listener/SCM，不发真实请求。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_autonomy import (  # noqa: E402
    AutonomyError, ExperienceTemplateStore)
from xg_platform.agent_goals import (  # noqa: E402
    GoalError, GoalRunner, GoalStore, StepResult)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _store(data_dir: Path) -> GoalStore:
    return GoalStore(data_dir / "agent_state.sqlite3")


def _print_goal(goal, store=None) -> None:
    line = (f"{goal.goal_id}\t{goal.status}\t{goal.title}\t"
            f"步数 {goal.steps_used}/{goal.max_steps}\t"
            f"成本 {goal.cost_used_usd}/{goal.max_cost_usd} USD")
    if store is not None:
        usage = store.lifetime_usage(goal.goal_id)
        line += (f"\t终身步数 {usage['lifetime_steps_used']}/"
                 f"{usage['lifetime_max_steps']}"
                 f"\t终身成本 {usage['lifetime_cost_used_usd']}/"
                 f"{usage['lifetime_max_cost_usd']} USD"
                 + ("\t终身预算已耗尽" if usage["exhausted"] else ""))
    print(line + (f"\t审计 {goal.verdict}" if goal.verdict else ""))


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("--json", action="store_true")
    create.add_argument("--title", required=True)
    create.add_argument("--description", required=True)
    create.add_argument("--accept", action="append", required=True,
                        help="验收标准标记（须出现在产出中），可多次")
    create.add_argument("--max-steps", type=int, default=10)
    create.add_argument("--max-cost", default="0.10")
    create.add_argument("--lifetime-max-steps", type=int, default=None,
                        help="终身累计步数上限（默认单次 10 倍）")
    create.add_argument("--lifetime-max-cost", default=None,
                        help="终身累计成本上限 USD（默认单次 10 倍）")
    list_parser = sub.add_parser("list")
    list_parser.add_argument("--json", action="store_true")
    run = sub.add_parser("run")
    run.add_argument("goal_id")
    run.add_argument("--json", action="store_true")
    run.add_argument("--max-steps", type=int, default=None,
                     help="重跑时调整步数预算")
    run.add_argument("--max-cost", default=None,
                     help="重跑时调整成本预算")
    run.add_argument("--lifetime-max-steps", type=int, default=None,
                     help="显式调整终身累计步数上限")
    run.add_argument("--lifetime-max-cost", default=None,
                     help="显式调整终身累计成本上限 USD")
    run.add_argument("--no-autonomy", action="store_true",
                     help="关闭自规划树/自检/经验复用（旧口径）")
    plan_parser = sub.add_parser("plan")
    plan_parser.add_argument("goal_id")
    plan_parser.add_argument("--json", action="store_true")
    templates_parser = sub.add_parser("templates")
    templates_parser.add_argument("--json", action="store_true")
    status = sub.add_parser("status")
    status.add_argument("goal_id")
    status.add_argument("--json", action="store_true")
    recover = sub.add_parser("recover")
    recover.add_argument("--json", action="store_true")
    recover.add_argument("--stale-seconds", type=int, default=3600,
                         help="running 超过该秒数未更新才回收")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
    store = _store(data_dir)
    try:
        if args.command == "create":
            goal = store.create(
                title=args.title, description=args.description,
                acceptance=args.accept, max_steps=args.max_steps,
                max_cost_usd=args.max_cost,
                lifetime_max_steps=args.lifetime_max_steps,
                lifetime_max_cost_usd=args.lifetime_max_cost)
            if args.json:
                print(json.dumps(goal.to_dict(), ensure_ascii=False, allow_nan=False))
            else:
                _print_goal(goal, store)
                print(f"验收标准：{'；'.join(goal.acceptance)}")
            return 0
        if args.command == "list":
            goals = store.list()
            if args.json:
                print(json.dumps(
                    [{**g.to_dict(),
                      "lifetime_usage": store.lifetime_usage(g.goal_id)}
                     for g in goals], ensure_ascii=False, allow_nan=False))
            elif not goals:
                print("暂无目标。用 create 创建。")
            else:
                for goal in goals:
                    _print_goal(goal, store)
            return 0
        if args.command == "status":
            goal = store.get(args.goal_id)
            if goal is None:
                print(f"未知目标 {args.goal_id!r}，用 list 查看。")
                return 2
            steps = store.steps(args.goal_id)
            if args.json:
                print(json.dumps(
                    {"goal": goal.to_dict(),
                     "lifetime_usage": store.lifetime_usage(args.goal_id),
                     "steps": steps,
                     "audit": store.audit_events(args.goal_id)},
                    ensure_ascii=False, allow_nan=False))
            else:
                _print_goal(goal, store)
                print(f"描述：{goal.description}")
                print(f"验收标准：{'；'.join(goal.acceptance)}")
                if goal.summary:
                    print(f"摘要：{goal.summary}")
                for step in steps:
                    print(f"  步{step['step_index'] + 1}"
                          f"#{step['attempt']} {step['status']} "
                          f"决策={step['decision']} "
                          f"成本={step['cost_usd']} "
                          f"{step['task'][:60]}")
            return 0
        if args.command == "recover":
            recovered = store.recover_interrupted(
                stale_after_seconds=args.stale_seconds)
            if args.json:
                print(json.dumps(recovered, ensure_ascii=False, allow_nan=False))
            elif not recovered:
                print("无中断遗留目标（新鲜 running 不动）。")
            else:
                for item in recovered:
                    print(f"已回收 {item['goal_id']}\t{item['title']}"
                          " → failed（结果未知，未自动重放，"
                          "确认后可 run 重跑）")
            return 0
        if args.command == "plan":
            goal = store.get(args.goal_id)
            if goal is None:
                print(f"未知目标 {args.goal_id!r}，用 list 查看。")
                return 2
            runner = GoalRunner(
                store, lambda *_a: StepResult(status="failed"),
                autonomy=True)
            plan = runner.build_plan(goal)
            if args.json:
                print(json.dumps(plan.to_dict(), ensure_ascii=False, allow_nan=False))
            else:
                print(plan.render_tree())
            return 0
        if args.command == "templates":
            templates = ExperienceTemplateStore(
                data_dir / "agent_state.sqlite3").list()
            if args.json:
                print(json.dumps([t.to_dict() for t in templates],
                                 ensure_ascii=False, allow_nan=False))
            elif not templates:
                print("暂无成功路径模板（目标完成审计 PASS 后沉淀）。")
            else:
                for template in templates:
                    print(f"{template.template_id}\t{template.title}"
                          f"\t{len(template.leaf_tasks)} 步"
                          f"\t源目标 {template.source_goal_id}")
            return 0
        # run
        goal = store.get(args.goal_id)
        if goal is None:
            print(f"未知目标 {args.goal_id!r}，用 list 查看。")
            return 2
        if args.max_steps is not None or args.max_cost is not None \
                or args.lifetime_max_steps is not None \
                or args.lifetime_max_cost is not None:
            store.update(
                args.goal_id, max_steps=args.max_steps,
                max_cost_usd=args.max_cost,
                lifetime_max_steps=args.lifetime_max_steps,
                lifetime_max_cost_usd=args.lifetime_max_cost)
        from xg_platform.agent_chat import AgentChatService
        service = AgentChatService(
            root=ROOT, data_dir=data_dir,
            registry_path=ROOT / "config" / "agents.json")
        if not service.session_executor_enabled:
            print("engineering 只读执行器未启用，目标不执行。")
            return 2

        def executor(task, _goal, _index) -> StepResult:
            reply = service.handle_text(task, source=f"goal:{goal.goal_id}")
            # 技能放大计量：命中技能按实际技能步数回报，
            # 目标预算按实扣减，不以一步冒充多步。
            return StepResult(
                status="completed" if reply.status == "completed"
                else reply.status,
                output=reply.output, summary=reply.summary,
                audit_id=reply.audit_id,
                step_units=max(1, reply.skill_steps))

        runner = GoalRunner(store, executor, memory=service.memory,
                            improvement=service.improvement,
                            autonomy=not args.no_autonomy)
        result = runner.run(args.goal_id)
        if args.json:
            print(json.dumps(result.to_dict(), ensure_ascii=False, allow_nan=False))
        else:
            print(f"目标 {result.goal_id}：{result.status}"
                  + (f" · 审计 {result.verdict}" if result.verdict
                     else "")
                  + f" · {result.steps_used} 步 · 模拟成本 "
                    f"{result.cost_used_usd} USD"
                  + f" · 终身累计 {result.lifetime_steps_used}/"
                    f"{result.lifetime_max_steps} 步、"
                    f"{result.lifetime_cost_used_usd}/"
                    f"{result.lifetime_max_cost_usd} USD")
            print(f"决策链：{' → '.join(result.decisions)}")
            if runner.last_plan is not None:
                print(runner.last_plan.render_tree())
            if result.self_check_scores:
                print("自检分：" + ", ".join(
                    f"{score:.2f}"
                    for score in result.self_check_scores))
            print(result.summary)
        return 0 if result.status == "completed" else 1
    except (GoalError, AutonomyError, ValueError, OverflowError,
            TypeError) as exc:
        print(f"目标错误：{exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
