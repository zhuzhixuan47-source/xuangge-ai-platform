"""插件管理 CLI：list / show / enable / disable（本地、零成本）。

用法：
  py tools/plugins.py list
  py tools/plugins.py show text_tools
  py tools/plugins.py enable text_tools
  py tools/plugins.py disable text_tools
插件清单在 plugins/*.json，加载时严格校验（能力白名单、只读风险、
内置受信处理器）；默认禁用，启用状态持久化在
data/plugin_state.json。启用后插件工具才注册进只读闭环，执行仍走
一次性票据+审计。不启动 Listener/SCM，不发真实请求。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.plugins import (  # noqa: E402
    PluginError, load_enabled, load_plugins, set_plugin_enabled)


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugins-dir", default=None)
    parser.add_argument("--data-dir", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    for command in ("show", "enable", "disable"):
        child = sub.add_parser(command)
        child.add_argument("name")
    args = parser.parse_args(argv)
    plugins_dir = Path(args.plugins_dir) if args.plugins_dir else None
    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
    try:
        plugins = load_plugins(plugins_dir)
        enabled = load_enabled(data_dir)
    except PluginError as exc:
        print(f"插件清单/状态校验失败：{exc}")
        return 2
    if args.command == "list":
        if not plugins:
            print("暂无插件（plugins/ 目录为空）。")
            return 0
        for plugin in sorted(plugins.values(), key=lambda p: p.name):
            state = "已启用" if plugin.name in enabled else "已禁用"
            tools = "/".join(tool.tool_id for tool in plugin.tools)
            print(f"{plugin.name}\tv{plugin.version}\t{plugin.title}"
                  f"\t[{state}]\t工具：{tools}")
        return 0
    plugin = plugins.get(args.name)
    if plugin is None:
        print(f"未知插件 {args.name!r}，用 list 查看。")
        return 2
    if args.command == "show":
        print(json.dumps(
            plugin.to_dict(enabled=plugin.name in enabled),
            ensure_ascii=False, indent=2))
        return 0
    try:
        set_plugin_enabled(
            args.name, args.command == "enable",
            plugins_dir=plugins_dir, data_dir=data_dir)
    except PluginError as exc:
        print(f"插件状态变更失败：{exc}")
        return 2
    if args.command == "enable":
        tools = "/".join(tool.tool_id for tool in plugin.tools)
        print(f"插件 {plugin.name} v{plugin.version} 已启用"
              f"（工具：{tools}）。新开对话会话后可用，"
              "执行走票据+审计。")
    else:
        print(f"插件 {plugin.name} 已禁用，工具不再注册进闭环。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
