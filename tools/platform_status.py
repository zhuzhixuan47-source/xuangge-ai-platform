#!/usr/bin/env python3
"""Platform status self-check (offline, read-only, no secrets printed).

One command for Cameron to verify the platform state on his PC:

    py tools\\platform_status.py            (Windows, repo root)
    python3 tools/platform_status.py       (Linux)

Reports: test baseline (static count + last recorded Windows result),
component enablement (Guardian / read-only loop / model provider / OKX
skeleton), and a recent tool-audit summary when an audit DB is found or
passed via --audit-db. Never starts a Listener/service, never sends a
network request, and prints credential environment variables only as
present/absent booleans. ``--json`` emits machine-readable output.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _test_baseline() -> dict:
    static_count = 0
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        static_count += len(re.findall(
            r"^\s+def test_", path.read_text(encoding="utf-8",
                                             errors="replace"),
            flags=re.MULTILINE))
    recorded = None
    progress = ROOT / "docs" / "PROGRESS_2026-12-25.md"
    if progress.exists():
        match = re.search(r"(\d+)\s*/\s*(\d+)\s*全绿",
                          progress.read_text(encoding="utf-8",
                                             errors="replace"))
        if match:
            recorded = f"{match.group(1)}/{match.group(2)} (Windows, 2026-12-25)"
    return {"static_test_count": static_count,
            "last_recorded_windows_baseline": recorded}


def _components() -> dict:
    from xg_platform.okx_readonly import (
        OkxReadOnlyConfig, READONLY_ENDPOINTS)
    from xg_platform.openai_compatible_provider import (
        OpenAICompatibleConfig)
    from xg_platform.readonly_agent_loop import (
        OKX_TOOL_IDS, READONLY_TOOL_IDS, SANDBOX_TOOL_IDS)

    from xg_platform.plugins import collect_plugins

    provider = OpenAICompatibleConfig()
    okx = OkxReadOnlyConfig()
    plugins_data = collect_plugins(data_dir=ROOT / "data")
    guardian_modules = [
        "guardian_composition_root", "guardian_service_host",
        "guardian_dispatcher", "guardian_authorization",
        "guardian_recovery_supervisor",
    ]
    return {
        "guardian": {
            "modules_present": all(
                (ROOT / "src" / "xg_platform" / f"{m}.py").exists()
                for m in guardian_modules),
            "production_listener": "not_started (requires separate approval)",
            "scm_service": "not_installed (requires separate approval)",
        },
        "readonly_loop": {
            "project_tools": sorted(READONLY_TOOL_IDS),
            "okx_tools": sorted(OKX_TOOL_IDS),
            "okx_enabled_by_default": False,
            "sandbox_tools": sorted(SANDBOX_TOOL_IDS),
            "sandbox_enabled_by_default": False,
        },
        "plugins": {
            "total": len(plugins_data.get("plugins") or []),
            "enabled": [p["name"] for p in
                        plugins_data.get("plugins") or []
                        if p.get("enabled")],
            "enabled_by_default": False,
            "error": plugins_data.get("error"),
        },
        "model_provider": {
            "base_url": provider.base_url,
            "model": provider.model,
            "transport_enabled": provider.transport_enabled,
            "api_key_env_present": bool(
                os.environ.get(provider.api_key_env)),
        },
        "okx_readonly": {
            "base_url": okx.base_url,
            "transport_enabled": okx.transport_enabled,
            "simulated_trading": okx.simulated_trading,
            "allowlisted_get_endpoints": sorted(READONLY_ENDPOINTS),
            "write_endpoints": "hard-denied in code (GET-only allowlist)",
            "credential_env_present": {
                name: bool(os.environ.get(name)) for name in (
                    okx.api_key_env, okx.api_secret_env,
                    okx.passphrase_env)},
        },
    }


def _audit_summary(audit_db: str | None) -> dict:
    candidates = [Path(audit_db)] if audit_db else [
        ROOT / "data" / "tool_audit.sqlite3",
        ROOT / "data" / "audit.sqlite3",
    ]
    for path in candidates:
        if not path.exists():
            continue
        try:
            with closing(sqlite3.connect(
                    Path(path).expanduser().resolve()
                        .as_uri() + "?mode=ro", uri=True)) as db:
                rows = db.execute(
                    "SELECT at, agent_id, tool_id, status FROM tool_audit "
                    "ORDER BY at DESC LIMIT 5").fetchall()
                total = db.execute(
                    "SELECT COUNT(*) FROM tool_audit").fetchone()[0]
        except sqlite3.Error as exc:
            return {"database": str(path), "error": type(exc).__name__}
        return {
            "database": str(path),
            "total_rows": total,
            "recent": [
                {"at": r[0], "agent_id": r[1], "tool_id": r[2],
                 "status": r[3]} for r in rows],
        }
    return {"database": None,
            "detail": "no audit DB found (pass --audit-db PATH)"}


def collect_status(audit_db: str | None = None) -> dict:
    return {
        "platform": "轩哥AI智能体平台",
        "root": str(ROOT),
        "python": sys.version.split()[0],
        "os": os.name,
        "tests": _test_baseline(),
        "components": _components(),
        "audit": _audit_summary(audit_db),
    }


def _print_human(status: dict) -> None:
    tests = status["tests"]
    comp = status["components"]
    print(f"轩哥AI智能体平台 状态自查 ({status['os']}, "
          f"Python {status['python']})")
    print(f"测试: 静态计数 {tests['static_test_count']} 例; "
          f"最近记录基线 {tests['last_recorded_windows_baseline']}")
    print(f"Guardian: 模块齐全={comp['guardian']['modules_present']}; "
          f"生产 Listener {comp['guardian']['production_listener']}; "
          f"SCM {comp['guardian']['scm_service']}")
    print(f"只读闭环: project 工具 {comp['readonly_loop']['project_tools']}; "
          f"OKX 工具 {comp['readonly_loop']['okx_tools']} "
          f"(默认启用={comp['readonly_loop']['okx_enabled_by_default']})")
    print(f"插件: 共 {comp['plugins']['total']} 个; "
          f"已启用 {comp['plugins']['enabled'] or '无'} "
          f"(默认禁用, tools/plugins.py 管理)")
    provider = comp["model_provider"]
    print(f"模型 provider: {provider['model']} @ {provider['base_url']}; "
          f"transport_enabled={provider['transport_enabled']}; "
          f"Key 环境变量存在={provider['api_key_env_present']}")
    okx = comp["okx_readonly"]
    print(f"OKX 只读骨架: transport_enabled={okx['transport_enabled']}; "
          f"模拟盘={okx['simulated_trading']}; "
          f"只读端点 {len(okx['allowlisted_get_endpoints'])} 个; "
          f"写端点 {okx['write_endpoints']}; "
          f"凭据环境变量存在={okx['credential_env_present']}")
    audit = status["audit"]
    if audit.get("database"):
        print(f"审计: {audit['database']} 共 {audit.get('total_rows')} 行")
        for row in audit.get("recent", []):
            print(f"  {row['at']} {row['agent_id']} {row['tool_id']} "
                  f"{row['status']}")
    else:
        print(f"审计: {audit.get('detail')}")


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of human text")
    parser.add_argument("--audit-db", default=None,
                        help="path to tool audit sqlite DB (read-only)")
    args = parser.parse_args(argv)
    status = collect_status(args.audit_db)
    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        _print_human(status)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
