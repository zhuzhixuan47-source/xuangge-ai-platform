#!/usr/bin/env python3
"""平台健康检查 + 告警中心 CLI（离线、零成本）。

    py tools\\health.py                 健康分与问题清单（问题入告警中心）
    py tools\\health.py --json
    py tools\\health.py alerts          告警列表
    py tools\\health.py ack <alert_id>  确认告警
    py tools\\health.py verify-chains   审计哈希链校验

不启动 Listener/SCM，不发网络请求，不读凭据值。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.observability import (  # noqa: E402
    AlertStore, collect_alerts, collect_health, format_health,
    verify_audit_chains)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("alerts")
    ack = sub.add_parser("ack")
    ack.add_argument("alert_id")
    sub.add_parser("verify-chains")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"

    if args.command == "alerts":
        data = collect_alerts(data_dir)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        elif data.get("state") == "unavailable":
            print("告警中心：数据不可读（unavailable），不编造数字。")
        elif not data["alerts"]:
            print("告警中心：暂无告警。✅")
        else:
            print(f"未确认 {data['unacknowledged']} 条"
                  f"（critical {data['critical_unacknowledged']}）")
            for alert in data["alerts"]:
                state = "已确认" if alert.get("acknowledged") else "未确认"
                print(f"- [{alert.get('severity')}/{state}] "
                      f"{alert.get('alert_id')} "
                      f"({alert.get('source')}/{alert.get('category')}) "
                      f"x{alert.get('occurrences', 1)} "
                      f"{str(alert.get('message') or '')[:200]}")
        return 0
    if args.command == "ack":
        ok = AlertStore(data_dir / "agent_state.sqlite3") \
            .acknowledge(args.alert_id)
        print(f"告警 {args.alert_id} 已确认。" if ok
              else "未找到该未确认告警（可能已确认）。")
        return 0 if ok else 1
    if args.command == "verify-chains":
        chains = verify_audit_chains(data_dir)
        if args.json:
            print(json.dumps(chains, ensure_ascii=False, indent=2))
        else:
            for chain in chains:
                icon = "✅" if chain["ok"] else "❌"
                print(f"{icon} {chain['table']}（{chain['database']}）"
                      f"{chain['rows']} 行"
                      + ("；" + "；".join(chain["issues"])
                         if chain["issues"] else " 哈希链完整"))
        return 0 if all(c["ok"] for c in chains) else 1

    health = collect_health(ROOT, data_dir, raise_alerts=True)
    # 历史指标快照（趋势图数据源；节流落表，失败不影响健康检查）
    from xg_platform.metrics_history import safe_record_metric_snapshot
    safe_record_metric_snapshot(data_dir, source="health",
                                health=health, root=ROOT)
    if args.json:
        print(json.dumps(health, ensure_ascii=False, indent=2))
    else:
        print(format_health(health))
    return 0 if health["status"] == "healthy" else 1


if __name__ == "__main__":
    raise SystemExit(main())
