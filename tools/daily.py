#!/usr/bin/env python3
"""日常实用化 CLI：快捷任务模板库 + 晨间简报（离线、零成本）。

用法（仓库根目录）：
  py tools\\daily.py templates [--category 日常] [--json]
  py tools\\daily.py template code_search --param keyword=route_task
  py tools\\daily.py template weekly_report --param days=14 [--json]
  py tools\\daily.py template-add --id my_check --title 我的巡检 \\
      --prompt "巡检 {scope}" --param scope:全部
  py tools\\daily.py template-remove my_check
  py tools\\daily.py briefing [--json] [--save]

模板只渲染任务文本+路由预览，永不派发执行；执行交对话入口，
写意图/报告仍走审批门。自定义模板存 data/task_templates.json
（显式添加/删除，原子写）。简报只读聚合健康/告警/待审批/
队列/目标/任务/调度，空状态与数据不可读如实标注；--save
显式落盘 data/reports/morning-briefing-<日期>.md。
不启动 Listener/SCM，不发网络请求，不连真实模型/key。
参数非法退出码 2。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.daily_utility import (  # noqa: E402
    DailyUtilityError, TaskTemplate, TemplateParam,
    add_custom_template, build_morning_briefing, list_templates,
    remove_custom_template, render_briefing_markdown,
    render_template)
from xg_platform.local_assistant import redact_secrets  # noqa: E402
from xg_platform.multimodal import sanitize_echo_text  # noqa: E402


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _echo(text: object) -> str:
    return sanitize_echo_text(str(text))


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _parse_params(items: list[str]) -> dict:
    params = {}
    for item in items:
        if "=" not in item:
            raise DailyUtilityError(
                f"--param 须为 name=value：{item[:60]}")
        name, value = item.split("=", 1)
        name = name.strip()
        if name in params:
            raise DailyUtilityError(f"--param 重复：{name}")
        params[name] = value
    return params


def _cmd_templates(args) -> int:
    listing = list_templates(ROOT / "data",
                             category=args.category)
    if args.json:
        _print_json(listing)
        return 0
    print(f"快捷任务模板（内置 {listing['builtin_count']} · "
          f"自定义 {listing['custom_count']}；只渲染不派发）")
    if listing["custom_error"]:
        print(f"⚠️ 自定义模板不可用：{_echo(listing['custom_error'])}")
    for template in listing["templates"]:
        params = "、".join(
            p["name"] + ("*" if p["required"] else "")
            for p in template["params"]) or "无参数"
        print(f"- [{_echo(template['category'])}] "
              f"{_echo(template['template_id'])} "
              f"{_echo(template['title'])}"
              f"（{params}）"
              + (" ⚠️需审批" if template["risk"] == "approval"
                 else "")
              + ("" if template["builtin"] else " ·自定义"))
        print(f"    {_echo(template['description'])}")
    return 0


def _cmd_template(args) -> int:
    rendered = render_template(
        args.template_id, _parse_params(args.param),
        data_dir=ROOT / "data")
    if args.json:
        _print_json(rendered)
        return 0
    print(f"模板 {_echo(rendered['title'])}"
          f"（{_echo(rendered['template_id'])}）渲染结果：")
    print(f"任务文本：{_echo(rendered['prompt'])}")
    route = rendered["route_preview"]
    print(f"路由预览：action={route['action']} "
          f"tool={route['tool_id'] or '-'} "
          f"agent={route['routed_agent'] or '-'}")
    print("需审批：" + ("是（写意图/报告走审批门）"
                       if rendered["requires_approval"] else "否"))
    print(_echo(rendered["note"]))
    return 0


def _cmd_template_add(args) -> int:
    params = []
    for item in args.param:
        if ":" in item:
            name, default = item.split(":", 1)
            params.append(TemplateParam(
                name.strip(), name.strip(), default=default))
        else:
            params.append(TemplateParam(
                item.strip(), item.strip(), required=True))
    template = add_custom_template(ROOT / "data", TaskTemplate(
        template_id=args.id, title=args.title,
        category=args.category, description=args.description,
        prompt_template=args.prompt, params=tuple(params),
        risk=args.risk, builtin=False))
    if args.json:
        _print_json(template.to_dict())
    else:
        print(f"已添加自定义模板 {_echo(template.template_id)}"
              f"（{_echo(template.title)}）；"
              "只渲染不派发，执行仍走对话入口安全门。")
    return 0


def _cmd_template_remove(args) -> int:
    removed = remove_custom_template(ROOT / "data",
                                     args.template_id)
    if args.json:
        _print_json({"template_id": args.template_id,
                     "removed": removed})
    else:
        print("已删除自定义模板。" if removed
              else "自定义模板不存在，未删除任何内容。")
    return 0 if removed else 1


_ABS_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s'\"<>|]+|\\\\[^\s'\"<>|]+"
    r"|(?<![\w])/(?:home|Users|tmp|var|etc|root|opt|private)"
    r"/[^\s'\"<>|]*)")


def _cmd_briefing(args) -> int:
    briefing = build_morning_briefing(ROOT, ROOT / "data")
    markdown = render_briefing_markdown(briefing)
    # R9 A-M2：落盘/输出前再扫一遍密钥与绝对路径（纵深防御）。
    markdown = _ABS_PATH_RE.sub(
        "<path>", redact_secrets(markdown))
    saved = None
    if args.save:
        reports = ROOT / "data" / "reports"
        if os.path.lexists(reports) and (
                reports.is_symlink() or not reports.is_dir()):
            raise DailyUtilityError(
                "data/reports 是链接/非目录，拒绝落盘")
        reports.mkdir(parents=True, exist_ok=True)
        target = reports / f"morning-briefing-{briefing['date']}.md"
        if os.path.lexists(target) and (
                target.is_symlink() or not target.is_file()):
            raise DailyUtilityError(
                "简报目标是链接/非普通文件，拒绝落盘")
        tmp = target.with_name(
            f".{target.name}.{secrets.token_hex(8)}.tmp")
        try:
            with open(tmp, "x", encoding="utf-8") as handle:
                handle.write(markdown)
            os.replace(tmp, target)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise DailyUtilityError(
                f"简报落盘失败 {type(exc).__name__}") from None
        saved = str(target.relative_to(ROOT))
    if args.json:
        payload = dict(briefing)
        payload["markdown"] = markdown
        payload["saved_to"] = saved
        _print_json(payload)
    else:
        # R9 A-M3：CLI 打印过 sanitize，防 ANSI/终端注入。
        print(sanitize_echo_text(markdown), end="")
        if saved:
            print(f"已保存：{_echo(saved)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(
        description="日常实用化：快捷任务模板库 + 晨间简报"
                    "（离线，只渲染/只读聚合，不派发）")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("templates", help="模板库列表")
    p.add_argument("--category", default=None, help="按分类过滤")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_templates)

    p = sub.add_parser("template", help="一键参数化渲染模板")
    p.add_argument("template_id")
    p.add_argument("--param", action="append", default=[],
                   metavar="name=value", help="模板参数，可重复")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_template)

    p = sub.add_parser("template-add", help="添加自定义模板")
    p.add_argument("--id", required=True, help="模板 id")
    p.add_argument("--title", required=True, help="模板标题")
    p.add_argument("--prompt", required=True,
                   help="任务文本，占位符 {name}")
    p.add_argument("--param", action="append", default=[],
                   metavar="name[:default]",
                   help="参数规格，可重复；无默认值=必填")
    p.add_argument("--category", default="自定义")
    p.add_argument("--description", default="")
    p.add_argument("--risk", choices=("readonly", "approval"),
                   default="readonly")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_template_add)

    p = sub.add_parser("template-remove", help="删除自定义模板")
    p.add_argument("template_id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_template_remove)

    p = sub.add_parser("briefing", help="晨间简报（只读聚合）")
    p.add_argument("--json", action="store_true")
    p.add_argument("--save", action="store_true",
                   help="落盘 data/reports/morning-briefing-日期.md")
    p.set_defaults(func=_cmd_briefing)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except DailyUtilityError as exc:
        print(f"拒绝：{_echo(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
