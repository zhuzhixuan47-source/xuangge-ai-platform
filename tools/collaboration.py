#!/usr/bin/env python3
"""多智能体协作 CLI：专长路由 / 研究→执行→审计流水线 / 角色名册。

用法（仓库根目录）：
  py tools\\collaboration.py roles [--json]
  py tools\\collaboration.py route "分析 BTC 行情" [--domain quant]
  py tools\\collaboration.py pipeline "查看项目结构" [--path src]
  py tools\\collaboration.py memory [--namespace engineering]

零成本离线：未启用专业智能体只规划不执行；执行走只读闭环
ticket/审计门；不启动 Listener/SCM，不发真实请求。

bid/assign-batch/arbitrate/performance 为离线模拟命令：轻量
构造（只读注册表 + 会话级 engineering 只读覆盖，与对话入口
同口径），不构造对话服务、不建任何数据库、不碰 --data-dir。
bid 退出码：0=assigned，3=plan_only（只规划不执行，与可执行
中标区分），1=queued/no_bidder/escalated/rejected，2=参数拒绝。
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import build_chat_service  # noqa: E402
from xg_platform.specialist_collaboration import (  # noqa: E402
    CollaborationError)
from xg_platform.team_orchestration import (  # noqa: E402
    BidTask, ConflictArbiter, PerformanceRecord, Proposal,
    TeamAuction, TeamPerformance)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


_SIMULATION_COMMANDS = ("bid", "assign-batch", "arbitrate",
                        "performance")


def _lightweight_runtime(registry_arg: str | None):
    """模拟命令轻量构造：只读注册表，不建库/不构造对话服务。

    与对话入口同口径的会话级覆盖：engineering 以最小只读权限
    （仅 project.read）启用，内存覆盖不改持久配置；其余角色
    保持注册表状态（未启用只规划、审计员只裁决）。
    """
    from xg_platform.agent_runtime import AgentRuntime
    registry_path = Path(registry_arg) if registry_arg else \
        ROOT / "config" / "agents.json"
    runtime = AgentRuntime(registry_path)
    engineering = runtime.agents.get("engineering")
    if engineering is not None:
        runtime.agents["engineering"] = replace(
            engineering, enabled=True,
            permissions=("project.read",))
    return runtime


def _run_simulation(args, runtime) -> int:
    """bid/assign-batch/arbitrate/performance 离线模拟（不建库）。"""
    try:
        if args.command == "bid":
            loads = {}
            if args.load:
                for part in args.load.split(","):
                    agent_id, sep, value = part.partition("=")
                    if not sep or not value.isdigit():
                        raise CollaborationError(
                            "--load format agent=n,agent=n")
                    agent_id = agent_id.strip()
                    if not agent_id or agent_id in loads:
                        raise CollaborationError(
                            "--load agent must be non-empty "
                            "and unique")
                    loads[agent_id] = int(value)
            result = TeamAuction(runtime).award(
                BidTask("bid-1", " ".join(args.goal),
                        domain=args.domain,
                        capability=args.capability,
                        complexity=args.complexity),
                loads=loads)
            if args.json:
                print(json.dumps(result.to_dict(),
                                 ensure_ascii=False, indent=2))
            else:
                print(f"竞标结果：{result.status} · {result.reason}")
                for item in result.bids:
                    print(f"- {item.agent_name}({item.agent_id}) "
                          f"{item.mode} 分 {item.score:.3f} "
                          f"{item.reason}")
                print("离线模拟：中标不构成执行授权。")
            # plan_only 独立退出码 3：只规划不执行，
            # 与 assigned 区分（status 同时明确标注）。
            if result.status == "assigned":
                return 0
            if result.status == "plan_only":
                return 3
            return 1
        if args.command == "assign-batch":
            tasks = [
                BidTask("t1", "查看项目结构与代码文件", priority=10),
                BidTask("t2", "分析 BTC 行情回测策略研究", priority=5),
                BidTask("t3", "巡检系统配置与测试", priority=8),
                BidTask("t4", "全球新闻情报与宏观政策", priority=1),
                BidTask("t5", "营销文案与商业运营推广", priority=1),
            ]
            payload = TeamAuction(
                runtime).assign_batch(tasks)
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                for item in payload["results"]:
                    winner = item["winner"]
                    print(f"- {item['task_id']} {item['status']} "
                          + (f"→ {winner['agent_name']}"
                             if winner else item["reason"]))
                print(f"负载均衡：{payload['load_balance']} · "
                      f"最终负载 {payload['final_loads']}")
                print(payload["note"])
            return 0
        if args.command == "arbitrate":
            result = ConflictArbiter(
                runtime).arbitrate(
                "项目巡检方案冲突",
                [Proposal("engineering", "先只读巡检项目结构再报告",
                          "project.read",
                          evidence=("目录清单", "测试结果",
                                    "配置摘要", "审计记录"),
                          confidence=0.8),
                 Proposal("commander", "先汇总已有信息再决定",
                          "task.summarize",
                          evidence=("历史摘要",), confidence=0.6)])
            if args.json:
                print(json.dumps(result.to_dict(),
                                 ensure_ascii=False, indent=2))
            else:
                print(f"仲裁结果：{result.status} · "
                          f"winner_mode={result.winner_mode} · "
                          f"{result.rationale}")
                print("审计员裁决不构成写/交易授权。")
            return 0 if result.status == "upheld" else 1
        if args.command == "performance":
            payload = TeamPerformance(
                runtime).evaluate([
                PerformanceRecord(
                    "engineering", completed=18, failed=2,
                    audit_pass=16, audit_fail=2, rework=2,
                    avg_duration_s=42.0, utilization=0.9),
                PerformanceRecord(
                    "quant_research", completed=0, failed=0,
                    plan_only_demand=6, utilization=0.0),
                PerformanceRecord(
                    "commander", completed=25, failed=1,
                    audit_pass=24, audit_fail=1, rework=1,
                    avg_duration_s=18.0, utilization=0.55),
            ])
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                for row in payload["agents"]:
                    print(f"- {row['agent_name']}({row['agent_id']}) "
                          f"等级 {row['grade']} 分 {row['score']} "
                          f"成功率 {row['success_rate']:.0%} "
                          f"利用率 {row['utilization']:.0%}")
                for item in payload["suggestions"]:
                    print(f"建议[{item['kind']}] {item['detail']}")
                print(payload["note"])
            return 0
    except (CollaborationError, ValueError) as exc:
        print(f"拒绝：{exc}")
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None,
                        help="data directory (default: <repo>/data)")
    parser.add_argument("--registry", default=None,
                        help="agents registry (default: "
                             "config/agents.json)")
    sub = parser.add_subparsers(dest="command", required=True)
    roles = sub.add_parser("roles", help="角色名册与专长领域")
    roles.add_argument("--json", action="store_true")
    route = sub.add_parser("route", help="专长路由预览（不执行）")
    route.add_argument("goal", nargs="+")
    route.add_argument("--domain", default=None)
    route.add_argument("--capability", default=None)
    route.add_argument("--json", action="store_true")
    pipe = sub.add_parser(
        "pipeline", help="研究→执行→审计三段流水线")
    pipe.add_argument("goal", nargs="+")
    pipe.add_argument("--domain", default=None)
    pipe.add_argument("--tool", default="project.list_directory")
    pipe.add_argument("--path", default="")
    pipe.add_argument("--marker", action="append", default=[],
                      help="审计验收标记（可重复）")
    pipe.add_argument("--json", action="store_true")
    memory = sub.add_parser("memory", help="角色记忆区统计")
    memory.add_argument("--namespace", default=None)
    memory.add_argument("--json", action="store_true")
    bid = sub.add_parser("bid", help="专家竞标模拟（不执行）")
    bid.add_argument("goal", nargs="+")
    bid.add_argument("--domain", default=None)
    bid.add_argument("--capability", default=None,
                     help="能力覆盖（须只读/研究白名单内，"
                          "危险能力 escalated 不派单）")
    bid.add_argument("--complexity", type=int, default=1)
    bid.add_argument("--load", default=None,
                     help="模拟负载 agent=n,agent=n")
    bid.add_argument("--json", action="store_true")
    batch = sub.add_parser(
        "assign-batch", help="批量竞标负载均衡模拟（样本）")
    batch.add_argument("--sample", action="store_true", required=True)
    batch.add_argument("--json", action="store_true")
    arbitrate = sub.add_parser(
        "arbitrate", help="冲突仲裁模拟（审计员裁决，样本）")
    arbitrate.add_argument("--sample", action="store_true",
                           required=True)
    arbitrate.add_argument("--json", action="store_true")
    perf = sub.add_parser(
        "performance", help="团队绩效评估模拟（样本）")
    perf.add_argument("--sample", action="store_true", required=True)
    perf.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command in _SIMULATION_COMMANDS:
        try:
            runtime = _lightweight_runtime(args.registry)
        except (ValueError, OSError) as exc:
            print(f"拒绝：注册表不可用：{exc}")
            return 2
        return _run_simulation(args, runtime)
    service = build_chat_service(
        root=ROOT,
        data_dir=Path(args.data_dir) if args.data_dir else None,
        registry_path=Path(args.registry) if args.registry else None)
    try:
        if args.command == "roles":
            rows = service.collaboration.router.roster()
            counts = service.memory.namespace_counts()
            for row in rows:
                row["memory_count"] = counts.get(
                    row["memory_namespace"], 0)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                print("智能体团队（专长路由 · 角色记忆隔离）：")
                for row in rows:
                    state = "已启用" if row["enabled"] else "未启用"
                    print(
                        f"- {row['agent_name']}({row['agent_id']}) "
                        f"领域 {row['domain']} · {state} · 研究能力 "
                        f"{row['research_capability']} · 记忆区 "
                        f"{row['memory_namespace']}"
                        f"（{row['memory_count']} 条）")
                print("未启用角色只规划不执行；审计员只读复核。")
            return 0
        if args.command == "route":
            assignment = service.collaboration.router.route(
                " ".join(args.goal), domain=args.domain,
                capability=args.capability)
            if args.json:
                print(json.dumps(assignment.to_dict(),
                                 ensure_ascii=False, indent=2))
            else:
                print(f"派单：{assignment.agent_name}"
                      f"({assignment.agent_id}) · 领域 "
                      f"{assignment.domain} · 能力 "
                      f"{assignment.capability} · 模式 "
                      f"{assignment.mode}")
                print(assignment.reason)
            return 0 if assignment.mode != "blocked" else 2
        if args.command == "pipeline":
            result = service.collaboration.run(
                task_id=f"collab-{uuid.uuid4().hex[:12]}",
                goal=" ".join(args.goal), domain=args.domain,
                tool_id=args.tool,
                arguments={"path": args.path},
                acceptance_markers=tuple(args.marker))
            if args.json:
                print(json.dumps(result.to_dict(),
                                 ensure_ascii=False, indent=2))
            else:
                print(result.render())
            return 0 if result.status in ("completed",
                                          "planned_only") else 1
        if args.command == "memory":
            counts = service.memory.namespace_counts()
            if args.namespace:
                records = service.memory.recent(
                    10, namespace=args.namespace)
                payload = {
                    "namespace": args.namespace,
                    "count": counts.get(args.namespace, 0),
                    "recent": [{"content": r.content[:200],
                                "namespace": r.namespace,
                                "created_at": r.created_at}
                               for r in records],
                }
            else:
                payload = {"counts": counts}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False,
                                 indent=2))
            elif args.namespace:
                print(f"记忆区 {args.namespace}："
                      f"{payload['count']} 条")
                for item in payload["recent"]:
                    print(f"- {item['content']}")
            else:
                print("角色记忆区统计（shared 为共享区）：")
                for name, count in sorted(counts.items()):
                    print(f"- {name}: {count} 条")
                if not counts:
                    print("（暂无记忆）")
            return 0
    except (CollaborationError, ValueError) as exc:
        print(f"拒绝：{exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
