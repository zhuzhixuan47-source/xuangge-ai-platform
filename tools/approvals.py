"""Human approval CLI for agent file-write requests.

Usage (project root):
  py tools\\approvals.py list [--status pending]
  py tools\\approvals.py show <request_id>
  py tools\\approvals.py approve <request_id> [--by Cameron]
  py tools\\approvals.py reject <request_id> [--by Cameron]

Running this CLI is the human decision point: approving here is what
allows the agent loop to execute that one write, once, before expiry.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.write_approval import (  # noqa: E402
    AutoApprovePolicy, WriteApprovalError, WriteApprovalGate,
    load_write_policy, save_write_policy,
)


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description="写请求审批队列")
    parser.add_argument("--db", default=str(ROOT / "data" / "approvals.sqlite3"),
                        help="approval queue sqlite path")
    parser.add_argument("--config",
                        default=str(ROOT / "config" / "write_policy.json"),
                        help="auto-approve policy config path")
    sub = parser.add_subparsers(dest="command", required=True)
    list_parser = sub.add_parser("list", help="列出写请求")
    list_parser.add_argument("--status", default=None)
    policy_parser = sub.add_parser("policy", help="自动批准策略开关")
    policy_parser.add_argument("action", nargs="?", default="show",
                               choices=("show", "on", "off"))
    audit_parser = sub.add_parser("audit", help="查看请求审计轨迹")
    audit_parser.add_argument("request_id")
    for name in ("show", "approve", "reject"):
        item = sub.add_parser(name)
        item.add_argument("request_id")
        item.add_argument("--by", default="Cameron")
    args = parser.parse_args(argv)

    gate = WriteApprovalGate.from_config(
        root=ROOT, db_path=args.db, config_path=args.config)
    try:
        if args.command == "list":
            requests = gate.list_requests(args.status)
            if not requests:
                print("审批队列为空。")
            for req in requests:
                print(f"{req['request_id']}  [{req['status']}]  "
                      f"{req['agent_id']} -> {req['path']}  "
                      f"过期 {req['expires_at']}  {req['summary']}")
        elif args.command == "show":
            req = gate.get(args.request_id)
            if req is None:
                print("未找到该请求。")
                return 1
            for key in ("request_id", "status", "agent_id", "path",
                        "summary", "created_at", "expires_at",
                        "decided_by", "content_sha256"):
                print(f"{key}: {req[key]}")
            print("--- diff 预览 ---")
            print(req["diff_preview"] or "(无差异)")
        elif args.command == "policy":
            policy = load_write_policy(args.config)
            if args.action in ("on", "off"):
                policy = AutoApprovePolicy(
                    enabled=args.action == "on",
                    max_bytes=policy.max_bytes,
                    rate_limit=policy.rate_limit,
                    rate_window_seconds=policy.rate_window_seconds,
                    denied_prefixes=policy.denied_prefixes)
                save_write_policy(args.config, policy)
            print(f"auto_approve: {'开启（限定范围）' if policy.enabled else '关闭（人工审批）'}"
                  f"  上限 {policy.max_bytes}B  速率 {policy.rate_limit}/"
                  f"{policy.rate_window_seconds}s  排除 {list(policy.denied_prefixes)}")
        elif args.command == "audit":
            trail = gate.audit_trail(args.request_id)
            if not trail:
                print("无审计记录。")
                return 1
            for entry in trail:
                print(f"{entry['at']}  {entry['event']}  "
                      f"{entry['actor']}  {entry['detail']}")
        else:
            req = gate.decide(args.request_id,
                              approve=args.command == "approve",
                              decided_by=args.by)
            print(f"{req['request_id']} 已{req['status']}：{req['path']}")
    except WriteApprovalError as exc:
        print(f"拒绝：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
