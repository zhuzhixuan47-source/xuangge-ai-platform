#!/usr/bin/env python3
"""智能体本地对话入口（零成本、离线、只读执行 + 人工审批写门）。

    py tools\\agent_chat.py                  交互对话（/help 看命令）
    py tools\\agent_chat.py 查看项目结构       一次性任务
    py tools\\agent_chat.py --json 读取 README.md

自然语言经规则路由到角色智能体，复合任务服务分解/只读执行/审计/
沉淀记忆。写意图不自动执行，须走 tools/approvals.py 人工审批。
不启动 Listener/SCM，不联网。

本地模型默认禁用（Mock，回复标注来源）；显式 --enable-local 才连
本机 Ollama（127.0.0.1:11434）做 /ask 对话、产出总结与 /review
审查建议，零 API 费用，模型输出永不构成授权。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import build_chat_service  # noqa: E402


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", nargs="*", help="一次性自然语言任务")
    parser.add_argument("--json", action="store_true",
                        help="一次性任务输出 JSON")
    parser.add_argument("--data-dir", default=None,
                        help="data directory (default: <repo>/data)")
    parser.add_argument("--session", default="default",
                        help="会话 ID（多轮上下文跨进程恢复，"
                             "[A-Za-z0-9_-]{1,64}，默认 default）")
    parser.add_argument("--registry", default=None,
                        help="agents registry (default: config/agents.json)")
    parser.add_argument("--no-session-executor", action="store_true",
                        help="不启用会话级只读执行器（只规划）")
    parser.add_argument("--enable-code-sandbox", action="store_true",
                        help="显式开启代码沙箱 code.run/test.run"
                             "（AST allowlist+隔离；handler 仍需 "
                             "XG_ENABLE_CODE_SANDBOX=1 或 "
                             "config/code_sandbox.json enabled）")
    parser.add_argument("--enable-web-fetch", action="store_true",
                        help="显式开启 web.fetch（allowlist+SSRF 防护；"
                             "handler 仍需 XG_ENABLE_WEB_FETCH=1 或 "
                             "config/web_fetch.json enabled）")
    parser.add_argument("--enable-local", action="store_true",
                        help="显式启用本地模型：仅连接本机 Ollama "
                             "127.0.0.1:11434 做对话/总结/审查建议"
                             "（默认禁用=Mock 降级，零 API 费用）")
    parser.add_argument("--local-model", default="llama3.1",
                        help="本地模型名（默认 llama3.1）")
    args = parser.parse_args(argv)
    service = build_chat_service(
        root=ROOT,
        data_dir=Path(args.data_dir) if args.data_dir else None,
        registry_path=Path(args.registry) if args.registry else None,
        enable_session_executor=not args.no_session_executor,
        enable_web_fetch=args.enable_web_fetch,
        enable_code_sandbox=args.enable_code_sandbox,
        enable_local_model=args.enable_local,
        local_model=args.local_model,
        session_id=args.session)

    task = " ".join(args.task).strip()
    if task:
        command_reply = service.handle_command(task)
        if command_reply is not None:
            print(command_reply if command_reply != "__EXIT__"
                  else "再见。")
            return 0
        try:
            reply = service.handle_text(task)
        except ValueError as exc:
            print(f"拒绝：{exc}")
            return 1
        print(json.dumps(reply.to_dict(), ensure_ascii=False, indent=2)
              if args.json else reply.render())
        return 0 if reply.status in (
            "completed", "planned_not_executable", "cancelled",
            "needs_clarification") else 1

    print("轩哥AI智能体平台 · 本地对话（/help 看命令，/exit 退出）")
    print("模型来源：" + service.assistant.status()["source_label"])
    print("直接说任务，如：查看项目结构 / 读取 README.md / 做一次项目巡检")
    while True:
        try:
            line = input("轩哥智能体> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line.strip():
            continue
        command_reply = service.handle_command(line)
        if command_reply is not None:
            if command_reply == "__EXIT__":
                print("再见。")
                return 0
            print(command_reply)
            continue
        try:
            print(service.handle_text(line).render())
        except ValueError as exc:
            print(f"拒绝：{exc}")


if __name__ == "__main__":
    raise SystemExit(main())
