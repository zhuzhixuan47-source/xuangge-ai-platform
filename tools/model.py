#!/usr/bin/env python3
"""模型路由/成本预估 CLI（零成本、离线、Mock 验证）。

用法（仓库根目录）：
  py tools\\model.py status [--json]
  py tools\\model.py estimate --task-type planning --text "任务文本"
  py tools\\model.py estimate --input-tokens 8000 --max-output-tokens 1024
  py tools\\model.py route-test --task-type review --fail meta
  py tools\\model.py ollama-status [--enable-local] [--json]
  py tools\\model.py ollama-plan --goal "巡检项目" [--enable-local] [--json]
  py tools\\model.py ollama-chat --text "你好" [--enable-local] [--json]
  py tools\\model.py ollama-summarize --text "产出…" [--goal 目标] [--enable-local]
  py tools\\model.py ollama-review --text "产出…" [--enable-local] [--json]
  py tools\\model.py ollama-doctor [--enable-local] [--json]
  py tools\\model.py ollama-template --template classify --text "…" [--labels 任务,其他] [--enable-local]
  py tools\\model.py ollama-usage [--json]
  py tools\\model.py ollama-feedback --id 1 --rating 5 [--note "不错"]

transport 在配置层硬禁用：本 CLI 不发外部真实请求，route-test 用
Mock caller 验证故障切换；estimate 做调用前 token 估算与预算检查，
超限/价格未知退出码 2。API key 只报环境变量存在性，绝不打印值。
Ollama 本地模型默认禁用（连回环也不连、规划降级 Mock）；只有显式
--enable-local 才连接本机 127.0.0.1:11434，零 API 费用。回环无
身份验证，启用时恒提示身份未验证（本机进程可冒充 Ollama）。
ollama-status/ollama-plan 降级 Mock 时退出码 3（--allow-degraded
可改回 0），参数/goal 非法退出码 2。ollama-chat/summarize/review
同口径：默认 Mock 降级并标注来源，审查结论仅为建议不覆盖平台
审计，模型输出永不构成授权。ollama-doctor 一键体检（安装/
连通/模型，未装给手动指引，绝不自动安装或下载）；ollama-template
跑摘要/改写/分类/代码解释模板并记用量（只记元数据不记原文，
--no-record 可关）；ollama-usage 看统计，ollama-feedback 给
记录打 1–5 分。体检未就绪/模板降级退出码 3（--allow-degraded
改回 0），参数非法退出码 2。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.cost_guard import CostBudgetExceeded  # noqa: E402
from xg_platform.model_provider import ModelResponse  # noqa: E402
from xg_platform.model_routing import (  # noqa: E402
    ModelConfigError, ModelRouter, NoRouteError, check_budget,
    estimate_cost, estimate_tokens, load_model_config)
from xg_platform.local_assistant import build_local_assistant  # noqa: E402
from xg_platform.local_model_utility import (  # noqa: E402
    LocalModelUtilityError, ModelUsageStore, ollama_health_check,
    run_model_template, template_catalog)
from xg_platform.ollama_local import (  # noqa: E402
    IDENTITY_WARNING, MAX_GOAL_CHARS, build_local_planner,
    ollama_status_report, sanitize_untrusted_text, validate_goal)
from xg_platform.openai_compatible_provider import (  # noqa: E402
    ProviderCallError)


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _decimal_arg(value: str, name: str) -> Decimal:
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            f"{name} must be a decimal number") from None
    if not result.is_finite() or result < 0:
        raise argparse.ArgumentTypeError(
            f"{name} must be finite and non-negative")
    return result


def _cmd_status(router: ModelRouter, as_json: bool) -> int:
    status = router.status()
    if as_json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    print("模型接入准备状态（零成本，transport 硬禁用，不发真实请求）")
    for provider in status["providers"]:
        price = ("本地免费" if provider["local"] else
                 f"输入 {provider['input_usd_per_million']} / 输出 "
                 f"{provider['output_usd_per_million']} USD/百万token"
                 if provider["price_known"] else "价格未配置（成本检查拒绝）")
        key = ("无需 key" if provider["api_key_env"] is None else
               f"key 环境变量 {provider['api_key_env']} "
               f"存在={provider['api_key_env_present']}")
        print(f"- {provider['id']}: {provider['model']} @ "
              f"{provider['base_url']} 启用={provider['enabled']} "
              f"能力={','.join(provider['capabilities'])} {price}；{key}")
    print("任务路由：" + "；".join(
        f"{task}={'→'.join(chain)}"
        for task, chain in status["task_routes"].items()))
    budgets = status["budgets_usd"]
    print(f"预算上限 USD：单次 {budgets['per_request']} / "
          f"日 {budgets['daily']} / 月 {budgets['monthly']}")
    print("开启真实传输需 Cameron 单独批准并改代码；配置改 "
          "transport_enabled=true 会被拒绝。")
    return 0


def _cmd_estimate(router: ModelRouter, args) -> int:
    if args.input_tokens is not None:
        input_tokens = args.input_tokens
    elif args.text:
        input_tokens = estimate_tokens(args.text) + 16
    else:
        print("estimate 需要 --text 或 --input-tokens", file=sys.stderr)
        return 2
    try:
        candidates = router.route(args.task_type)
    except NoRouteError as exc:
        print(f"无可用路由：{exc}", file=sys.stderr)
        return 2
    rows = []
    any_ok = False
    for profile in candidates:
        row = {"provider": profile.provider_id, "model": profile.model,
               "input_tokens": input_tokens,
               "max_output_tokens": args.max_output_tokens}
        try:
            estimate = estimate_cost(
                profile, input_tokens=input_tokens,
                max_output_tokens=args.max_output_tokens)
            check_budget(
                estimate, router.config.budgets,
                spent_today_usd=args.spent_today,
                spent_month_usd=args.spent_month)
            row.update(estimated_usd=str(estimate.estimated_usd),
                       verdict="within_budget")
            any_ok = True
        except CostBudgetExceeded as exc:
            row.update(estimated_usd=None, verdict=f"rejected: {exc}")
        rows.append(row)
    if args.json:
        print(json.dumps(
            {"task_type": args.task_type, "estimates": rows},
            ensure_ascii=False, indent=2))
    else:
        print(f"任务类型 {args.task_type}，估算输入 {input_tokens} token，"
              f"输出上限 {args.max_output_tokens} token：")
        for row in rows:
            cost = row["estimated_usd"]
            print(f"- {row['provider']} ({row['model']}): "
                  + (f"约 {cost} USD，预算内" if cost is not None
                     else row["verdict"]))
    return 0 if any_ok else 2


def _cmd_route_test(router: ModelRouter, args) -> int:
    failing = set(args.fail or [])

    def make_caller(provider_id: str):
        def caller(profile, prompt, system_prompt):
            if provider_id in failing:
                raise ProviderCallError(
                    f"mock failure injected for {provider_id}")
            return ModelResponse(
                text=f"[MOCK:{profile.model}] 路由测试响应",
                provider=provider_id, model=profile.model,
                usage={"input_tokens": estimate_tokens(prompt),
                       "output_tokens": 8})
        return caller

    callers = {p.provider_id: make_caller(p.provider_id)
               for p in router.config.providers}
    try:
        result = router.call(
            args.text, task_type=args.task_type,
            max_output_tokens=args.max_output_tokens, callers=callers)
    except (CostBudgetExceeded, NoRouteError, ProviderCallError) as exc:
        payload = {"task_type": args.task_type, "ok": False,
                   "error": f"{type(exc).__name__}: {exc}"}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"路由测试失败（Mock，未发真实请求）：{payload['error']}")
        return 2
    payload = {
        "task_type": args.task_type, "ok": True,
        "provider": result.provider_id,
        "attempts": [{"provider": a.provider_id, "ok": a.ok,
                      "error": a.error} for a in result.attempts],
        "estimated_usd": (str(result.estimate.estimated_usd)
                          if result.estimate else None),
        "response": result.response.text,
        "transport": "mock (no real request sent)",
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        chain = " → ".join(
            f"{a['provider']}{'✓' if a['ok'] else '✗'}"
            for a in payload["attempts"])
        print(f"路由测试（Mock，未发真实请求）：{chain}")
        print(f"最终 provider：{result.provider_id}，"
              f"预估成本 {payload['estimated_usd']} USD")
        print(f"响应：{result.response.text}")
    return 0


EXIT_DEGRADED = 3  # ollama 降级 Mock：自动化可据此区分真模型/降级


def _cmd_ollama_status(args) -> int:
    try:
        report = ollama_status_report(
            transport_enabled=args.enable_local, model=args.model)
    except ValueError as exc:
        print(f"ollama 参数非法：{exc}", file=sys.stderr)
        return 2
    degraded = bool(report["probe"]["degraded_to_mock"])
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        probe = report["probe"]
        print(f"Ollama 本地模型：{report['model']} @ {report['endpoint']}"
              f"（本地运行，零 API 费用）")
        print(f"传输启用={report['transport_enabled']}"
              f"（默认禁用，连回环也不连）")
        if args.enable_local:
            print(f"⚠ {IDENTITY_WARNING}")
        if probe["reachable"] is None:
            print("探测：未连接（未显式 --enable-local）")
        else:
            models = ",".join(
                sanitize_untrusted_text(name)
                for name in probe["models"]) or "无"
            print(f"探测：可达={probe['reachable']} "
                  f"模型可用={probe['model_available']} "
                  f"本地模型={models}"
                  + ("（列表已截断）" if probe["models_truncated"]
                     else ""))
        print(f"降级 Mock={probe['degraded_to_mock']}"
              + (f"；{sanitize_untrusted_text(probe['reason'])}"
                 if probe["reason"] else ""))
    if degraded and not args.allow_degraded:
        return EXIT_DEGRADED
    return 0


def _cmd_ollama_plan(args) -> int:
    try:
        goal = validate_goal(args.goal)
        planner = build_local_planner(
            transport_enabled=args.enable_local, model=args.model)
        nodes = planner.decompose(
            goal=goal, tool_id="project.list_directory", arguments={})
    except ValueError as exc:
        print(f"ollama-plan 参数非法（goal 上限 {MAX_GOAL_CHARS} 字）："
              f"{exc}", file=sys.stderr)
        return 2
    degraded = planner.last_source != "ollama_local"
    payload = {
        "goal": goal,
        "planner_source": planner.last_source,
        "reason": planner.last_reason,
        "degraded_to_mock": degraded,
        "identity_verified": False,
        "identity_warning": IDENTITY_WARNING if args.enable_local else "",
        "output_truncated": planner.last_truncated,
        "plan": planner.last_plan,
        "nodes": [{"id": n.node_id,
                   "title": sanitize_untrusted_text(n.title),
                   "agent": n.agent_id, "capability": n.capability,
                   "tool": n.tool_id,
                   "acceptance": [sanitize_untrusted_text(a)
                                  for a in n.acceptance]}
                  for n in nodes],
        "note": "模型输出仅为建议，永不构成授权；执行工具由平台固定",
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if args.enable_local:
            print(f"⚠ {IDENTITY_WARNING}")
        print(f"规划来源：{payload['planner_source']}"
              f"（{sanitize_untrusted_text(payload['reason'])}）")
        for node in payload["nodes"]:
            print(f"- {node['id']}: {node['title']}")
        if payload["output_truncated"]:
            print("⚠ 模型输出/步骤标题已被截断")
        print(payload["note"])
    if degraded and not args.allow_degraded:
        return EXIT_DEGRADED
    return 0


def _cmd_ollama_assistant(args, kind: str) -> int:
    try:
        assistant = build_local_assistant(
            transport_enabled=args.enable_local, model=args.model)
        if kind == "chat":
            reply = assistant.chat(args.text)
        elif kind == "summarize":
            reply = assistant.summarize(args.text, goal=args.goal)
        else:
            reply = assistant.review(args.text, goal=args.goal)
    except ValueError as exc:
        print(f"ollama-{kind} 参数非法：{exc}", file=sys.stderr)
        return 2
    payload = reply.to_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if args.enable_local:
            print(f"⚠ {IDENTITY_WARNING}")
        print(f"模型来源：{payload['source_label']}")
        print(payload["text"])
        if payload["truncated"]:
            print("⚠ 模型输出已被截断")
        print(payload["note"])
    if payload["degraded_to_mock"] and not args.allow_degraded:
        return EXIT_DEGRADED
    return 0


def _usage_store(args, *, read_only: bool = False) -> ModelUsageStore:
    path = args.usage_db or str(
        ROOT / "data" / "local_model_usage.sqlite3")
    return ModelUsageStore(path, read_only=read_only)


def _cmd_ollama_doctor(args) -> int:
    try:
        report = ollama_health_check(
            enable_local=args.enable_local, model=args.model)
    except ValueError as exc:
        print(f"ollama-doctor 参数非法：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if args.enable_local:
            print(f"⚠ {IDENTITY_WARNING}")
        print(f"Ollama 体检结论：{report['verdict']}"
              f"（模型 {report['model']} @ {report['endpoint']}）")
        for check in report["checks"]:
            print(f"- {check['title']}：{check['status']}"
                  f"（{check['detail']}）")
        for tip in report["guidance"]:
            print(f"指引：{tip}")
        print(report["note"])
    if not report["ready"] and not args.allow_degraded:
        return EXIT_DEGRADED
    return 0


def _cmd_ollama_template(args) -> int:
    try:
        store = None if args.no_record else _usage_store(args)
        reply = run_model_template(
            args.template, args.text,
            labels=args.labels, tone=args.tone,
            enable_local=args.enable_local, model=args.model,
            store=store)
    except (ValueError, LocalModelUtilityError,
            sqlite3.Error) as exc:
        print(f"ollama-template 参数非法：{exc}", file=sys.stderr)
        return 2
    payload = reply.to_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if args.enable_local:
            print(f"⚠ {IDENTITY_WARNING}")
        print(f"模板：{payload['title']}，来源："
              f"{payload['source_label']}")
        print(payload["text"])
        if payload["truncated"]:
            print("⚠ 输出已被截断")
        if payload["record_id"] is not None:
            print(f"用量记录 #{payload['record_id']}"
                  "（可 ollama-feedback 打分）")
        print(payload["note"])
    if payload["degraded_to_mock"] and not args.allow_degraded:
        return EXIT_DEGRADED
    return 0


def _cmd_ollama_usage(args) -> int:
    try:
        stats = _usage_store(args, read_only=True).stats()
    except (ValueError, LocalModelUtilityError,
            sqlite3.Error) as exc:
        print(f"ollama-usage 读取失败：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print(f"本地模型用量：共 {stats['total']} 次"
              f"（降级 {stats['degraded']} 次"
              + (f"，降级率 {stats['degraded_rate']}"
                 if stats["degraded_rate"] is not None else "")
              + "）")
        print(f"按模板：{stats['by_template'] or '暂无'}")
        print(f"按来源：{stats['by_source'] or '暂无'}")
        print(f"输入/输出字数：{stats['input_chars']}/"
              f"{stats['output_chars']}，平均耗时 "
              f"{stats['avg_latency_ms']} ms")
        print(f"质量反馈：已评 {stats['rated']} 次，平均分 "
              f"{stats['avg_rating']}")
        print(stats["note"])
    return 0


def _cmd_ollama_feedback(args) -> int:
    try:
        result = _usage_store(args).feedback(
            args.id, args.rating, note=args.note)
    except (ValueError, LocalModelUtilityError,
            sqlite3.Error) as exc:
        print(f"ollama-feedback 参数非法：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"已记录反馈：记录 #{result['record_id']} "
              f"评分 {result['rating']}/5"
              + (f"，备注：{result['note']}" if result["note"]
                 else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None,
                        help="model_providers.json 路径（默认 config/）")
    sub = parser.add_subparsers(dest="command", required=True)
    status_parser = sub.add_parser("status", help="provider/路由/预算状态")
    status_parser.add_argument("--json", action="store_true")
    estimate_parser = sub.add_parser(
        "estimate", help="调用前 token 估算与预算检查")
    estimate_parser.add_argument("--task-type", default="default")
    estimate_parser.add_argument("--text", default="")
    estimate_parser.add_argument("--input-tokens", type=int, default=None)
    estimate_parser.add_argument("--max-output-tokens", type=int,
                                 default=1024)
    estimate_parser.add_argument(
        "--spent-today", type=lambda v: _decimal_arg(v, "spent-today"),
        default=Decimal(0))
    estimate_parser.add_argument(
        "--spent-month", type=lambda v: _decimal_arg(v, "spent-month"),
        default=Decimal(0))
    estimate_parser.add_argument("--json", action="store_true")
    route_parser = sub.add_parser(
        "route-test", help="Mock 路由与故障切换验证（不发真实请求）")
    route_parser.add_argument("--task-type", default="default")
    route_parser.add_argument("--text", default="路由测试任务")
    route_parser.add_argument("--fail", action="append", default=[],
                              help="注入 Mock 故障的 provider id，可重复")
    route_parser.add_argument("--max-output-tokens", type=int, default=256)
    route_parser.add_argument("--json", action="store_true")
    ollama_status_parser = sub.add_parser(
        "ollama-status",
        help="Ollama 本地模型状态（默认不连接，--enable-local 才探测回环）")
    ollama_status_parser.add_argument(
        "--enable-local", action="store_true",
        help="显式启用：仅连接本机 127.0.0.1:11434 探测")
    ollama_status_parser.add_argument("--model", default="llama3.1")
    ollama_status_parser.add_argument(
        "--allow-degraded", action="store_true",
        help="降级 Mock 时仍退出 0（默认退出码 3）")
    ollama_status_parser.add_argument("--json", action="store_true")
    ollama_plan_parser = sub.add_parser(
        "ollama-plan",
        help="本地模型规划（默认降级 Mock，--enable-local 才用本地模型）")
    ollama_plan_parser.add_argument("--goal", default="巡检项目")
    ollama_plan_parser.add_argument(
        "--enable-local", action="store_true",
        help="显式启用：仅连接本机 127.0.0.1:11434")
    ollama_plan_parser.add_argument("--model", default="llama3.1")
    ollama_plan_parser.add_argument(
        "--allow-degraded", action="store_true",
        help="降级 Mock 时仍退出 0（默认退出码 3）")
    ollama_plan_parser.add_argument("--json", action="store_true")
    for name, help_text in (
            ("ollama-chat", "本地模型对话（默认 Mock 降级）"),
            ("ollama-summarize", "本地模型总结产出（默认 Mock 抽取式）"),
            ("ollama-review", "本地模型审查建议（不覆盖平台审计）")):
        assistant_parser = sub.add_parser(name, help=help_text)
        assistant_parser.add_argument("--text", required=True,
                                      help="输入文本")
        assistant_parser.add_argument("--goal", default="",
                                      help="任务目标（总结/审查可选）")
        assistant_parser.add_argument(
            "--enable-local", action="store_true",
            help="显式启用：仅连接本机 127.0.0.1:11434")
        assistant_parser.add_argument("--model", default="llama3.1")
        assistant_parser.add_argument(
            "--allow-degraded", action="store_true",
            help="降级 Mock 时仍退出 0（默认退出码 3）")
        assistant_parser.add_argument("--json", action="store_true")
    doctor_parser = sub.add_parser(
        "ollama-doctor",
        help="Ollama 一键体检（不自动安装/下载，未装给手动指引）")
    doctor_parser.add_argument(
        "--enable-local", action="store_true",
        help="显式启用：探测本机回环连通与模型")
    doctor_parser.add_argument("--model", default="llama3.1")
    doctor_parser.add_argument(
        "--allow-degraded", action="store_true",
        help="未就绪时仍退出 0（默认退出码 3）")
    doctor_parser.add_argument("--json", action="store_true")
    template_parser = sub.add_parser(
        "ollama-template",
        help="本地模型任务模板（摘要/改写/分类/代码解释，"
             "默认 Mock 标注来源）")
    template_parser.add_argument(
        "--template", required=True,
        choices=[item["id"] for item in template_catalog()],
        help="模板 id")
    template_parser.add_argument("--text", required=True, help="输入文本")
    template_parser.add_argument(
        "--labels", default=None,
        help="分类标签，逗号分隔（仅 classify）")
    template_parser.add_argument(
        "--tone", default="", help="改写语气（仅 rewrite）")
    template_parser.add_argument(
        "--enable-local", action="store_true",
        help="显式启用：仅连接本机 127.0.0.1:11434")
    template_parser.add_argument("--model", default="llama3.1")
    template_parser.add_argument(
        "--usage-db", default=None,
        help="用量库路径（默认 data/local_model_usage.sqlite3）")
    template_parser.add_argument(
        "--no-record", action="store_true", help="不记用量")
    template_parser.add_argument(
        "--allow-degraded", action="store_true",
        help="降级 Mock 时仍退出 0（默认退出码 3）")
    template_parser.add_argument("--json", action="store_true")
    usage_parser = sub.add_parser(
        "ollama-usage", help="本地模型用量与质量反馈统计（只记元数据）")
    usage_parser.add_argument("--usage-db", default=None)
    usage_parser.add_argument("--json", action="store_true")
    feedback_parser = sub.add_parser(
        "ollama-feedback", help="给用量记录打质量分 1–5")
    feedback_parser.add_argument("--id", type=int, required=True)
    feedback_parser.add_argument("--rating", type=int, required=True)
    feedback_parser.add_argument("--note", default="")
    feedback_parser.add_argument("--usage-db", default=None)
    feedback_parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = load_model_config(args.config)
    except ModelConfigError as exc:
        print(f"模型配置拒绝加载：{exc}", file=sys.stderr)
        return 2
    router = ModelRouter(config)
    if args.command == "status":
        return _cmd_status(router, args.json)
    if args.command == "estimate":
        return _cmd_estimate(router, args)
    if args.command == "ollama-status":
        return _cmd_ollama_status(args)
    if args.command == "ollama-plan":
        return _cmd_ollama_plan(args)
    if args.command in ("ollama-chat", "ollama-summarize",
                        "ollama-review"):
        return _cmd_ollama_assistant(
            args, args.command.removeprefix("ollama-"))
    if args.command == "ollama-doctor":
        return _cmd_ollama_doctor(args)
    if args.command == "ollama-template":
        return _cmd_ollama_template(args)
    if args.command == "ollama-usage":
        return _cmd_ollama_usage(args)
    if args.command == "ollama-feedback":
        return _cmd_ollama_feedback(args)
    return _cmd_route_test(router, args)


if __name__ == "__main__":
    raise SystemExit(main())
