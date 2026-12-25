"""本地管理命令行：提供查询、规划预览和安全的任务登记，不执行实际动作。"""
import argparse
import json
from pathlib import Path

from .commander_service import CommanderService
from .model_provider import ProviderManager
from .orchestrator import Orchestrator
from .task_store import TaskStore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_PATH = PROJECT_ROOT / "config" / "agents.json"
TASKS_PATH = PROJECT_ROOT / "data" / "tasks.json"
DOMAINS = ["general", "intelligence", "quant", "engineering", "computer", "business"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="xg-platform", description="轩哥 AI 平台本地管理工具")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("agents", help="列出智能体及启用状态")
    plan = sub.add_parser("plan", help="预览任务路由，不执行任务")
    plan.add_argument("goal")
    plan.add_argument("--domain", default="general", choices=DOMAINS)
    submit = sub.add_parser("submit", help="登记低风险项目任务并生成离线规划辅助，不执行任务")
    submit.add_argument("goal")
    submit.add_argument("--domain", default="general", choices=DOMAINS)
    submit.add_argument("--action", default="read_project",
                        choices=["read_project", "offline_test", "create_backup", "edit_project"])
    tasks = sub.add_parser("tasks", help="列出本地任务")
    tasks.add_argument("--state", choices=["pending", "approved", "running", "completed", "failed", "blocked"])
    audit = sub.add_parser("audit", help="显示最近审计事件")
    audit.add_argument("--limit", type=int, default=20)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "agents":
        registry = Orchestrator(REGISTRY_PATH).agents
        for agent in registry.values():
            state = "启用" if agent.enabled else "未启用"
            print(f"{agent.id}\t{agent.name}\t{state}\t{agent.mode}")
        return 0
    store = TaskStore(TASKS_PATH)
    if args.command == "plan":
        result = Orchestrator(REGISTRY_PATH).plan(args.goal, args.domain)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "submit":
        service = CommanderService(REGISTRY_PATH, store, ProviderManager())
        result = service.submit(args.goal, domain=args.domain, action=args.action)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "tasks":
        print(json.dumps(store.list_tasks(args.state), ensure_ascii=False, indent=2))
        return 0
    if args.command == "audit":
        if args.limit < 1 or args.limit > 500:
            raise SystemExit("--limit 必须在 1 到 500 之间")
        print(json.dumps(store.audit_events()[-args.limit:], ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
