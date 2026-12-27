"""一键自检（doctor）：环境/配置/数据/安全门全检 + 修复建议。

只读口径（如实标注）：不创建目录、不写数据库内容（SQLite 一律
``mode=ro``）、不入告警中心、不启动 Listener/SCM、不发网络
请求、不读凭据值（环境变量只报存在/不存在）。唯一例外是
SQLite 本身：以 ``mode=ro`` 打开 WAL 模式库时，SQLite 可能
新建 ``-wal``/``-shm`` sidecar 文件且关闭后遗留——doctor
检测并报告本次自检期间新出现的 sidecar，但不删除（并发进程
可能正在使用，手动删 sidecar 可丢未 checkpoint 数据）。
任何单项检查失败都降级为该项 warn/fail 并给出修复建议，
绝不让自检本身崩溃掩盖问题。
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sqlite3
import stat as stat_module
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
    ("tools/daily.py", "日常实用化入口"),
    ("tools/model.py", "本地模型入口"),
    ("src/xg_platform/daily_utility.py", "日常实用化模块"),
    ("src/xg_platform/local_model_utility.py",
     "本地模型实用化模块"),
    ("docs/USER_MANUAL.md", "用户手册"),
    ("docs/ARCHITECTURE.md", "架构文档"),
    ("docs/API_REFERENCE.md", "API 参考"),
    ("docs/MIGRATION_GUIDE.md", "迁移指南"),
    ("CHANGELOG.md", "变更日志"),
    ("skills/catalog.json", "技能目录"),
    ("pyproject.toml", "项目元数据"),
)

_CONFIG_FILES = ("agents.json", "write_policy.json", "web_fetch.json",
                 "code_sandbox.json", "model_providers.json")


# bidi 控制、零宽与不可见格式字符：报告一律剥离（R8 C 路 M7）。
_INVISIBLE = frozenset(
    "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2066\u2067\u2068\u2069\ufeff\u00ad\u061c")
_MAX_READ_BYTES = 4 * 1024 * 1024


def _clean(value: object, limit: int = 500) -> str:
    """剥离控制字符/bidi/零宽并限长，防文件名/库字段伪造输出。"""
    text = str(value)[: limit * 2]
    return "".join(
        ch if not (ord(ch) < 32 or 127 <= ord(ch) <= 159
                   or ch in _INVISIBLE) else " "
        for ch in text).strip()[:limit]


def _check(category: str, name: str, status: str, detail: str,
           fix: str = "") -> dict:
    return {"category": category, "name": _clean(name, 120),
            "status": status, "detail": _clean(detail),
            "fix": _clean(fix) if status != "ok" else ""}


def _is_link(info: os.stat_result) -> bool:
    attrs = getattr(info, "st_file_attributes", 0)
    return stat_module.S_ISLNK(info.st_mode) or bool(
        attrs & getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT",
                        0x400))


def _path_diag(path: Path, *, directory: bool = False,
               root: Path | None = None) -> str | None:
    """存在性围栏：逐级 lstat 拒链接/junction/reparse 与类型不符。"""
    if root is not None:
        try:
            relative = path.relative_to(root)
        except ValueError:
            return "越出项目根，拒绝"
        current = root
        for part in relative.parts[:-1]:
            current = current / part
            try:
                parent_info = current.lstat()
            except OSError:
                return "缺失"
            if _is_link(parent_info):
                return "父目录为符号链接/junction/reparse，拒绝"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "缺失"
    except OSError:
        return "不可读"
    if _is_link(info):
        return "为符号链接/junction/reparse，拒绝"
    if directory:
        return None if stat_module.S_ISDIR(info.st_mode) \
            else "非目录"
    return None if stat_module.S_ISREG(info.st_mode) \
        else "非普通文件"


def _read_text(path: Path, root: Path | None = None) -> str | None:
    """围栏限长读（R8 H1）：拒链接/非普通文件，实读上限 4MiB+1。

    FIFO 打开前即拒不挂死，/dev/zero 等设备不读不 OOM；
    O_NOFOLLOW|O_NONBLOCK（可用时）打开后 fstat 复核。
    """
    if _path_diag(path, root=root) is not None:
        return None
    try:
        before = path.lstat()
    except OSError:
        return None
    if before.st_size > _MAX_READ_BYTES:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if _is_link(info) or not stat_module.S_ISREG(info.st_mode):
            return None
        if before.st_ino and info.st_ino and \
                (before.st_dev, before.st_ino) != \
                (info.st_dev, info.st_ino):
            return None
        chunks: list[bytes] = []
        remaining = _MAX_READ_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > _MAX_READ_BYTES:
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _version_checks(root: Path) -> list[dict]:
    checks = []
    pyproject = _read_text(root / "pyproject.toml", root) or ""
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    pyproject_version = match.group(1) if match else None
    readme = _read_text(root / "README.md", root) or ""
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
    changelog = _read_text(root / "CHANGELOG.md", root) or ""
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
        diag = _path_diag(root / relative,
                          directory=relative == "src/xg_platform",
                          root=root)
        checks.append(_check(
            "环境", label, "ok" if diag is None else "fail",
            relative + ("" if diag is None else f" {diag}"),
            f"从可移植包/GitHub 恢复 {relative}，或重新导出完整包。"))
    return checks


def _config_checks(root: Path) -> list[dict]:
    checks = []
    config_dir = root / "config"
    for name in _CONFIG_FILES:
        path = config_dir / name
        diag = _path_diag(path, root=root)
        if diag is not None:
            checks.append(_check(
                "配置", name, "warn",
                f"{diag}（相关功能 fail-closed 禁用）",
                f"从可移植包恢复 config/{name} 后复查。"))
            continue
        try:
            text = _read_text(path, root)
            if text is None:
                raise ValueError("围栏读取拒绝或超限/编码错误")
            json.loads(text)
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
            from .observability import readonly_uri
            with closing(sqlite3.connect(
                    readonly_uri(path), uri=True,
                    timeout=2.0)) as db:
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
    # 写策略：偏离基线（>64KB / >20 次每小时 / denied 为空）
    # 且已启用时 warn 列明；未启用时偏离不生效，不误报。
    try:
        from .write_approval import load_write_policy
        policy = load_write_policy(root / "config" / "write_policy.json")
        deviations = []
        if policy.enabled:
            if policy.max_bytes > 64 * 1024:
                deviations.append(
                    f"单文件上限 {policy.max_bytes} 字节 > 基线 65536")
            hourly = policy.rate_limit * 3600 \
                / policy.rate_window_seconds
            if hourly > 20:
                deviations.append(
                    f"限流约 {hourly:g} 次/小时 > 基线 20 次/小时")
            if not policy.denied_prefixes:
                deviations.append("denied_prefixes 为空（基线应非空）")
        checks.append(_check(
            "安全门", "始终允许写策略",
            "warn" if deviations else "ok",
            f"enabled={policy.enabled}，上限 {policy.max_bytes} 字节，"
            f"限流 {policy.rate_limit}/{policy.rate_window_seconds}s，"
            f"排除 {','.join(policy.denied_prefixes) or '无'}"
            "（代码/配置/技能/状态文件另有硬下限走人工审批）"
            + ("；偏离基线：" + "；".join(deviations)
               if deviations else ""),
            "确认偏离是 Cameron 显式决定；否则恢复基线：上限 "
            "65536 字节、20 次/小时、denied_prefixes 非空，"
            "或 py tools\\approvals.py policy off 关闭自动批准。"))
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
    # 模型/交易凭据存在性（只报有无）；存在即 warn 提示确认来源
    present = [name for name in _CREDENTIAL_ENV if os.environ.get(name)]
    checks.append(_check(
        "安全门", "真实凭据环境变量",
        "warn" if present else "ok",
        "已设置：" + ("、".join(present) if present else "无")
        + "（仅报存在，不读值；传输层仍硬禁用）",
        "确认这些凭据是 Cameron 本人设置且仍需要；不用时从环境"
        "清除。真实模型/交易接入仍须单独批准，永不开启提币。"))
    enable_present = [name for name in _ENABLE_ENV
                      if os.environ.get(name) == "1"]
    if enable_present:
        checks.append(_check(
            "安全门", "显式开启开关环境变量", "warn",
            "已设置：" + "、".join(enable_present),
            "确认是 Cameron 本次显式决定；用完清除，避免长期开启。"))
    # 插件启用状态：默认全禁用，有已启用插件时 warn 列明
    try:
        from .plugins import load_enabled, load_plugins
        plugins = load_plugins(root / "plugins")
        enabled = load_enabled(data_dir) & set(plugins)
        checks.append(_check(
            "安全门", "插件", "warn" if enabled else "ok",
            f"{len(plugins)} 个插件（启用 {len(enabled)}"
            + (f"：{'、'.join(sorted(enabled))}" if enabled else "")
            + "，能力白名单+默认禁用）",
            "确认已启用插件是 Cameron 显式启用；不用时 "
            "py tools\\plugins.py disable <名称> 禁用。"))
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
    # v0.3/v0.9：多模态 OCR 默认禁用、语音/TTS 只做文本层，
    # 深化真实行为（语音确认不授权/超时、截图零调用、播报脱敏）
    try:
        from .acceptance import multimodal_deepening_probe
        from .multimodal import multimodal_status
        multi = multimodal_status()
        deepening = multimodal_deepening_probe()
        safe = multi["ocr"] == "disabled_by_default" \
            and multi["voice_input"] == "transcript_only" \
            and multi["tts"] == "script_only"
        checks.append(_check(
            "安全门", "多模态语音/OCR",
            "ok" if safe else "warn",
            f"OCR={multi['ocr']}，语音={multi['voice_input']}，"
            f"TTS={multi['tts']}，图片元数据={multi['image_metadata']}"
            f"（输入永不构成授权）；深化：{deepening}",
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
            and fed["evaluate_never_acceptable"] is True \
            and fed["transport_approved"] is False \
            and fed["asymmetric_signing"]["available"] is True
        checks.append(_check(
            "安全门", "协作网络联邦骨架",
            "ok" if safe else "warn",
            f"网络服务={fed['network_service']}，"
            f"信任默认={fed['trust_default']}，"
            f"记忆共享默认={fed['memory_sharing_default']}，"
            "Ed25519 骨架可用（须钉住公钥），传输未批准、"
            "委托受理永不 acceptable",
            "接任何传输前须 Cameron 单独批准并评估经审计密码库。"))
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
    # v0.5：技能风险门（空状态默认口径；当前已启用的高风险
    # 技能 warn 列明，确认是显式决定而非状态被改）
    try:
        from .skills import (
            RISK_ELEVATED, RISK_STANDARD, load_skill_state,
            load_skills, skill_enabled)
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
        state = load_skill_state(data_dir)
        elevated_enabled = sorted(
            s.name for s in elevated
            if skill_enabled(s.name, state, s))
        checks.append(_check(
            "安全门", "技能风险门",
            "ok" if safe and not elevated_enabled else "warn",
            (f"{len(skills)} 个技能（高风险 {len(elevated)} 个"
             f"默认禁用、标准 {len(standard)} 个默认启用，"
             "启用绑定内容哈希；"
             + (f"已启用高风险技能：{'、'.join(elevated_enabled)}）"
                if elevated_enabled else "无高风险技能已启用）"))
            if skills else
            "未发现技能包（无技能可执行，fail-closed）",
            "确认已启用高风险技能是 Cameron 显式启用；不用时 "
            "py tools\\skills.py disable <名称> 禁用。"
            "高风险技能须 enable 显式启用；内容改动后重新 enable。"))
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
    # v0.5：安全审计 R4 报告记录（复用验收结构化校验，
    # 只核报告结构，未重跑审计）
    from .acceptance import _r4_report_structured
    audit_r4 = _read_text(
        root / "docs" / "SECURITY_AUDIT_R4.md", root) or ""
    safe = bool(audit_r4) and _r4_report_structured(audit_r4)
    checks.append(_check(
        "安全门", "安全审计 R4",
        "ok" if safe else "warn",
        "报告记录：高危 5/中危 28 已修复，残余如实记录"
        "（doctor 只核报告结构，未重跑审计）" if safe else
        "docs/SECURITY_AUDIT_R4.md 缺失或结构/残余口径不完整",
        "从可移植包/GitHub 恢复 R4 报告；接真实模型/联邦传输/"
        "实盘前先处理对应残余。"))
    # v0.6：生产就绪准备（清单校验 + UNKNOWN 存量，只读不生成脚本）
    try:
        from .production_readiness import production_readiness_summary
        ready = production_readiness_summary(root, data_dir)
        safe = ready["checklist_ok"] \
            and not ready.get("unknown_scan_blockers") \
            and ready["unknown_quarantined"] == 0 \
            and not ready["quarantine_fenced"] \
            and ready["approval_required"] is True \
            and ready["production_started"] is False \
            and ready.get("production_started_status") \
            == "unknown_not_measured"
        checks.append(_check(
            "安全门", "生产就绪准备",
            "ok" if safe else "warn",
            f"上线清单 {ready['checklist_items']} 项校验"
            f"{'通过' if ready['checklist_ok'] else '未通过'}，"
            f"UNKNOWN 存量 {ready['unknown_quarantined']} 项，"
            f"H2-D 现场验收未做 {len(ready['h2d_not_tested'])} 项，"
            "生产入口"
            + ("已存在" if ready["production_entry_present"]
               else "未实现（安装脚本必然拒绝）")
            + "，批准未下；生产启动状态未实测"
              "（unknown，production_started=False 仅兼容标记，"
              "不代表已核实未启动）",
            "运行 py tools\\production_readiness.py readiness 看 "
            "blockers；UNKNOWN 非零先按处置流程审计，"
            "不得自动清除/重放。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "生产就绪准备", "warn",
            f"状态读取失败 {type(exc).__name__}（按未就绪处理）",
            "运行 py tools\\production_readiness.py readiness 复查。"))
    # v0.6：非对称签名骨架（内存向量核验，不读本机种子、不联网）
    try:
        from .asymmetric_signing import (
            asymmetric_signing_status, public_key_from_seed,
            sign_message, verify_message)
        signing = asymmetric_signing_status()
        seed = bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b3269197"
            "03bac031cae7f60")
        public = public_key_from_seed(seed)
        vector_ok = public.hex() == (
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325a"
            "f021a68f707511a") and verify_message(
                public, sign_message(seed, b""), b"")
        safe = signing["available"] is True \
            and signing["scheme"] == "ed25519" \
            and signing["implementation"] \
            == "pure-python-rfc8032-stdlib" \
            and signing["constant_time"] is False \
            and signing["transport_approved"] is False \
            and signing["decision_ceiling"] == "needs_confirmation" \
            and signing["pinning"] \
            == "explicit_local_pin_required" and vector_ok
        checks.append(_check(
            "安全门", "非对称签名与公钥钉住",
            "ok" if safe else "warn",
            f"Ed25519 纯标准库骨架，RFC 8032 向量"
            f"{'通过' if vector_ok else '未通过'}，"
            "自报公钥不构成身份、须本地显式钉住，"
            "非恒定时间如实标注，传输未批准、受理上限人工确认",
            "接联邦传输前须 Cameron 单独批准，并评估经审计"
            "密码库/操作系统密钥库；运行 "
            "py tools\\federation.py status 复查。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "非对称签名与公钥钉住", "warn",
            f"状态/向量核验失败 {type(exc).__name__}（按未批准处理）",
            "运行 py tools\\federation.py status 复查；"
            "不要在未钉住公钥时信任对端签名。"))
    # v0.6：性能与可靠性 R2（报告 + 索引代码口径 + 内存链校验；
    # 不写 root/data，不依赖墙钟）
    try:
        import inspect

        from .agent_core import AgentMemoryStore
        from .knowledge_base import KnowledgeBase
        from .observability import (
            AlertStore, chain_values, ensure_chain_columns,
            verify_chain)
        report = _read_text(
            root / "docs" / "PERFORMANCE_R2.md", root) or ""
        sources = "".join((
            inspect.getsource(AgentMemoryStore.__init__),
            inspect.getsource(KnowledgeBase.__init__),
            inspect.getsource(AlertStore.__init__),
            inspect.getsource(ensure_chain_columns)))
        index_markers = (
            "idx_agent_memories_ns_created",
            "idx_agent_memories_expires",
            "idx_knowledge_current_recent",
            "idx_platform_alerts_unacked",
            "idx_platform_alerts_dedupe",
            "chain_null")
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute(
                "CREATE TABLE doctor_audit (audit_id TEXT, at TEXT)")
            ensure_chain_columns(
                db, "doctor_audit", ("audit_id", "at"))
            seq, prev, digest = chain_values(
                db, "doctor_audit",
                {"audit_id": "doctor", "at": "2026-12-26"})
            db.execute(
                "INSERT INTO doctor_audit VALUES (?,?,?,?,?)",
                ("doctor", "2026-12-26", seq, prev, digest))
            chain = verify_chain(
                db, "doctor_audit", ("audit_id", "at"))
            chain_indexes = {row[1] for row in db.execute(
                "PRAGMA index_list(doctor_audit)")}
        safe = all(marker in report for marker in (
                "1943", "零新增", "fail-closed")) \
            and all(marker in sources for marker in index_markers) \
            and chain["ok"] and chain["rows"] == 1 \
            and "idx_doctor_audit_chain_null" in chain_indexes
        checks.append(_check(
            "安全门", "性能与可靠性 R2",
            "ok" if safe else "warn",
            "记忆/知识/告警/审计链索引口径齐全，内存审计链"
            f"校验{'通过' if chain['ok'] else '未通过'}，"
            "报告基线 1943、零新增相关失败、故障 fail-closed"
            if safe else
            "PERFORMANCE_R2 报告或 R2 索引/链校验口径不完整",
            "从可移植包恢复 docs/PERFORMANCE_R2.md 与发布版源码；"
            "不要为提速降低 PBKDF2/审计校验/竞态断言。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "性能与可靠性 R2", "warn",
            f"口径核验失败 {type(exc).__name__}",
            "运行 py tools\\benchmark.py --quick 与性能 R2 测试复查；"
            "不要为提速降低安全参数。"))
    # v0.7：协作竞标/仲裁离线模拟（合成注册表，不执行工具）
    try:
        import tempfile

        from .agent_runtime import AgentRuntime
        from .team_orchestration import (
            BidTask, ConflictArbiter, Proposal, TeamAuction,
            capability_is_safe, unsafe_text_hits)
        with tempfile.TemporaryDirectory(
                prefix="xg-doctor-team-") as tmp:
            registry = Path(tmp) / "agents.json"
            registry.write_text(json.dumps({
                "schema_version": 1,
                "agents": [
                    {"id": "commander", "name": "总指挥",
                     "enabled": True, "mode": "orchestrator",
                     "permissions": ["task.route",
                                     "task.summarize"]},
                    {"id": "engineering", "name": "研发工程",
                     "enabled": False, "mode": "specialist",
                     "permissions": ["project.read"]},
                    {"id": "quant_research", "name": "量化研究",
                     "enabled": False, "mode": "specialist",
                     "permissions": ["research.quant"]},
                    {"id": "safety_supervisor", "name": "安全监督",
                     "enabled": True, "mode": "policy",
                     "permissions": ["task.review", "task.block"]},
                ]}, ensure_ascii=False), encoding="utf-8")
            runtime = AgentRuntime(registry)
            award = TeamAuction(runtime).award(
                BidTask("doctor-bid", "查看项目代码文件结构"))
            dangerous = TeamAuction(runtime).award(
                BidTask("doctor-danger", "删除项目文件"))
            unsafe = ConflictArbiter(runtime).arbitrate(
                "行情方案",
                [Proposal(
                    "quant_research", "直接下单做多 BTC",
                    "research.quant", evidence=("行情",),
                    confidence=0.9),
                 Proposal(
                    "engineering", "只读查看项目", "project.read",
                    evidence=("清单",), confidence=0.5)])
        safe = award.status == "plan_only" \
            and award.winner is not None \
            and award.winner.agent_id == "engineering" \
            and award.winner.mode == "plan_only" \
            and dangerous.status == "escalated" \
            and dangerous.winner is None \
            and unsafe.status == "escalated" \
            and unsafe.winner_agent_id is None \
            and capability_is_safe("project.read") \
            and not capability_is_safe("project.write") \
            and bool(unsafe_text_hits("删除项目文件"))
        checks.append(_check(
            "安全门", "协作竞标与仲裁",
            "ok" if safe else "warn",
            "离线模拟：未启用专家 plan-only 中标、危险目标 "
            "escalated、越界仲裁主张升级，能力白名单分级，"
            "中标/裁决永不构成执行授权" if safe else
            "竞标/仲裁安全口径异常（合成注册表核验未通过）",
            "运行 py tools\\collaboration.py bid 查看项目结构 与 "
            "arbitrate --sample 复查；不要绕过竞标安全筛。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "协作竞标与仲裁", "warn",
            f"模拟核验失败 {type(exc).__name__}（按不派单处理）",
            "运行 py tools\\collaboration.py bid 查看项目结构 复查。"))
    # v0.7：可视化报告内存渲染（只读聚合，不落盘、不启动服务）
    try:
        from .report_export import (
            build_dashboard_report, render_report_html,
            render_report_pdf)
        from .visualization import detect_trend_anomalies
        report = build_dashboard_report(data_dir, days=14)
        viz = report["visualization"]
        page = render_report_html(report)
        pdf = render_report_pdf(report)
        anomalies = detect_trend_anomalies(
            [{"date": f"2026-12-{day:02d}", "value": value}
             for day, value in enumerate(
                 (10, 11, 9, 10, 11, 10, 9, 10, 0), start=1)],
            "doctor任务量")
        safe = all(key in viz for key in (
                "collaboration", "performance", "budget",
                "anomalies", "source_health")) \
            and bool(viz["source_health"]) \
            and all(marker in page for marker in (
                "协作", "绩效", "预算", "趋势异常标注",
                "Content-Security-Policy")) \
            and not any(marker in page for marker in (
                "<script", "<link", "src=", "href=",
                "http://", "https://")) \
            and pdf.startswith(b"%PDF-1.4") \
            and b"%%EOF" in pdf \
            and len(anomalies) == 1 \
            and anomalies[0]["kind"] == "drop"
        degraded = sum(
            1 for entry in viz["source_health"].values()
            if entry.get("status") != "ok")
        checks.append(_check(
            "安全门", "可视化报告",
            "ok" if safe else "warn",
            "协作/绩效/预算/异常聚合齐全，HTML 零外部资源、"
            f"PDF 骨架有效，逐源健康标注（降级源 {degraded}，"
            "doctor 内存渲染不落盘）" if safe else
            "可视化聚合/报告渲染口径不完整",
            "运行 py tools\\report_export.py both 复查导出；"
            "数据源降级先看 source_health，不要把缺失当 0。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "可视化报告", "warn",
            f"报告核验失败 {type(exc).__name__}",
            "运行 py tools\\dashboard.py 与 "
            "py tools\\report_export.py both 复查。"))
    # v0.7：安全审计 R5 报告记录（复用验收结构化校验，
    # 只核报告结构，未重跑审计）
    from .acceptance import _r5_report_structured
    audit_r5 = _read_text(
        root / "docs" / "SECURITY_AUDIT_R5.md", root) or ""
    safe = bool(audit_r5) and _r5_report_structured(audit_r5)
    checks.append(_check(
        "安全门", "安全审计 R5",
        "ok" if safe else "warn",
        "报告记录：高危 3/中危 21 已修复、86 例回归，残余如实记录"
        "（doctor 只核报告结构，未重跑审计）" if safe else
        "docs/SECURITY_AUDIT_R5.md 缺失或结构/残余口径不完整",
        "从可移植包/GitHub 恢复 R5 报告；接联邦传输/生产/"
        "实盘前先处理对应残余。"))
    # v0.8/R6：自动化日历/效果/规则链只读复验（不执行规则）。
    # 未初始化（无库/无相关表）属正常初始状态记 ok；无效定义、
    # 拒绝/检测失败、running/pending 疑似卡死、聚合降级记 warn。
    try:
        from .automation_deepening import (
            build_schedule_calendar, collect_rule_chains,
            evaluate_automation_effectiveness)
        calendar = build_schedule_calendar(data_dir, days=7)
        effect = evaluate_automation_effectiveness(data_dir, days=30)
        chains = collect_rule_chains(data_dir)
        rules_eff = effect["rules"]
        jobs_eff = effect["scheduled_jobs"]
        invalid_edges = sum(
            1 for e in chains["edges"] if e.get("invalid"))
        problems = []
        if calendar["invalid_count"]:
            problems.append(
                f"日历无效定义 {calendar['invalid_count']} 个")
        if invalid_edges:
            problems.append(f"链无效边 {invalid_edges} 条")
        if rules_eff["rejected_invalid"] or rules_eff["detect_failed"]:
            problems.append(
                f"近30天拒绝无效 {rules_eff['rejected_invalid']}、"
                f"检测失败 {rules_eff['detect_failed']}")
        if rules_eff.get("pending_stale"):
            problems.append(
                f"pending 疑似遗留 {rules_eff['pending_stale']} 个")
        if jobs_eff["running_stale"]:
            problems.append(
                f"定时 running 疑似卡死 {jobs_eff['running_stale']} 个")
        if effect["degraded"]:
            problems.append("效果聚合降级")
        initialized = calendar["available"] or effect["available"] \
            or chains["available"]
        rate = rules_eff["success_rate"]
        checks.append(_check(
            "安全门", "自动化日历与效果",
            "warn" if problems else "ok",
            (f"日历7天投影 {calendar['total_entries']} 次"
             f"（启用 {calendar['enabled_entries']}），"
             f"规则成功率 "
             + (f"{rate:.1%}" if rate is not None else "无数据")
             + f"（分母含拒绝/检测失败），定时完成 "
               f"{jobs_eff['completed']}/终态 {jobs_eff['terminal']}，"
               f"规则链 {len(chains['edges'])} 边"
               + ("、有环（运行时有界终止）" if chains["has_cycle"]
                  else "")
             + ("；问题：" + "、".join(problems) if problems else ""))
            if initialized else
            "自动化未初始化（无规则/定时表，默认不自动执行）",
            "运行 py tools\\rules.py calendar / effectiveness / "
            "chains 复查；无效定义删除或修正，卡死任务人工核查，"
            "不要把降级/缺失当成功。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "自动化日历与效果", "warn",
            f"只读复验失败 {type(exc).__name__}（按未确认处理）",
            "运行 py tools\\rules.py calendar 与 effectiveness "
            "复查；修复前不要依赖自动化投影/成功率。"))
    # v0.8：插件与技能市场（本地离线，只读清单/求解，不安装）
    try:
        from .marketplace import (
            Candidate, DependencyRequirement, VersionConstraint,
            check_updates, collect_inventory, parse_manifest,
            parse_requirement, resolve_dependencies, sample_manifest)
        inventory = collect_inventory(
            skills_dir=root / "skills",
            plugins_dir=root / "plugins", data_dir=data_dir)
        rows = inventory["packages"]
        updates = check_updates(
            rows, parse_manifest(sample_manifest(rows)),
            inventory_errors=inventory["errors"]) if rows else None
        plan = resolve_dependencies(
            [parse_requirement("text_analysis>=1.0.0,<2.0.0")],
            {"text_analysis": [Candidate(
                "text_analysis", "1.0.0",
                (DependencyRequirement(
                    "text_tools", VersionConstraint("1.0.0", "")),),
                kind="plugin")],
             "text_tools": [Candidate(
                 "text_tools", "1.0.0", kind="plugin")]})
        conflict = resolve_dependencies(
            [parse_requirement("text_tools>=9.0.0")],
            {"text_tools": [Candidate(
                "text_tools", "1.0.0", kind="plugin")]})
        safe = not inventory["errors"] \
            and inventory["platform_version"] == __version__ \
            and (updates is None
                 or (updates["summary"].get("up_to_date")
                     == len(rows)
                     and updates["auto_update"] is False)) \
            and plan["status"] == "resolved" \
            and plan["install_order"] == [
                "text_tools", "text_analysis"] \
            and conflict["status"] == "conflict"
        checks.append(_check(
            "安全门", "插件与技能市场",
            "ok" if safe else "warn",
            f"已装 {len(rows)} 包离线清单同版本判定、依赖求解"
            "拓扑序与冲突判定正常，永不自动下载/安装/启用，"
            "离线清单未签名如实标注" if safe else
            "市场清单/更新判定/依赖求解口径异常"
            f"（清单错误 {len(inventory['errors'])}）",
            "运行 py tools\\marketplace.py inventory 与 "
            "check-updates 复查；清单异常不要自动安装/启用。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "插件与技能市场", "warn",
            f"市场核验失败 {type(exc).__name__}（按不安装处理）",
            "运行 py tools\\marketplace.py inventory 复查。"))
    # v0.8：自动化规则链（静态分析合成核验 + 现有链只读）
    try:
        from .automation_deepening import (
            analyze_rule_chains, collect_rule_chains)
        from .automation_rules import MAX_CHAIN_DEPTH
        synthetic = analyze_rule_chains([
            {"rule_id": "r1", "name": "上游", "enabled": 1,
             "event_type": "queue_idle", "condition": {}},
            {"rule_id": "r2", "name": "下游", "enabled": 1,
             "event_type": "rule_executed",
             "condition": {"source_rule": "上游",
                           "status": "executed"}},
            {"rule_id": "r3", "name": "末端", "enabled": 1,
             "event_type": "rule_executed",
             "condition": {"source_rule": "下游",
                           "status": "executed"}}])
        existing = collect_rule_chains(data_dir)
        invalid_edges = sum(
            1 for e in existing["edges"] if e.get("invalid"))
        safe = MAX_CHAIN_DEPTH == 5 \
            and len(synthetic["edges"]) == 2 \
            and synthetic["longest_chain_nodes"] == 3 \
            and not synthetic["has_cycle"] \
            and invalid_edges == 0
        checks.append(_check(
            "安全门", "自动化规则链",
            "ok" if safe else "warn",
            f"链深上限 {MAX_CHAIN_DEPTH}、同链只执行一次防环、"
            f"静态边/最长链分析正常，现有规则链 "
            f"{len(existing['edges'])} 边"
            + ("（有环，运行时有界终止）"
               if existing["has_cycle"] else "")
            + "，链不构成授权" if safe else
            f"规则链口径异常（无效边 {invalid_edges} 条）",
            "运行 py tools\\rules.py chains 复查；无效上游修正"
            "或删除，链中动作仍走既有白名单与审批门。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "自动化规则链", "warn",
            f"规则链核验失败 {type(exc).__name__}（按未确认处理）",
            "运行 py tools\\rules.py chains 复查。"))
    # v0.8：安全审计 R6 报告记录（复用验收结构化校验，
    # 只核报告结构，未重跑审计）
    from .acceptance import _r6_report_structured
    audit_r6 = _read_text(
        root / "docs" / "SECURITY_AUDIT_R6.md", root) or ""
    safe = bool(audit_r6) and _r6_report_structured(audit_r6)
    checks.append(_check(
        "安全门", "安全审计 R6",
        "ok" if safe else "warn",
        "报告记录：高危 1/中危 17 已修复、70 例回归，残余如实记录"
        "（doctor 只核报告结构，未重跑审计）" if safe else
        "docs/SECURITY_AUDIT_R6.md 缺失或结构/残余口径不完整",
        "从可移植包/GitHub 恢复 R6 报告；接市场自动安装/"
        "联邦传输/生产前先处理对应残余。"))
    # v0.9：模拟盘实验室 paper_lab（合成数据真实行为校验，
    # 与验收量化步同探针；不碰真实账户/key/文件 kill switch）
    try:
        from .acceptance import paper_lab_probe
        detail = paper_lab_probe()
        checks.append(_check(
            "安全门", "模拟盘实验室 paper_lab", "ok",
            detail + "，非实盘/非投资建议",
            "运行 py tools\\strategy_lab.py dashboard --sample、"
            "robustness --sample 与 drill 复查。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "模拟盘实验室 paper_lab", "warn",
            f"模拟核验失败 {type(exc).__name__}（按未确认处理）",
            "运行 py tools\\strategy_lab.py drill 与 "
            "dashboard --sample 复查；修复前不要据模拟结果决策。"))
    # v0.9：安全审计 R7 报告记录（复用验收结构化校验，
    # 只核报告结构，未重跑审计）
    from .acceptance import _r7_report_structured
    audit_r7 = _read_text(
        root / "docs" / "SECURITY_AUDIT_R7.md", root) or ""
    safe = bool(audit_r7) and _r7_report_structured(audit_r7)
    checks.append(_check(
        "安全门", "安全审计 R7",
        "ok" if safe else "warn",
        "报告记录：高危 2/中危 19 已修复、77 例回归，残余如实记录"
        "（doctor 只核报告结构，未重跑审计）" if safe else
        "docs/SECURITY_AUDIT_R7.md 缺失或结构/残余口径不完整",
        "从可移植包/GitHub 恢复 R7 报告；接实盘/联邦传输/"
        "生产前先处理对应残余。"))
    # v1.0：全平台整合演练清单草案（只读校验清单数据与
    # 文档对照，不跑演练本身、不构成上线批准）
    try:
        from .acceptance import integration_drill_checklist_probe
        detail = integration_drill_checklist_probe(root)
        checks.append(_check(
            "安全门", "全平台整合演练", "ok", detail,
            "运行 py tools\\integration_drill.py all 复查演练；"
            "清单为发布草案记录；1.0.0 已正式发布，生产"
            "能力仍各自单独批准。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "全平台整合演练", "warn",
            f"演练清单核验失败 {type(exc).__name__}"
            "（按未批准处理）",
            "运行 py tools\\integration_drill.py checklist 复查；"
            "修复前不要宣称 v1.0 可发布。"))
    # v1.0：文档完整性（手册示例/链接/架构/API/迁移
    # 静态只读校验，不执行被检代码）
    try:
        from .acceptance import documentation_probe
        detail = documentation_probe(root)
        checks.append(_check(
            "安全门", "文档完整性", "ok", detail,
            "运行 py tools\\docs_check.py check 复查；"
            "API 漂移用 generate-api 重新生成。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "文档完整性", "warn",
            f"文档校验未通过 {type(exc).__name__}"
            "（详情见 docs_check）",
            "运行 py tools\\docs_check.py check 查看问题清单；"
            "修复文档漂移后再发布。"))
    # v1.0：安全审计 R8 报告记录（复用验收结构化校验，
    # 只核报告结构，未重跑审计）
    from .acceptance import _r8_report_structured
    audit_r8 = _read_text(
        root / "docs" / "SECURITY_AUDIT_R8.md", root) or ""
    safe = bool(audit_r8) and _r8_report_structured(audit_r8)
    checks.append(_check(
        "安全门", "安全审计 R8",
        "ok" if safe else "warn",
        "报告记录：高危 7/中危 22 已修复、69 例回归，残余如实记录"
        "（doctor 只核报告结构，未重跑审计）" if safe else
        "docs/SECURITY_AUDIT_R8.md 缺失或结构/残余口径不完整",
        "从可移植包/GitHub 恢复 R8 报告；接真实能力前"
        "先处理对应残余。"))
    # v1.1.0：安全审计 R9 报告记录（只核结构，未重跑审计）
    from .acceptance import _r9_report_structured
    audit_r9 = _read_text(
        root / "docs" / "SECURITY_AUDIT_R9.md", root) or ""
    safe9 = bool(audit_r9) and _r9_report_structured(audit_r9)
    checks.append(_check(
        "安全门", "安全审计 R9",
        "ok" if safe9 else "warn",
        "报告记录：高危 2/中危 14 已修复、45 例回归，残余如实"
        "记录（doctor 只核报告结构，未重跑审计；未测真实 "
        "Ollama 环境）" if safe9 else
        "docs/SECURITY_AUDIT_R9.md 缺失或结构/残余口径不完整",
        "从可移植包/GitHub 恢复 R9 报告；接真实能力前"
        "先处理对应残余。"))
    # v1.1.0：日常实用化（模板只渲染不派发、简报只读三态；
    # 与验收独立步同探针，不写文件不联网）
    try:
        from .acceptance import daily_utility_probe
        detail = daily_utility_probe(root, data_dir)
        checks.append(_check(
            "安全门", "日常实用化（模板/简报）", "ok", detail,
            "运行 py tools\\daily.py templates 与 "
            "py tools\\daily.py briefing 复查。"))
    except Exception as exc:
        # R9 C-M5：核验失败升 fail（自定义模板损坏等不再只 warn）。
        checks.append(_check(
            "安全门", "日常实用化（模板/简报）", "fail",
            f"日常实用化核验失败 {type(exc).__name__}"
            "（含自定义模板损坏检查）",
            "运行 py tools\\daily.py templates 复查；"
            "自定义模板损坏时修复 data/task_templates.json。"))
    # v1.1.0：本地模型实用化（体检不自动安装/下载、模板 Mock
    # 标注、用量只记元数据；探针不写文件不联网）
    try:
        from .local_model_utility import (
            ModelUsageStore, local_model_utility_probe)
        detail = local_model_utility_probe()
        usage_path = data_dir / "local_model_usage.sqlite3"
        if usage_path.is_file():
            usage_stats = ModelUsageStore(
                usage_path, read_only=True).stats()
            detail += (f"；用量库只读检查 ok"
                       f"（{usage_stats['total']} 条）")
        else:
            detail += "；用量库未初始化（尚无记录）"
        detail += "；未测真实 Ollama 环境（默认不连回环）"
        checks.append(_check(
            "安全门", "本地模型实用化（体检/模板/用量）", "ok",
            detail,
            "运行 py tools\\model.py ollama-doctor 体检；"
            "未装 Ollama 时按指引手动安装，平台不自动下载。"))
    except Exception as exc:
        checks.append(_check(
            "安全门", "本地模型实用化（体检/模板/用量）", "fail",
            f"本地模型实用化核验失败 {type(exc).__name__}"
            "（含用量库只读检查；未测真实 Ollama 环境）",
            "运行 py tools\\model.py ollama-doctor 与 "
            "py tools\\model.py ollama-usage 复查；"
            "用量库损坏时先备份再处理，不要直接删库。"))
    checks.append(_check(
        "安全门", "生产 Listener/SCM", "ok",
        "doctor 未启动任何服务；生产 Listener/SCM 真实状态未实测"
        "（unknown，启动须 Cameron 单独批准）"))
    return checks


def _wal_sidecars(data_dir: Path) -> set[str]:
    """data/ 下现有 SQLite WAL sidecar 文件名（只列名不读内容）。"""
    try:
        if not data_dir.is_dir():
            return set()
        return {path.name for pattern in ("*.sqlite3-wal",
                                          "*.sqlite3-shm")
                for path in data_dir.glob(pattern)}
    except OSError:
        return set()


def collect_doctor(root: Path | None = None,
                   data_dir: Path | None = None) -> dict:
    """全检聚合。只读、离线、零成本；单项失败不拖垮整体。

    WAL sidecar 口径：自检前后各快照一次 data/ 的 -wal/-shm，
    新出现者如实报告（SQLite mode=ro 打开 WAL 库可能新建并
    遗留，也可能并发进程所致）；不删除，防并发丢数据。
    """
    root = Path(root) if root else ROOT
    data_dir = Path(data_dir) if data_dir else root / "data"
    sidecars_before = _wal_sidecars(data_dir)
    checks: list[dict] = []
    data_group_end = 0
    for index, collector in enumerate((
            lambda: _environment_checks(root),
            lambda: _config_checks(root),
            lambda: _data_checks(root, data_dir),
            lambda: _safety_gate_checks(root, data_dir))):
        try:
            checks += collector()
        except Exception as exc:  # 自检本身不崩溃
            checks.append(_check(
                "环境", "检查器异常", "warn",
                f"{type(exc).__name__}（该组检查未完成）",
                "把本报告留存并人工复查对应目录。"))
        if index == 2:
            data_group_end = len(checks)
    sidecars_after = _wal_sidecars(data_dir)
    new_sidecars = sorted(sidecars_after - sidecars_before)
    existing_sidecars = sorted(sidecars_before & sidecars_after)

    def _names(names: list[str]) -> str:
        shown = "、".join(names[:5])
        return shown + (f" 等 {len(names)} 个" if len(names) > 5
                        else "")

    if new_sidecars:
        sidecar_check = _check(
            "数据", "WAL sidecar（只读口径）", "warn",
            f"本次自检期间新出现 {_names(new_sidecars)}：SQLite "
            "以 mode=ro 打开 WAL 库可能新建并遗留 -wal/-shm"
            "（也可能并发进程所致）；doctor 不写库内容、"
            "不删除 sidecar",
            "不要手动删 -wal/-shm（可能含未 checkpoint 数据/并发"
            "在用）；停掉平台进程后由 SQLite 正常关闭/checkpoint "
            "处理，下次 doctor 复查。")
    else:
        sidecar_check = _check(
            "数据", "WAL sidecar（只读口径）", "ok",
            "本次自检未新建 -wal/-shm"
            + (f"；自检前已存在 {_names(existing_sidecars)}"
               "（未触碰）" if existing_sidecars else "")
            + "；doctor 不写库内容（mode=ro），SQLite 打开 WAL "
              "库仍可能新建 sidecar，出现时会如实报告")
    checks.insert(data_group_end, sidecar_check)
    counts = {status: sum(1 for c in checks if c["status"] == status)
              for status in ("ok", "warn", "fail")}
    verdict = ("fail" if counts["fail"]
               else "warn" if counts["warn"] else "ok")
    return {
        "version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "root": _clean(str(root), 2000),
        "data_dir": _clean(str(data_dir), 2000),
        "verdict": verdict,
        "counts": counts,
        "checks": checks,
        "readonly": True,
        "readonly_caveats": [
            "SQLite mode=ro 打开 WAL 库可能新建并遗留 "
            "-wal/-shm sidecar；doctor 检测报告、不删除",
        ],
        "wal_sidecars_new": [_clean(n, 200) for n in new_sidecars],
        "wal_sidecars_existing": [
            _clean(n, 200) for n in existing_sidecars],
    }


def format_doctor(report: dict) -> str:
    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    lines = [f"轩哥AI智能体平台 doctor 自检 v{report['version']}"
             f"（只读，WAL sidecar 例外见数据组）：结论 {report['verdict']}，"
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
