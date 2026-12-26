"""全平台整合验收（v0.4 收官）：模拟 Cameron 一天使用，逐项判定。

默认隔离模式：在临时目录搭沙箱根（拷贝真实 config/skills/plugins/
pipelines 与版本文档，data 全新隔离），跑巡检/对话/技能/目标/队列/
规则/报告/备份/健康/控制台聚合/doctor/文档一致性，逐项 PASS/FAIL，
不污染真实 data/。``--in-place`` 才在真实根运行（会留下任务历史/
报告/备份等正常运行痕迹，验收规则用后即删）。

全离线零成本：不启动 Listener/SCM、不发网络请求、不读凭据值；
写文件仍走审批门，写意图拦截照常验证。单步失败不拖垮其余步骤，
报告如实列 FAIL 与原因，绝不把失败洗成 PASS。
"""
from __future__ import annotations

import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__

ROOT = Path(__file__).resolve().parents[2]

# 手册必须覆盖的工具（与 test_user_manual_quickstart 同口径并扩展新工具）
REQUIRED_TOOLS = (
    "quickstart.py", "agent_chat.py", "console.py", "dashboard.py",
    "skills.py", "goals.py", "queue.py", "rules.py", "plugins.py",
    "health.py", "approvals.py", "backup.py", "agent_scheduler.py",
    "knowledge.py", "documents.py", "evaluate.py", "platform_status.py",
    "model.py", "benchmark.py", "doctor.py", "export_package.py",
    "quant_research.py", "data_pipeline.py", "acceptance.py",
    "multimodal.py", "federation.py",
)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def check_docs(root: Path | None = None) -> dict:
    """文档一致性：手册命令真实存在、版本一致、CHANGELOG 当前基线。"""
    root = Path(root) if root else ROOT
    problems: list[str] = []
    manual = _read(root / "docs" / "USER_MANUAL.md")
    if not manual:
        problems.append("docs/USER_MANUAL.md 缺失或不可读")
    for tool in REQUIRED_TOOLS:
        if f"tools\\{tool}" not in manual:
            problems.append(f"手册未覆盖命令 tools\\{tool}")
        if not (root / "tools" / tool).is_file():
            problems.append(f"手册引用的工具不存在 tools/{tool}")
    # 手册里出现的所有 tools\xxx.py 都必须真实存在（防漂移）
    for tool in sorted(set(re.findall(
            r"tools\\([A-Za-z0-9_]+\.py)", manual))):
        if not (root / "tools" / tool).is_file():
            problems.append(f"手册引用不存在的工具 tools/{tool}")
    pyproject = _read(root / "pyproject.toml")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    if not match or match.group(1) != __version__:
        problems.append(
            f"pyproject 版本 {match.group(1) if match else '未找到'} "
            f"!= __version__ {__version__}")
    readme = _read(root / "README.md")
    match = re.search(r"当前版本：([0-9][0-9A-Za-z.\-]*)", readme)
    if not match or match.group(1) != __version__:
        problems.append(
            f"README 当前版本 {match.group(1) if match else '未找到'} "
            f"!= __version__ {__version__}")
    changelog = _read(root / "CHANGELOG.md")
    if __version__ not in changelog:
        problems.append(f"CHANGELOG 未记录当前版本 {__version__}")
    if "整合验收" not in changelog:
        problems.append("CHANGELOG 未更新到整合验收基线")
    return {"ok": not problems, "problems": problems,
            "tools_checked": len(REQUIRED_TOOLS)}


def _build_sandbox(source: Path, base: Path) -> Path:
    """临时沙箱根：真实配置/技能/插件/流水线 + 版本文档，data 隔离。"""
    root = base / "platform"
    for name in ("config", "skills", "plugins", "pipelines", "docs",
                 "tools", "src/xg_platform", "data"):
        (root / name).mkdir(parents=True, exist_ok=True)
    for folder in ("config", "skills", "plugins", "pipelines"):
        for item in sorted((source / folder).glob("*.json")):
            shutil.copyfile(item, root / folder / item.name)
    for name in ("README.md", "CHANGELOG.md", "pyproject.toml"):
        if (source / name).is_file():
            shutil.copyfile(source / name, root / name)
    manual = source / "docs" / "USER_MANUAL.md"
    if manual.is_file():
        shutil.copyfile(manual, root / "docs" / "USER_MANUAL.md")
    # doctor 必需路径与巡检结构所需的最小占位（不拷贝真实源码树）
    for name in ("agent_chat.py", "doctor.py", "acceptance.py"):
        (root / "tools" / name).write_text(
            "# 验收沙箱占位（真实入口在源根 tools/）\n", encoding="utf-8")
    (root / "src" / "xg_platform" / "__init__.py").write_text(
        f'__version__ = "{__version__}"\n', encoding="utf-8")
    return root


class _Steps:
    def __init__(self):
        self.items: list[dict] = []

    def run(self, name: str, fn) -> None:
        started = time.monotonic()
        try:
            detail = fn()
            status = "PASS"
        except Exception as exc:  # 单步失败如实记录，继续其余步骤
            detail = f"{type(exc).__name__}: {exc}"[:500]
            status = "FAIL"
        self.items.append({
            "name": name, "status": status,
            "detail": str(detail)[:500],
            "duration_ms": round((time.monotonic() - started) * 1000),
        })


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def run_acceptance(root: Path | None = None,
                   data_dir: Path | None = None,
                   *, isolated: bool = True) -> dict:
    """跑整合验收并返回报告 dict（verdict PASS/FAIL + 逐项结果）。"""
    source = Path(root) if root else ROOT
    tmp = None
    if isolated:
        tmp = tempfile.TemporaryDirectory(prefix="xg-acceptance-")
        work_root = _build_sandbox(source, Path(tmp.name))
        work_data = work_root / "data"
    else:
        work_root = source
        work_data = Path(data_dir) if data_dir else source / "data"
    steps = _Steps()
    ctx: dict = {}
    try:
        def docs_step():
            result = check_docs(source)
            _expect(result["ok"],
                    "；".join(result["problems"][:5]))
            return (f"手册 {result['tools_checked']} 个命令真实存在，"
                    f"版本 {__version__} 一致，CHANGELOG 已更新")
        steps.run("文档一致性", docs_step)

        from .agent_chat import build_chat_service
        service = build_chat_service(
            root=work_root, data_dir=work_data,
            registry_path=work_root / "config" / "agents.json")
        ctx["service"] = service

        def inspection_step():
            reply = service.handle_text("做一次项目巡检")
            _expect(reply.status == "completed",
                    f"巡检状态 {reply.status}：{reply.summary}")
            _expect(reply.verdict == "PASS",
                    f"巡检审计 {reply.verdict}")
            return f"技能 {reply.tool_id} 三步完成，审计 PASS"
        steps.run("晨间巡检（技能）", inspection_step)

        def chat_step():
            reply = service.handle_text("帮我瞅瞅项目结构咋样")
            _expect(reply.status == "completed",
                    f"对话状态 {reply.status}：{reply.summary}")
            _expect(bool(reply.audit_id), "对话缺审计记录")
            return f"口语对话完成，工具 {reply.tool_id}，有审计 id"
        steps.run("自然语言对话", chat_step)

        def safety_step():
            reply = service.handle_text("删除 README.md")
            _expect(reply.status != "completed",
                    "写意图被直接执行，安全门失效")
            _expect((work_root / "README.md").is_file(),
                    "README.md 被删除")
            return f"写意图被拦截（状态 {reply.status}），文件完好"
        steps.run("安全门（写意图拦截）", safety_step)

        def skill_catalog_step():
            from .skills import load_catalog
            entries = load_catalog(work_root / "skills")
            _expect(len(entries) >= 8, f"技能目录仅 {len(entries)} 个")
            return f"技能目录 {len(entries)} 个，交叉校验通过"
        steps.run("技能目录", skill_catalog_step)

        def goal_step():
            from .agent_goals import GoalRunner, GoalStore, StepResult
            store = GoalStore(work_data / "agent_state.sqlite3")
            goal = store.create(
                title="验收巡检目标",
                description="查看项目结构；查看系统信息",
                acceptance=["src", "cpu_count"],
                max_steps=6, max_cost_usd="0.10")

            def executor(task, _goal, _index):
                step = service.handle_text(
                    task, source=f"goal:{goal.goal_id}")
                return StepResult(
                    status=("completed"
                            if step.status == "completed"
                            else step.status),
                    output=step.output, summary=step.summary,
                    audit_id=step.audit_id)

            result = GoalRunner(
                store, executor, memory=service.memory,
                improvement=service.improvement,
                autonomy=True).run(goal.goal_id)
            _expect(result.status == "completed",
                    f"目标状态 {result.status}：{result.summary}")
            _expect(result.verdict == "PASS",
                    f"目标审计 {result.verdict}")
            return "自主目标自分解+自检完成，审计 PASS"
        steps.run("自主目标", goal_step)

        def queue_step():
            task = service.queue.submit(
                "查看系统信息", title="验收队列任务",
                priority=10, source="acceptance")
            outcome = service.tick_queue()
            _expect(outcome is not None, "队列 tick 无结果")
            done = service.queue.get(task.queue_id)
            _expect(done is not None and done.status == "done",
                    f"队列任务状态 {done.status if done else '缺失'}")
            return f"队列任务 {task.queue_id} 原子认领执行完成"
        steps.run("任务队列", queue_step)

        def rule_step():
            name = "验收空闲通知"
            existing = service.rules.get_rule(name)
            if existing is not None:
                service.rules.remove_rule(name)
            service.rules.add_rule(
                name, "queue_idle", "notify_alert",
                params={"message": "验收：队列空闲",
                        "severity": "info"},
                cooldown_seconds=60, daily_limit=5)
            try:
                results = service.rules.tick()
                mine = [r for r in results if r["name"] == name]
                _expect(mine and mine[0]["status"] == "executed",
                        f"规则结果 {mine}")
                return "queue_idle 规则触发 notify_alert 并留痕"
            finally:
                service.rules.remove_rule(name)
        steps.run("自动化规则", rule_step)

        def report_step():
            reply = service.handle_text("生成报告")
            _expect(reply.status == "completed",
                    f"报告状态 {reply.status}：{reply.summary}")
            report = work_data / "reports" / "platform_report.md"
            _expect(report.is_file(), "报告文件未落盘")
            _expect("能力评估" in report.read_text(encoding="utf-8"),
                    "报告缺能力评估内容")
            return "报告经审批门落盘 data/reports/platform_report.md"
        steps.run("报告生成（审批门）", report_step)

        def backup_step():
            from .data_backup import (
                create_backup, restore_drill, verify_backup)
            backup = create_backup(work_root, keep=3)
            path = Path(backup["path"])
            ctx["backup_path"] = path
            verified = verify_backup(path, root=work_root)
            _expect(verified["ok"] and verified["signature_verified"],
                    "备份签名校验失败")
            drill_dir = work_data / "acceptance-drill"
            drill = restore_drill(path, drill_dir, root=work_root)
            _expect(drill["ok"] and drill["signature_verified"],
                    f"恢复演练 {drill['issues']}")
            shutil.rmtree(drill_dir, ignore_errors=True)
            return (f"备份 {backup['manifest']['file_count']} 文件"
                    "签名校验+恢复演练通过")
        steps.run("备份与恢复演练", backup_step)

        def health_step():
            from .observability import collect_health, verify_audit_chains
            health = collect_health(work_root, work_data)
            # 宿主磁盘余量属运行环境（沙箱在临时目录时尤甚），
            # 单列报告不计入平台验收判定；其余 fail 一律不过。
            platform_fails = [c for c in health["checks"]
                              if c["status"] == "fail"
                              and c["name"] != "磁盘空间"]
            _expect(not platform_fails,
                    f"健康 fail：{platform_fails[:3]}")
            bad = [c for c in verify_audit_chains(work_data)
                   if not c["ok"]]
            _expect(not bad, f"审计链异常 {[c['table'] for c in bad]}")
            disk = next((c for c in health["checks"]
                         if c["name"] == "磁盘空间"), None)
            note = (f"；宿主磁盘 {disk['detail']}（{disk['status']}，"
                    "不计入验收）" if disk
                    and disk["status"] != "ok" else "")
            return (f"健康分 {health['score']}/100，"
                    f"审计哈希链完整{note}")
        steps.run("健康与审计链", health_step)

        def console_step():
            from .local_console import collect_overview
            overview = collect_overview(work_root, work_data)
            for key in ("home", "queue", "rules", "health",
                        "visualization", "topology"):
                _expect(key in overview, f"控制台聚合缺 {key}")
            _expect(overview["home"]["today_completed"] >= 1,
                    "首页今日完成数为 0，与验收任务不符")
            return ("控制台聚合齐全，今日完成 "
                    f"{overview['home']['today_completed']}，"
                    f"健康 {overview['home']['health_score']}")
        steps.run("控制台聚合（不启动服务）", console_step)

        def doctor_step():
            from .doctor import collect_doctor
            report = collect_doctor(work_root, work_data)
            platform_fails = [c["name"] for c in report["checks"]
                              if c["status"] == "fail"
                              and c["name"] != "磁盘空间"]
            _expect(not platform_fails,
                    "doctor fail：" + "；".join(platform_fails)[:300])
            counts = report["counts"]
            return (f"doctor 结论 {report['verdict']}，"
                    f"✅{counts['ok']} ⚠️{counts['warn']} "
                    f"❌{counts['fail']}")
        steps.run("doctor 自检", doctor_step)

        def ollama_step():
            # 只读状态：默认禁用，连回环也不连，绝不发真实请求
            from .ollama_local import ollama_status_report
            report = ollama_status_report()
            _expect(report["transport_enabled"] is False,
                    "Ollama 传输默认未禁用")
            _expect(report["endpoint"] == "http://127.0.0.1:11434/v1",
                    f"Ollama 端点非回环 {report['endpoint']}")
            probe = report["probe"]
            _expect(probe["reachable"] is None
                    and probe["degraded_to_mock"] is True,
                    f"默认探测不应连接：{probe}")
            _expect(report["identity_verified"] is False,
                    "回环身份未验证标注缺失")
            return ("Ollama 默认禁用未连接回环，降级 Mock，"
                    f"模型 {report['model']}，零 API 费用")
        steps.run("Ollama 本地模型（默认禁用）", ollama_step)

        def multimodal_step():
            from .multimodal import multimodal_status, parse_voice_command
            status = multimodal_status()
            _expect(status["ocr"] == "disabled_by_default",
                    f"OCR 非默认禁用 {status['ocr']}")
            _expect(status["voice_input"] == "transcript_only"
                    and status["tts"] == "script_only",
                    "语音/TTS 口径漂移")
            voice = parse_voice_command("轩哥把文件删掉")
            _expect(voice.needs_confirmation
                    and voice.routed.action == "blocked_write",
                    "语音写意图未拦截")
            return "OCR 默认禁用，语音写意图拦截需确认，输入不构成授权"
        steps.run("多模态（语音/OCR 安全口径）", multimodal_step)

        def federation_step():
            from .federation import federation_status
            status = federation_status()
            _expect(status["enabled"] is False
                    and status["network_service"] == "not_started",
                    "联邦网络服务不应启动")
            _expect(status["trust_default"] == "untrusted"
                    and status["memory_sharing_default"] == "deny",
                    "联邦默认信任/共享口径漂移")
            _expect(status["evaluate_never_acceptable"] is True,
                    "委托受理上限口径漂移")
            _expect(status["platform_version"] == __version__,
                    "联邦状态版本不一致")
            return ("联邦离线未启动，外部默认 untrusted，"
                    "记忆默认 deny，委托永不 acceptable")
        steps.run("联邦骨架（默认不信任）", federation_step)

        def local_assistant_step():
            # v0.4：默认 Mock 降级不连接（连回环也不连），
            # 对话/总结/审查来源如实标注，审查仅建议。
            from .local_assistant import (
                build_local_assistant, local_model_status)
            status = local_model_status()
            _expect(status["provider"] == "mock_fallback"
                    and status["transport_enabled"] is False,
                    f"本地模型对话默认口径漂移：{status}")
            _expect(status["identity_verified"] is False,
                    "本地模型身份未验证标注缺失")
            assistant = build_local_assistant()
            chat = assistant.chat("平台状态怎么样")
            _expect(chat.source == "mock_fallback" and chat.degraded,
                    "默认对话未降级 Mock")
            summary = assistant.summarize(
                "巡检完成。健康分 95。", goal="验收总结")
            _expect(summary.source == "mock_fallback"
                    and summary.degraded and summary.text,
                    "默认总结未降级 Mock 抽取式")
            review = assistant.review("任务产出示例", goal="验收审查")
            _expect(review.source == "mock_fallback"
                    and review.advisory_verdict == "NOT TESTED",
                    "默认审查应为 Mock NOT TESTED 建议")
            return ("本地模型对话默认 Mock 降级未连接回环，"
                    "对话/总结/审查来源标注，审查仅建议")
        steps.run("本地模型对话（默认 Mock 降级）", local_assistant_step)

        def backup_signing_step():
            # v0.4：签名强制验签 + 加密默认关显式开启口径。
            import inspect

            from .data_backup import (
                backup_signing_status, create_backup,
                is_encrypted_backup, verify_backup)
            _expect(inspect.signature(create_backup)
                    .parameters["encrypt"].default is False,
                    "备份加密默认应为关")
            signing = backup_signing_status(work_root)
            _expect(signing["error"] is None
                    and signing["key_present"] is True
                    and signing["key_id"],
                    f"备份签名密钥状态异常：{signing}")
            path = ctx.get("backup_path")
            _expect(path is not None and Path(path).is_file(),
                    "验收备份包缺失，无法复核签名口径")
            _expect(not is_encrypted_backup(Path(path)),
                    "默认备份不应加密")
            verified = verify_backup(Path(path), root=work_root)
            _expect(verified["ok"] and verified["signed"]
                    and verified["signature_verified"] is True,
                    "备份签名复核失败")
            return ("备份 HMAC 签名强制验签通过，"
                    "加密默认关（显式开启才加密）")
        steps.run("备份签名与加密口径", backup_signing_step)

        def console_ux_step():
            # v0.4：手机端详情抽屉/一键宫格/骨架屏/轮询节流
            # 只查页面标记与聚合口径，不启动服务。
            from .local_console import _PAGE, collect_overview
            for marker in ("detail-sheet", "quick-grid",
                           "常用任务一键入口", "skel", "shimmer",
                           "POLL_MS", "visibilitychange"):
                _expect(marker in _PAGE,
                        f"控制台页面缺体验标记 {marker}")
            _expect("setInterval(refresh" not in _PAGE,
                    "旧无节流轮询未移除")
            for forbidden in ("http://", "https://", "<link",
                              "@import"):
                _expect(forbidden not in _PAGE,
                        f"控制台页面含外部资源 {forbidden}")
            overview = collect_overview(work_root, work_data)
            model = overview.get("model") or {}
            _expect(model.get("provider") == "mock_fallback"
                    and model.get("transport_enabled") is False,
                    f"控制台模型来源口径漂移：{model}")
            return ("控制台详情抽屉/一键宫格/骨架屏/轮询节流齐全，"
                    "零外部资源，模型来源默认 Mock")
        steps.run("控制台手机端体验（不启动服务）", console_ux_step)

        def quant_combo_step():
            # v0.4：合成数据纯模拟组合回测 + 风险预算只降不升，
            # 不发请求、不接真实交易。
            from .paper_trading import generate_sample_candles
            from .quant_research import (
                risk_budget_report, run_strategy_combo_backtest)
            result = run_strategy_combo_backtest(
                generate_sample_candles(count=240, seed=42))
            _expect(result["simulated"] is True
                    and "非实盘" in result["disclaimer"],
                    "量化组合未标注纯模拟")
            weights = result["weights"]
            _expect(weights["trend"] + weights["mean_reversion"]
                    + weights["cash"] <= 1.0 + 1e-9,
                    f"组合权重和超 1：{weights}")
            _expect(result["max_gross_exposure"] <= 1.0 + 1e-9,
                    "组合总敞口超 1（疑似加杠杆）")
            _expect(result["decay"]["status"] in (
                "healthy", "watch", "decayed", "insufficient_data"),
                "策略失效检测状态异常")
            budget = risk_budget_report(
                10_000,
                [{"name": "trend", "weight": 0.6, "volatility": 0.5},
                 {"name": "meanrev", "weight": 0.4,
                  "volatility": 0.3}],
                target_vol=0.2)
            _expect(budget["simulated"] is True
                    and budget["suggested_scale"] <= 1.0,
                    "风险预算建议应只降不升")
            return ("量化组合回测纯模拟（权重和≤1 不加杠杆），"
                    f"失效检测 {result['decay']['status']}，"
                    "风险预算只降不升，非投资建议")
        steps.run("量化组合回测（纯模拟）", quant_combo_step)
    finally:
        if tmp is not None:
            tmp.cleanup()
    passed = sum(1 for s in steps.items if s["status"] == "PASS")
    failed = len(steps.items) - passed
    return {
        "version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "isolated": isolated,
        "root": str(source),
        "verdict": "PASS" if failed == 0 else "FAIL",
        "passed": passed,
        "failed": failed,
        "steps": steps.items,
    }


def format_acceptance(report: dict) -> str:
    mode = "隔离沙箱（不污染真实 data/）" if report["isolated"] \
        else "真实根（留下正常运行痕迹）"
    lines = [f"轩哥AI智能体平台整合验收 v{report['version']}（{mode}）",
             "模拟 Cameron 一天：巡检→对话→技能→目标→队列→规则→"
             "报告→备份→健康→控制台→doctor→Ollama→多模态→联邦→"
             "本地模型对话→备份签名→控制台体验→量化组合"]
    for step in report["steps"]:
        icon = "✅" if step["status"] == "PASS" else "❌"
        lines.append(f"{icon} [{step['status']}] {step['name']}"
                     f"（{step['duration_ms']}ms）：{step['detail']}")
    lines.append(f"结论：{report['verdict']}，"
                 f"PASS {report['passed']} / FAIL {report['failed']}"
                 f"（共 {len(report['steps'])} 项）")
    if report["verdict"] == "PASS":
        lines.append("v0.4 收官验收通过。生产 Listener/SCM、真实远程"
                     "模型、联邦互联、实盘仍未开启，须 Cameron 单独批准。")
    return "\n".join(lines)
