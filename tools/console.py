#!/usr/bin/env python3
"""本地 Web 控制台（只读展示 + 受控操作，127.0.0.1 only，零成本）。

    py tools\\console.py                 随机端口启动，打印带 token 地址
    py tools\\console.py --port 8766     指定端口
    python3 tools/console.py            (Linux)

独立本地控制台，**不是**生产 Guardian Listener：默认不自启，
手动运行、Ctrl+C 即停，不安装 SCM 服务。仅绑定 127.0.0.1，
token 每次启动随机生成并打印一次，绝不对外。对话/审批/告警
操作仍走既有安全门（AgentChatService / WriteApprovalGate /
AlertStore），不降低任何门槛。

本地模型默认禁用（Mock，页面标注来源）；显式 --enable-local 才
连本机 Ollama 做对话产出总结，零 API 费用，永不构成授权。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.local_console import (  # noqa: E402
    ConsoleError, LocalConsoleServer)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0,
                        help="端口（默认 0=随机空闲端口）")
    parser.add_argument("--data-dir", default=None,
                        help="data 目录（默认 <repo>/data）")
    parser.add_argument("--enable-local", action="store_true",
                        help="显式启用本地模型：仅连接本机 Ollama "
                             "127.0.0.1:11434 做产出总结"
                             "（默认禁用=Mock，页面标注来源）")
    parser.add_argument("--local-model", default="llama3.1",
                        help="本地模型名（默认 llama3.1）")
    args = parser.parse_args(argv)
    try:
        server = LocalConsoleServer(
            root=ROOT,
            data_dir=Path(args.data_dir) if args.data_dir else None,
            port=args.port,
            enable_local_model=args.enable_local,
            local_model=args.local_model)
    except (ConsoleError, OSError) as exc:
        print(f"控制台启动失败：{exc}")
        return 1
    print("轩哥AI智能体平台 · 本地控制台已启动（仅 127.0.0.1）", flush=True)
    print(f"打开地址（带 token，勿分享）：{server.url}", flush=True)
    print("模型来源：" + ("本地模型 " + args.local_model
          + "（Ollama 回环，身份未验证）" if args.enable_local
          else "Mock（本地模型未启用，--enable-local 才连本机 Ollama）"),
          flush=True)
    print("Ctrl+C 停止。控制台默认不自启，非生产 Listener/SCM。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n控制台已停止。")
    finally:
        server._httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
