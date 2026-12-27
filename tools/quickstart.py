#!/usr/bin/env python3
"""轩哥AI智能体平台新手引导：一键体检 + 演示 + 命令速查（离线、零成本）。

    py tools\\quickstart.py             体检 + 健康分 + 演示一轮只读任务
    py tools\\quickstart.py --no-demo   只体检，不跑演示任务
    py tools\\quickstart.py --json      机器可读输出

只做本地检查与一轮只读演示任务（走对话入口既有安全门：ticket/审计/
审批门不变）；不启动 Listener/SCM，不发网络请求，不读凭据值。
演示任务会在 data/ 下留下任务历史与审计记录，属正常运行痕迹。
退出码：环境必需项缺失或平台健康 critical 时非零（1），其余 0。
完整说明见 docs/USER_MANUAL.md。
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# 命令速查目录：(分组, [(命令, 说明), ...])。与 docs/USER_MANUAL.md 同口径，
# 测试会校验手册含关键命令，避免文档与工具漂移。
COMMAND_CATALOG: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("上手三件套", (
        ("py tools\\quickstart.py", "一键体检+演示+命令速查（就是本工具）"),
        ("py tools\\agent_chat.py", "对话入口（交互模式，自然语言下任务）"),
        ("py tools\\console.py", "本地 Web 控制台（仅 127.0.0.1，带 token 地址）"),
        ("py tools\\dashboard.py", "生成科技感仪表盘 data\\dashboard.html"),
        ("py tools\\report_export.py both", "导出仪表盘报告 HTML+PDF 到 data\\reports\\"),
    )),
    ("日常使用", (
        ("py tools\\agent_chat.py 查看项目结构", "一次性自然语言任务"),
        ("py tools\\daily.py templates",
         "快捷任务模板库（只渲染不派发，执行走对话入口）"),
        ("py tools\\daily.py briefing",
         "晨间简报（健康/告警/审批/队列/目标只读聚合）"),
        ("py tools\\skills.py catalog", "技能目录（八个内置，分类/版本/评分）"),
        ("py tools\\goals.py list", "自主目标列表"),
        ("py tools\\queue.py list", "任务队列（排队/优先级/结果）"),
        ("py tools\\rules.py list", "自动化规则（事件→受控动作）"),
        ("py tools\\rules.py calendar --days 7",
         "定时日历投影+规则链分析+效果评估（chains/effectiveness）"),
        ("py tools\\plugins.py list", "插件列表（默认禁用，显式启用）"),
        ("py tools\\marketplace.py check-updates",
         "技能/插件离线更新检查+依赖求解+本地推荐（不自动更新）"),
        ("py tools\\knowledge.py list", "知识库条目（当前版/历史版）"),
        ("py tools\\knowledge.py eval --sample",
         "检索质量基准（Recall@K/MRR，合成语料）"),
        ("py tools\\knowledge.py memory-decay",
         "记忆衰减整理建议（只建议不删除）"),
        ("py tools\\data_pipeline.py quality data\\imports\\input.csv",
         "数据管道质量评分（清洗/质量门）"),
        ("py tools\\documents.py parse README.md", "解析文档结构"),
        ("py tools\\multimodal.py status",
         "语音/多模态状态（转写解析/播报稿/OCR 默认禁用）"),
        ("py tools\\multimodal.py session \"轩哥巡检一下项目\"",
         "语音会话状态机离线模拟（语音确认不构成授权）"),
        ("py tools\\multimodal.py speech-queue --item critical:告警",
         "播报队列优先级演示（只排脱敏播报稿）"),
        ("py tools\\federation.py status",
         "协作网络骨架（离线、外部实例默认不信任、记忆默认不共享）"),
        ("py tools\\federation.py audit-verify",
         "联邦决策审计哈希链校验（委托/共享留痕）"),
        ("py tools\\federation.py signing-key",
         "本机 Ed25519 签名密钥（--init 生成，种子只存本机）"),
        ("py tools\\federation.py pin-list",
         "钉住的对端公钥（自报公钥不构成身份）"),
        ("py tools\\evaluate.py", "智能体能力评估与复盘"),
    )),
    ("安全与运维", (
        ("py tools\\health.py", "健康分与问题清单"),
        ("py tools\\health.py alerts", "告警中心"),
        ("py tools\\health.py verify-chains", "审计哈希链校验（防篡改）"),
        ("py tools\\approvals.py list", "待审批写请求（批准/拒绝）"),
        ("py tools\\approvals.py policy show", "始终允许写策略查看"),
        ("py tools\\backup.py create", "一键备份（HMAC 签名，密钥硬排除；--encrypt 口令加密）"),
        ("py tools\\backup.py list", "备份清单"),
        ("py tools\\platform_status.py", "平台状态自检"),
        ("py tools\\model.py status", "模型 provider/路由/预算状态（不发请求）"),
        ("py tools\\model.py ollama-doctor",
         "Ollama 一键体检（未装给手动指引，不自动安装/下载）"),
        ("py tools\\model.py ollama-template --template classify --text 巡检 --labels 任务,其他",
         "本地模型任务模板（摘要/改写/分类/代码解释，默认 Mock）"),
        ("py tools\\model.py ollama-usage",
         "本地模型用量/质量反馈统计（只记元数据）"),
        ("py tools\\doctor.py", "一键自检：环境/配置/数据/安全门（只读）"),
        ("py tools\\production_readiness.py readiness",
         "生产就绪聚合：上线清单/演练脚本/UNKNOWN 存量（只读，不启动生产）"),
        ("py tools\\acceptance.py", "全平台整合验收（隔离沙箱逐项 PASS/FAIL）"),
        ("py tools\\integration_drill.py all",
         "v1.0 全平台整合演练（端到端+故障恢复+上线清单草案，隔离离线）"),
        ("py tools\\docs_check.py check",
         "文档完整性校验（手册示例/链接/架构/API/迁移，离线只读）"),
        ("py tools\\export_package.py", "导出可移植包（不含数据/密钥）"),
        ("py tools\\benchmark.py --quick", "性能基准（隔离数据）"),
        ("py tools\\quant_research.py portfolio --sample",
         "量化组合回测（模拟，非实盘）"),
        ("py tools\\quant_research.py combo --sample",
         "趋势+均值回归多周期组合（模拟，非实盘）"),
        ("py tools\\quant_research.py decay --sample",
         "策略失效检测（模拟监控，只告警）"),
        ("py tools\\strategy_lab.py dashboard --sample",
         "模拟盘离线回放仪表（帧快照/告警，非实时行情）"),
        ("py tools\\strategy_lab.py robustness --sample",
         "参数邻域稳健性扫描（模拟，禁止据此挑参上实盘）"),
        ("py tools\\strategy_lab.py drill",
         "风控熔断演练（合成路径，纸面账户）"),
    )),
)

# 环境体检项：(相对路径, 说明, 是否必需)
_ENV_CHECKS: tuple[tuple[str, str, bool], ...] = (
    ("src/xg_platform", "平台源码", True),
    ("config/agents.json", "智能体注册表", True),
    ("config/write_policy.json", "始终允许写策略", False),
    ("skills", "技能定义目录", False),
    ("plugins", "插件清单目录", False),
    ("docs/USER_MANUAL.md", "用户手册", False),
    ("tools/agent_chat.py", "对话入口", True),
)


def collect_quickstart(root: Path | None = None,
                       data_dir: Path | None = None,
                       *, demo: bool = True) -> dict:
    """体检 + 健康分 + 可选演示一轮只读任务。离线、零成本、不联网。"""
    root = Path(root) if root else ROOT
    data_dir = Path(data_dir) if data_dir else root / "data"

    version = sys.version_info
    env_checks: list[dict] = [{
        "name": "Python 版本",
        "ok": version >= (3, 12),
        "required": True,
        "detail": f"{platform.python_version()}（需要 3.12+）",
    }]
    for relative, label, required in _ENV_CHECKS:
        exists = (root / relative).exists()
        env_checks.append({
            "name": label, "ok": exists, "required": required,
            "detail": relative + ("" if exists else " 缺失"),
        })
    env_ok = all(c["ok"] for c in env_checks if c["required"])

    health: dict | None = None
    try:
        from xg_platform.observability import collect_health
        health = collect_health(root, data_dir)
    except Exception as exc:  # 体检不因健康聚合失败而崩溃
        health = {"score": None, "status": "unknown",
                  "issues": [f"健康检查失败：{type(exc).__name__}"]}

    demo_result: dict | None = None
    if demo and env_ok:
        try:
            from xg_platform.agent_chat import AgentChatService
            service = AgentChatService(
                root=root, data_dir=data_dir,
                registry_path=root / "config" / "agents.json",
                session_id="quickstart")
            reply = service.handle_text("查看项目结构")
            demo_result = {
                "task": "查看项目结构",
                "status": reply.status,
                "routed_agent": reply.routed_agent,
                "tool_id": reply.tool_id,
                "verdict": reply.verdict,
                "summary": reply.summary,
                "audit_id": reply.audit_id,
                "suggestions": list(reply.suggestions),
            }
        except Exception as exc:
            demo_result = {"task": "查看项目结构", "status": "error",
                           "summary": f"演示失败：{type(exc).__name__}: {exc}"}

    return {
        "root": str(root),
        "env_ok": env_ok,
        "env_checks": env_checks,
        "health": {"score": health.get("score"),
                   "status": health.get("status"),
                   "issues": [
                       (f"{issue.get('name')}：{issue.get('detail')}"
                        if isinstance(issue, dict) else str(issue))
                       for issue in (health.get("issues") or [])]},
        "demo": demo_result,
        "commands": [
            {"group": group,
             "items": [{"command": cmd, "description": desc}
                       for cmd, desc in items]}
            for group, items in COMMAND_CATALOG
        ],
        "manual": "docs/USER_MANUAL.md",
        "safety": ("默认零成本离线运行：不发真实模型请求、不启动生产 "
                   "Listener/SCM、不接真实交易；写文件走审批门，"
                   "详见手册「安全边界」一节。"),
    }


def format_quickstart(data: dict) -> str:
    lines = ["=" * 56,
             "轩哥AI智能体平台 · 新手引导",
             "=" * 56,
             "",
             "【1】环境体检"]
    for check in data["env_checks"]:
        icon = "✅" if check["ok"] else ("❌" if check["required"] else "⚠️")
        lines.append(f"{icon} {check['name']}：{check['detail']}")
    health = data["health"]
    lines += ["",
              "【2】平台健康",
              f"健康分 {health['score']}/100（{health['status']}）"
              if health["score"] is not None else "健康分未知"]
    for issue in health["issues"][:5]:
        lines.append(f"⚠️ {issue}")
    if health["issues"]:
        lines.append("处理：py tools\\health.py 看详情，"
                     "py tools\\health.py alerts 看告警。")
    if health.get("status") == "critical":
        lines.append("⛔ 健康 critical：本工具退出码非零，"
                     "先按上处理再继续。")
    demo = data.get("demo")
    lines += ["", "【3】演示一轮只读任务"]
    if demo is None:
        lines.append("（已跳过演示；去掉 --no-demo 可看智能体实际干活）")
    else:
        lines.append(f"任务「{demo['task']}」→ 状态 {demo['status']}"
                     + (f" · 工具 {demo['tool_id']}" if demo.get("tool_id")
                        else "")
                     + (f" · 审计 {demo['verdict']}"
                        if demo.get("verdict") else ""))
        lines.append(str(demo.get("summary") or "")[:300])
        for suggestion in demo.get("suggestions") or []:
            lines.append(f"下一步建议：{suggestion}")
    lines += ["", "【4】命令速查（完整手册 docs\\USER_MANUAL.md）"]
    for group in data["commands"]:
        lines.append(f"— {group['group']} —")
        for item in group["items"]:
            lines.append(f"  {item['command']:<42} {item['description']}")
    lines += ["",
              "【安全边界】" + data["safety"],
              "",
              "现在试试：py tools\\agent_chat.py 然后直接说「做一次项目巡检」。"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(
        description="一键体检+演示+命令速查（离线、零成本）")
    parser.add_argument("--root", default=None,
                        help="项目根目录（默认本仓库）")
    parser.add_argument("--data-dir", default=None,
                        help="数据目录（默认 <root>/data）")
    parser.add_argument("--no-demo", action="store_true",
                        help="只体检，不跑演示任务")
    parser.add_argument("--json", action="store_true",
                        help="机器可读 JSON 输出")
    args = parser.parse_args(argv)
    data = collect_quickstart(
        Path(args.root) if args.root else None,
        Path(args.data_dir) if args.data_dir else None,
        demo=not args.no_demo)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(format_quickstart(data))
    # 健康 critical 不得洗成成功退出：脚本/计划任务须能感知
    health_critical = data["health"].get("status") == "critical"
    return 0 if data["env_ok"] and not health_critical else 1


if __name__ == "__main__":
    raise SystemExit(main())
