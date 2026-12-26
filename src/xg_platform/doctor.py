"""一键自检（doctor）：环境/配置/数据/安全门全检 + 修复建议。

严格只读：不创建目录/文件、不写数据库（SQLite 一律 ``mode=ro``）、
不入告警中心、不启动 Listener/SCM、不发网络请求、不读凭据值
（环境变量只报存在/不存在）。任何单项检查失败都降级为该项
warn/fail 并给出修复建议，绝不让自检本身崩溃掩盖问题。
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import __version__

ROOT = Path(__file__).resolve().parents[2]

# 凭据类环境变量：只报存在与否，永不读值进报告。
_CREDENTIAL_ENV = ("MODEL_API_KEY", "OPENAI_API_KEY",
                   "OKX_API_KEY", "OKX_API_SECRET", "OKX_PASSPHRASE")
_ENABLE_ENV = ("XG_ENABLE_WEB_FETCH", "XG_ENABLE_CODE_SANDBOX")

_REQUIRED_PATHS = (
    ("src/xg_platform", "平台源码"),
    ("config/agents.json", "智能体注册表"),
    ("tools/agent_chat.py", "对话入口"),
    ("tools/doctor.py", "一键自检入口"),
    ("docs/USER_MANUAL.md", "用户手册"),
    ("CHANGELOG.md", "变更日志"),
    ("skills/catalog.json", "技能目录"),
    ("pyproject.toml", "项目元数据"),
)

_CONFIG_FILES = ("agents.json", "write_policy.json", "web_fetch.json",
                 "code_sandbox.json", "model_providers.json")


def _check(category: str, name: str, status: str, detail: str,
           fix: str = "") -> dict:
    return {"category": category, "name": name, "status": status,
            "detail": detail, "fix": fix if status != "ok" else ""}


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _version_checks(root: Path) -> list[dict]:
    checks = []
    pyproject = _read_text(root / "pyproject.toml") or ""
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    pyproject_version = match.group(1) if match else None
    readme = _read_text(root / "README.md") or ""
    match = re.search(r"当前版本：([0-9][0-9A-Za-z.\-]*)", readme)
    readme_version = match.group(1) if match else None
    versions = {"源码 __version__": __version__,
                "pyproject": pyproject_version,
                "README": readme_version}
    detail = "；".join(f"{k}={v or '未找到'}"
                        for k, v in versions.items())
    consistent = len({v for v in versions.values() if v}) == 1 \
        and all(versions.values())
    checks.append(_check(
        "环境", "版本号一致", "ok" if consistent else "fail", detail,
        "以 src/xg_platform/__init__.py 的 __version__ 为准，"
        "同步 pyproject.toml 与 README 当前版本。"))
    changelog = _read_text(root / "CHANGELOG.md") or ""
    checks.append(_check(
        "环境", "CHANGELOG 含当前版本",
        "ok" if __version__ in changelog else "warn",
        f"CHANGELOG.md {'已记录' if __version__ in changelog else '未记录'}"
        f" v{__version__}",
        "在 CHANGELOG.md 补当前版本条目后再发布。"))
    return checks


def _environment_checks(root: Path) -> list[dict]:
    version = sys.version_info
    checks = [_check(
        "环境", "Python 版本", "ok" if version >= (3, 12) else "fail",
        f"{platform.python_version()}（需要 3.12+，"
        f"{platform.system()} {platform.machine()}）",
        "安装 Python 3.12+ 后用 py 启动器运行。")]
    checks += _version_checks(root)
    for relative, label in _REQUIRED_PATHS:
        exists = (root / relative).exists()
        checks.append(_check(
            "环境", label, "ok" if exists else "fail",
            relative + ("" if exists else " 缺失"),
            f"从可移植包/GitHub 恢复 {relative}，或重新导出完整包。"))
    return checks


def _config_checks(root: Path) -> list[dict]:
    checks = []
    config_dir = root / "config"
    for name in _CONFIG_FILES:
        path = config_dir / name
        if not path.is_file():
            checks.append(_check(
                "配置", name, "warn", "缺失（相关功能 fail-closed 禁用）",
                f"从可移植包恢复 config/{name} 后复查。"))
            continue
        try:
            json.loads(path.read_text(encoding="utf-8"))
            checks.append(_check("配置", name, "ok", "JSON 可解析"))
        except (OSError, UnicodeError, ValueError, RecursionError) as exc:
            checks.append(_check(
                "配置", name, "fail", f"不可解析 {type(exc).__name__}",
                f"修复 config/{name} 的 JSON 语法；损坏期间相关功能"
                "保持禁用，不要绕过校验。"))
    # 注册表语义校验（不止 JSON 语法）
    try:
        from .registry import load_registry
        agents = load_registry(config_dir / "agents.json")
        enabled = sum(1 for a in agents.values() if a.enabled)
        checks.append(_check(
            "配置", "智能体注册表语义", "ok",
            f"{len(agents)} 个角色（启用 {enabled}）"))
    except Exception as exc:
        checks.append(_check(
            "配置", "智能体注册表语义", "fail",
            f"加载失败 {type(exc).__name__}",
            "按 config/agents.json 既有结构修复角色/能力字段。"))
    # 技能目录交叉校验
    try:
        from .skills import load_catalog
        entries = load_catalog(root / "skills")
        checks.append(_check(
            "配置", "技能目录交叉校验", "ok", f"{len(entries)} 个技能"))
    except Exception as exc:
        checks.append(_check(
            "配置", "技能目录交叉校验", "fail",
            f"校验失败 {type(exc).__name__}",
            "运行 py tools\\skills.py catalog 看漂移项，"
            "使 skills/catalog.json 与技能包一致。"))
    # 模型配置：transport 硬禁用必须成立
    try:
        from .model_routing import load_model_config
        config = load_model_config(config_dir / "model_providers.json")
        checks.append(_check(
            "配置", "模型路由配置", "ok",
            f"{len(config.providers)} 个 provider，"
            f"transport_enabled={config.transport_enabled}"))
    except Exception as exc:
        checks.append(_check(
            "配置", "模型路由配置", "fail",
            f"加载失败 {type(exc).__name__}（含 transport 被改 true 的拒绝）",
            "transport_enabled 必须保持 false；开启真实传输须 Cameron "
            "单独批准并改代码，不要只改配置。"))
    return checks


def _data_checks(root: Path, data_dir: Path) -> list[dict]:
    checks = []
    try:
        usage = shutil.disk_usage(data_dir if data_dir.exists() else root)
        free_gb = usage.free / (1024 ** 3)
        checks.append(_check(
            "数据", "磁盘空间",
            "ok" if free_gb >= 5 else "warn" if free_gb >= 1 else "fail",
            f"可用 {free_gb:.1f} GB",
            "清理磁盘或用 py tools\\backup.py cleanup 预览可清理项。"))
    except OSError as exc:
        checks.append(_check(
            "数据", "磁盘空间", "warn", f"无法读取 {type(exc).__name__}",
            "手动确认磁盘剩余空间。"))
    if not data_dir.is_dir():
        checks.append(_check(
            "数据", "数据目录", "warn",
            "data/ 不存在（尚未运行过，属正常初始状态）",
            "跑一次 py tools\\quickstart.py 或对话任务即自动生成。"))
        return checks
    databases = sorted(data_dir.glob("*.sqlite3"))[:50]
    if not databases:
        checks.append(_check(
            "数据", "数据库", "warn", "data/ 下暂无 SQLite 数据库",
            "跑一次对话任务生成；若应有历史数据，先查备份。"))
    for path in databases:
        try:
            with closing(sqlite3.connect(
                    f"file:{path}?mode=ro", uri=True)) as db:
                row = db.execute("PRAGMA integrity_check").fetchone()
            ok = bool(row) and row[0] == "ok"
            checks.append(_check(
                "数据", f"数据库 {path.name}",
                "ok" if ok else "fail",
                "integrity_check ok" if ok
                else f"integrity_check: {str(row[0])[:80] if row else '无结果'}",
                "先 py tools\\backup.py create 备份现状，"
                "再用 drill 验证备份后考虑恢复；不要直接删库。"))
        except sqlite3.Error as exc:
            checks.append(_check(
                "数据", f"数据库 {path.name}", "fail",
                f"只读打开失败 {type(exc).__name__}",
                "确认没有残留进程锁文件；仍失败则从备份恢复演练。"))
    # 审计哈希链（只读校验）
    try:
        from .observability import verify_audit_chains
        chains = verify_audit_chains(data_dir)
        bad = [c for c in chains if not c["ok"]]
        present = [c for c in chains if c.get("available")]
        checks.append(_check(
            "数据", "审计哈希链",
            "fail" if bad else "ok",
            f"{len(present)} 条链有数据，"
            + ("全部完整" if not bad
               else "异常：" + "、".join(c["table"] for c in bad)),
            "审计链异常说明数据可能被改动：停用相关自动化，"
            "保留现场并人工审计，不要重写历史行。"))
    except Exception as exc:
        checks.append(_check(
            "数据", "审计哈希链", "warn",
            f"校验失败 {type(exc).__name__}",
            "运行 py tools\\health.py verify-chains 复查。"))
    # 健康分聚合（raise_alerts=False，只读不入告警）
    try:
        from .observability import collect_health
        health = collect_health(root, data_dir)
        checks.append(_check(
            "数据", "平台健康分",
            "ok" if health["score"] >= 90
            else "warn" if health["score"] >= 60 else "fail",
            f"{health['score']}/100（{health['status']}），"
            f"问题 {len(health['issues'])} 项",
            "运行 py tools\\health.py 看逐项扣分与处理。"))
    except Exception as exc:
        checks.append(_check(
            "数据", "平台健康分", "warn",
            f"聚合失败 {type(exc).__name__}",
            "运行 py tools\\health.py 复查。"))
    return checks


def _safety_gate_checks(root: Path, data_dir: Path) -> list[dict]:
    checks = []
    # 写策略
    try:
        from .write_approval import load_write_policy
        policy = load_write_policy(root / "config" / "write_policy.json")
        checks.append(_check(
            "安全门", "始终允许写策略", "ok",
            f"enabled={policy.enabled}，上限 {policy.max_bytes} 字节，"
            f"限流 {policy.rate_limit}/{policy.rate_window_seconds}s，"
            f"排除 {','.join(policy.denied_prefixes) or '无'}"
            "（代码/配置/技能/状态文件另有硬下限走人工审批）"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "始终允许写策略", "fail",
            f"加载失败 {type(exc).__name__}（fail-closed：不自动批准）",
            "修复 config/write_policy.json；或 py tools\\approvals.py "
            "policy off 关闭自动批准。"))
    # 网页抓取 / 代码沙箱：默认禁用，开启须显式决定 → warn 提示
    try:
        from .web_fetch import WebFetchConfig
        web = WebFetchConfig.from_file(root / "config" / "web_fetch.json")
        env_on = os.environ.get("XG_ENABLE_WEB_FETCH") == "1"
        on = web.transport_enabled or env_on
        checks.append(_check(
            "安全门", "网页抓取 web.fetch",
            "warn" if on else "ok",
            f"transport={'已开启' if on else '禁用'}"
            f"（config={web.transport_enabled}，环境变量={env_on}），"
            f"域名白名单 {len(web.allowed_domains)} 个",
            "若非 Cameron 显式决定：config/web_fetch.json enabled 改 "
            "false 并清除 XG_ENABLE_WEB_FETCH。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "网页抓取 web.fetch", "warn",
            f"状态读取失败 {type(exc).__name__}（按禁用处理）",
            "检查 config/web_fetch.json。"))
    try:
        from .code_sandbox import CodeSandboxConfig
        sandbox = CodeSandboxConfig.from_file(
            root / "config" / "code_sandbox.json")
        env_on = os.environ.get("XG_ENABLE_CODE_SANDBOX") == "1"
        on = sandbox.enabled or env_on
        checks.append(_check(
            "安全门", "代码沙箱 code.run",
            "warn" if on else "ok",
            f"{'已开启' if on else '禁用'}"
            f"（config={sandbox.enabled}，环境变量={env_on}）",
            "若非 Cameron 显式决定：config/code_sandbox.json enabled "
            "改 false 并清除 XG_ENABLE_CODE_SANDBOX。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "代码沙箱 code.run", "warn",
            f"状态读取失败 {type(exc).__name__}（按禁用处理）",
            "检查 config/code_sandbox.json。"))
    # 模型/交易凭据存在性（只报有无）
    present = [name for name in _CREDENTIAL_ENV if os.environ.get(name)]
    checks.append(_check(
        "安全门", "真实凭据环境变量", "ok",
        "已设置：" + ("、".join(present) if present else "无")
        + "（仅报存在，不读值；传输层仍硬禁用）"))
    enable_present = [name for name in _ENABLE_ENV
                      if os.environ.get(name) == "1"]
    if enable_present:
        checks.append(_check(
            "安全门", "显式开启开关环境变量", "warn",
            "已设置：" + "、".join(enable_present),
            "确认是 Cameron 本次显式决定；用完清除，避免长期开启。"))
    # 插件启用状态
    try:
        from .plugins import load_enabled, load_plugins
        plugins = load_plugins(root / "plugins")
        enabled = load_enabled(data_dir) & set(plugins)
        checks.append(_check(
            "安全门", "插件", "ok",
            f"{len(plugins)} 个插件（启用 {len(enabled)}"
            + (f"：{'、'.join(sorted(enabled))}" if enabled else "")
            + "，能力白名单+默认禁用）"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "插件", "warn",
            f"状态读取失败 {type(exc).__name__}（fail-closed 全禁用）",
            "运行 py tools\\plugins.py list 复查清单。"))
    # v0.3：Ollama 本地模型默认禁用（只读状态，不连接回环）
    try:
        from .ollama_local import ollama_status_report
        ollama = ollama_status_report()
        disabled = ollama["transport_enabled"] is False \
            and ollama["probe"]["reachable"] is None
        checks.append(_check(
            "安全门", "Ollama 本地模型",
            "ok" if disabled else "warn",
            f"transport_enabled={ollama['transport_enabled']}，"
            f"端点 {ollama['endpoint']}（仅回环），"
            f"模型 {ollama['model']}，身份未验证恒标注，零 API 费用",
            "默认应禁用；显式 --enable-local 仅连本机回环，"
            "远程付费模型须 Cameron 单独批准。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "Ollama 本地模型", "warn",
            f"状态读取失败 {type(exc).__name__}（按禁用处理）",
            "运行 py tools\\model.py ollama-status 复查。"))
    # v0.3：多模态 OCR 默认禁用、语音/TTS 只做文本层
    try:
        from .multimodal import multimodal_status
        multi = multimodal_status()
        safe = multi["ocr"] == "disabled_by_default" \
            and multi["voice_input"] == "transcript_only" \
            and multi["tts"] == "script_only"
        checks.append(_check(
            "安全门", "多模态语音/OCR",
            "ok" if safe else "warn",
            f"OCR={multi['ocr']}，语音={multi['voice_input']}，"
            f"TTS={multi['tts']}，图片元数据={multi['image_metadata']}"
            "（输入永不构成授权）",
            "OCR 启用须显式注入本地引擎；语音/OCR 触发执行须二次确认。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "多模态语音/OCR", "warn",
            f"状态读取失败 {type(exc).__name__}（按禁用处理）",
            "运行 py tools\\multimodal.py status 复查。"))
    # v0.3：联邦骨架离线、默认不信任/不共享（不读身份密钥）
    try:
        from .federation import federation_status
        fed = federation_status()
        safe = fed["enabled"] is False \
            and fed["network_service"] == "not_started" \
            and fed["trust_default"] == "untrusted" \
            and fed["memory_sharing_default"] == "deny" \
            and fed["evaluate_never_acceptable"] is True
        checks.append(_check(
            "安全门", "协作网络联邦骨架",
            "ok" if safe else "warn",
            f"网络服务={fed['network_service']}，"
            f"信任默认={fed['trust_default']}，"
            f"记忆共享默认={fed['memory_sharing_default']}，"
            "委托受理永不 acceptable",
            "接任何传输前须非对称签名+公钥钉住并经 Cameron 单独批准。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "协作网络联邦骨架", "warn",
            f"状态读取失败 {type(exc).__name__}（按离线禁用处理）",
            "运行 py tools\\federation.py status 复查。"))
    # v0.4：本地模型对话默认 Mock 降级（只读状态，不连接回环）
    try:
        from .local_assistant import local_model_status
        assistant = local_model_status()
        safe = assistant["provider"] == "mock_fallback" \
            and assistant["transport_enabled"] is False \
            and assistant["identity_verified"] is False
        checks.append(_check(
            "安全门", "本地模型对话",
            "ok" if safe else "warn",
            f"来源={assistant['provider']}，"
            f"transport_enabled={assistant['transport_enabled']}，"
            f"模型 {assistant['model']}，审查仅建议不覆盖审计结论",
            "默认应 Mock 降级；显式 --enable-local 仅连本机回环，"
            "模型输出永不构成授权。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "本地模型对话", "warn",
            f"状态读取失败 {type(exc).__name__}（按 Mock 降级处理）",
            "运行 py tools\\agent_chat.py /model 复查。"))
    # v0.4：备份签名（只报密钥存在/指纹）+ 加密默认关
    try:
        import inspect

        from .data_backup import backup_signing_status, create_backup
        signing = backup_signing_status(root)
        encrypt_default = inspect.signature(create_backup) \
            .parameters["encrypt"].default
        if signing["error"]:
            checks.append(_check(
                "安全门", "备份签名与加密", "fail",
                f"签名密钥异常：{signing['error']}",
                "保留现场人工处理；不要删密钥后重生，"
                "否则旧签名备份不可验。"))
        else:
            checks.append(_check(
                "安全门", "备份签名与加密",
                "ok" if encrypt_default is False else "warn",
                "签名密钥"
                + (f"已生成（key_id={signing['key_id']}）"
                   if signing["key_present"]
                   else "未生成（首次备份时安全生成）")
                + f"，新备份强制签名验签，加密默认关"
                  f"（encrypt 默认={encrypt_default}，显式开启才加密）",
                "加密须显式 create --encrypt 并保管口令；"
                "签名密钥文件勿删勿外发。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "备份签名与加密", "warn",
            f"状态读取失败 {type(exc).__name__}",
            "运行 py tools\\backup.py list 复查备份与签名状态。"))
    # v0.4：控制台手机端体验标记 + 零外部资源（不启动服务）
    try:
        from .local_console import _PAGE
        markers = ("detail-sheet", "quick-grid", "skel",
                   "POLL_MS", "visibilitychange")
        missing = [m for m in markers if m not in _PAGE]
        external = [f for f in ("http://", "https://", "<link",
                                "@import") if f in _PAGE]
        safe = not missing and not external \
            and "setInterval(refresh" not in _PAGE
        checks.append(_check(
            "安全门", "控制台手机端体验",
            "ok" if safe else "warn",
            "详情抽屉/一键宫格/骨架屏/轮询节流"
            + ("齐全" if not missing else f"缺 {missing}")
            + "，零外部资源" + ("" if not external
                                else f"（发现 {external}）")
            + "，仅 127.0.0.1+token",
            "恢复 local_console 页面到发布版；"
            "不要引入外部资源或无节流轮询。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "控制台手机端体验", "warn",
            f"页面检查失败 {type(exc).__name__}",
            "运行 py tools\\console.py --help 复查入口。"))
    # v0.4：量化组合纯模拟（合成数据小样本，不发请求）
    try:
        from .paper_trading import generate_sample_candles
        from .quant_research import run_strategy_combo_backtest
        combo = run_strategy_combo_backtest(
            generate_sample_candles(count=120, seed=7))
        weights = combo["weights"]
        safe = combo["simulated"] is True \
            and "非实盘" in combo["disclaimer"] \
            and weights["trend"] + weights["mean_reversion"] \
            + weights["cash"] <= 1.0 + 1e-9 \
            and combo["max_gross_exposure"] <= 1.0 + 1e-9
        checks.append(_check(
            "安全门", "量化组合模拟",
            "ok" if safe else "warn",
            f"合成样本 {combo['bars']} 根，权重和≤1 不加杠杆，"
            f"失效检测={combo['decay']['status']}，"
            "纯模拟非实盘/非投资建议",
            "量化结果仅供模拟研究；实盘须 Cameron 单独批准"
            "+风险限额+熔断，永不提币。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "量化组合模拟", "warn",
            f"模拟检查失败 {type(exc).__name__}",
            "运行 py tools\\quant_research.py combo --sample 复查。"))
    # v0.5：目标终身预算硬顶/派生（纯函数口径，不打开目标库）
    try:
        from decimal import Decimal

        from .agent_goals import (
            LIFETIME_MAX_COST_HARD_CAP, LIFETIME_MAX_STEPS_HARD_CAP,
            default_lifetime_budget)
        derived = default_lifetime_budget(6, "0.10")
        safe = LIFETIME_MAX_STEPS_HARD_CAP == 500 \
            and LIFETIME_MAX_COST_HARD_CAP == Decimal("50") \
            and derived == (60, Decimal("1.00")) \
            and default_lifetime_budget(50, "5") == (500, Decimal("50"))
        checks.append(_check(
            "安全门", "目标终身预算",
            "ok" if safe else "warn",
            f"硬顶 {LIFETIME_MAX_STEPS_HARD_CAP} 步/"
            f"{LIFETIME_MAX_COST_HARD_CAP} USD，默认单次×10，"
            "克隆家族共享、耗尽零执行拒绝",
            "恢复 agent_goals 终身预算口径；调高须显式设置"
            "且不超过硬顶。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "目标终身预算", "warn",
            f"口径读取失败 {type(exc).__name__}",
            "运行 py tools\\goals.py list 复查终身用量。"))
    # v0.5：技能风险门（空状态默认口径；显式启用不算偏离）
    try:
        from .skills import (
            RISK_ELEVATED, RISK_STANDARD, load_skills, skill_enabled)
        skills = load_skills(root / "skills")
        elevated = [s for s in skills.values()
                    if s.risk_level == RISK_ELEVATED]
        standard = [s for s in skills.values()
                    if s.risk_level == RISK_STANDARD]
        safe = all(not s.default_enabled
                   and not skill_enabled(s.name, {}, s)
                   for s in elevated) \
            and all(s.default_enabled
                    and skill_enabled(s.name, {}, s)
                    for s in standard) \
            and skill_enabled("project_inspection", {}) is False
        checks.append(_check(
            "安全门", "技能风险门",
            "ok" if safe else "warn",
            f"{len(skills)} 个技能（高风险 {len(elevated)} 个"
            f"默认禁用、标准 {len(standard)} 个默认启用，"
            "启用绑定内容哈希）" if skills else
            "未发现技能包（无技能可执行，fail-closed）",
            "高风险技能须 py tools\\skills.py enable <名称> "
            "显式启用；内容改动后重新 enable。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "技能风险门", "warn",
            f"状态读取失败 {type(exc).__name__}（fail-closed）",
            "运行 py tools\\skills.py list 复查风险与启用状态。"))
    # v0.5：联邦审计链+检查点锚点（真只读 verify，不建库）
    try:
        from .federation import FederationAuditLog
        audit = FederationAuditLog.for_data_dir(data_dir).verify()
        checks.append(_check(
            "安全门", "联邦审计链",
            "ok" if audit["ok"] else "fail",
            f"{audit['rows']} 行，"
            + ("哈希链+检查点完整" if audit["ok"]
               else "异常：" + "；".join(audit["issues"][:3])),
            "保留现场人工审计；旧库有行无检查点时下次 record "
            "迁移建检查点，不要删库/检查点/密钥洗白。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "联邦审计链", "warn",
            f"校验失败 {type(exc).__name__}",
            "运行 py tools\\federation.py audit-verify 复查。"))
    # v0.5：知识文档版本统计（只读统计，不创建知识库）
    try:
        from .knowledge_base import knowledge_stats
        stats = knowledge_stats(data_dir)
        safe = stats["current_count"] <= stats["count"]
        checks.append(_check(
            "安全门", "知识文档版本",
            "ok" if safe else "warn",
            f"当前版 {stats['current_count']} / 全部版本 "
            f"{stats['count']}（默认只检索当前版，历史显式包含，"
            "引用哈希复验）" if stats["available"] else
            "知识库未初始化（默认只检索当前版，历史显式包含）",
            "运行 py tools\\knowledge.py list/history 复查版本链。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "知识文档版本", "warn",
            f"统计失败 {type(exc).__name__}",
            "运行 py tools\\knowledge.py list 复查。"))
    # v0.5：检索评估合成基准 + 记忆衰减（临时语料，不碰真实 data）
    try:
        from datetime import datetime, timedelta, timezone

        from .agent_core import effective_importance
        from .retrieval_eval import evaluate_sample_benchmark
        benchmark = evaluate_sample_benchmark()
        hybrid = benchmark["modes"]["hybrid"]["metrics"]
        now = datetime.now(timezone.utc)
        decayed = effective_importance(
            0.8,
            created_at=(now - timedelta(days=365)).isoformat(),
            now=now)
        fresh = effective_importance(
            0.8, created_at=now.isoformat(), now=now)
        safe = hybrid["recall@10"] == 1.0 and hybrid["mrr"] == 1.0 \
            and benchmark["best_mode_by_recall"] == "hybrid" \
            and all(not mode["degraded"]
                    for mode in benchmark["modes"].values()) \
            and 0 <= decayed < fresh <= 1.0
        checks.append(_check(
            "安全门", "检索评估与记忆衰减",
            "ok" if safe else "warn",
            f"合成基准混合 Recall@10={hybrid['recall@10']}、"
            f"MRR={hybrid['mrr']}，记忆半衰期衰减、整理只建议不删除",
            "运行 py tools\\knowledge.py eval --sample 与 "
            "memory-decay 复查。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "检索评估与记忆衰减", "warn",
            f"基准失败 {type(exc).__name__}",
            "运行 py tools\\knowledge.py eval --sample 复查。"))
    # v0.5：安全审计 R4 报告与残余口径（只读文档）
    audit_r4 = _read_text(root / "docs" / "SECURITY_AUDIT_R4.md") or ""
    safe = bool(audit_r4) and "残余" in audit_r4 \
        and "非对称签名" in audit_r4
    checks.append(_check(
        "安全门", "安全审计 R4",
        "ok" if safe else "warn",
        "高危 5/中危 28 已修复，残余如实记录"
        "（接联邦传输前非对称签名+公钥钉住）" if safe else
        "docs/SECURITY_AUDIT_R4.md 缺失或残余口径不完整",
        "从可移植包/GitHub 恢复 R4 报告；接真实模型/联邦传输/"
        "实盘前先处理对应残余。"))
    checks.append(_check(
        "安全门", "生产 Listener/SCM", "ok",
        "未启动（doctor 不启动任何服务；启动须 Cameron 单独批准）"))
    return checks


def collect_doctor(root: Path | None = None,
                   data_dir: Path | None = None) -> dict:
    """全检聚合。只读、离线、零成本；单项失败不拖垮整体。"""
    root = Path(root) if root else ROOT
    data_dir = Path(data_dir) if data_dir else root / "data"
    checks: list[dict] = []
    for collector in (lambda: _environment_checks(root),
                      lambda: _config_checks(root),
                      lambda: _data_checks(root, data_dir),
                      lambda: _safety_gate_checks(root, data_dir)):
        try:
            checks += collector()
        except Exception as exc:  # 自检本身不崩溃
            checks.append(_check(
                "环境", "检查器异常", "warn",
                f"{type(exc).__name__}（该组检查未完成）",
                "把本报告留存并人工复查对应目录。"))
    counts = {status: sum(1 for c in checks if c["status"] == status)
              for status in ("ok", "warn", "fail")}
    verdict = ("fail" if counts["fail"]
               else "warn" if counts["warn"] else "ok")
    return {
        "version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "root": str(root),
        "data_dir": str(data_dir),
        "verdict": verdict,
        "counts": counts,
        "checks": checks,
        "readonly": True,
    }


def format_doctor(report: dict) -> str:
    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    lines = [f"轩哥AI智能体平台 doctor 自检 v{report['version']}"
             f"（只读）：结论 {report['verdict']}，"
             f"✅{report['counts']['ok']} ⚠️{report['counts']['warn']} "
             f"❌{report['counts']['fail']}"]
    category = None
    for check in report["checks"]:
        if check["category"] != category:
            category = check["category"]
            lines.append(f"\n【{category}】")
        lines.append(f"{icons.get(check['status'], '?')} "
                     f"{check['name']}：{check['detail']}")
        if check.get("fix"):
            lines.append(f"   修复建议：{check['fix']}")
    if report["verdict"] == "ok":
        lines.append("\n全部正常。✅")
    elif report["verdict"] == "warn":
        lines.append("\n有警告项（多为未初始化/显式开启状态），"
                     "按上修复建议确认即可。")
    else:
        lines.append("\n有失败项，先按上修复建议处理再发布/运行自动化。")
    return "\n".join(lines)
