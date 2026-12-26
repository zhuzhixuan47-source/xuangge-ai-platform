#!/usr/bin/env python3
"""多智能体协作 CLI：专长路由 / 研究→执行→审计流水线 / 角色名册。

用法（仓库根目录）：
  py tools\\collaboration.py roles [--json]
  py tools\\collaboration.py route "分析 BTC 行情" [--domain quant]
  py tools\\collaboration.py pipeline "查看项目结构" [--path src]
  py tools\\collaboration.py memory [--namespace engineering]

零成本离线：未启用专业智能体只规划不执行；执行走只读闭环
ticket/审计门；不启动 Listener/SCM，不发真实请求。
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import build_chat_service  # noqa: E402
from xg_platform.specialist_collaboration import (  # noqa: E402
    CollaborationError)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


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
    args = parser.parse_args(argv)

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
