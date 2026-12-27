"""调度器真自动化准备：计划任务脚本生成 + tick 心跳 + 默认规则包。

安全边界（GPT 规矩）：
- 本模块**只生成** PowerShell 脚本文件到 data/，绝不直接执行、
  不直接安装 Windows 计划任务；Cameron 自己审阅并运行脚本后
  才生效，卸载脚本一并生成。脚本内容完全可审计：唯一动作是
  周期运行 ``py tools\\agent_scheduler.py tick --once``
  （规则评估 + 到期定时任务 + 一个队列任务，单步不常驻），
  不启动生产 Listener/SCM、不联网、不读凭据。
- tick 心跳落 data/agent_state.sqlite3 的 scheduler_heartbeats，
  供仪表盘/控制台/健康检查/自动化规则判断调度是否还活着；
  长时间未 tick 进告警中心（同一次停滞只报一次，确认后
  若仍停滞可再报）。从未 tick 过不告警（自动调度是可选的，
  未挂载不算故障）。
- 默认巡检规则包只在显式命令时添加，幂等：同名规则已存在
  一律跳过，绝不覆盖 Cameron 已调整的规则。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

TASK_NAME = "XuanggeAIPlatformSchedulerTick"
DEFAULT_INTERVAL_MINUTES = 5
MIN_INTERVAL_MINUTES, MAX_INTERVAL_MINUTES = 1, 24 * 60
DEFAULT_STALE_AFTER_SECONDS = 30 * 60
HEARTBEAT_KEEP = 500
INSTALL_SCRIPT_NAME = "install_scheduler_task.ps1"
UNINSTALL_SCRIPT_NAME = "uninstall_scheduler_task.ps1"
_HEARTBEAT_SOURCES = ("scheduler", "tick_all", "manual", "test")


def _aware(now: datetime | None) -> datetime:
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return moment


def _parse_stamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(
            str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _check_interval(interval_minutes: Any) -> int:
    if type(interval_minutes) is not int or not (
            MIN_INTERVAL_MINUTES <= interval_minutes
            <= MAX_INTERVAL_MINUTES):
        raise ValueError(
            f"interval_minutes 须为 {MIN_INTERVAL_MINUTES}.."
            f"{MAX_INTERVAL_MINUTES} 的整数")
    return interval_minutes


def _ps_quote(value: str) -> str:
    """PowerShell 单引号字符串转义（单引号翻倍）。"""
    return "'" + str(value).replace("'", "''") + "'"


# ------------------------------------------------------ 脚本生成
def render_install_script(root: str | Path | None = None, *,
                          interval_minutes: int
                          = DEFAULT_INTERVAL_MINUTES) -> str:
    """生成挂载脚本内容（纯文本，不执行）。

    脚本以当前用户身份注册计划任务（不需要管理员），每
    interval_minutes 分钟运行一次 tick --once；同名任务已存在
    时 -Force 覆盖为本脚本定义。内容固定模板 + 仅注入项目根
    路径与间隔，Cameron 运行前可逐行审阅。
    """
    interval = _check_interval(interval_minutes)
    root_path = Path(root) if root else ROOT
    # Absolute launcher path: bare 'py' resolves via search order
    # with the project root as working directory (planted py.exe
    # hijack). Prefer the running interpreter.
    launcher = sys.executable or shutil.which("py") or "py"
    script_path = root_path / "tools" / "agent_scheduler.py"
    return f"""# 轩哥AI智能体平台 · 调度器计划任务挂载脚本
# 由 py tools\\scheduler_setup.py scripts 生成，生成过程不执行任何系统变更。
# 作用：注册 Windows 计划任务 {TASK_NAME}，
#       每 {interval} 分钟运行一次单步调度 tick 后退出（不常驻）：
#         py tools\\agent_scheduler.py tick --once
#       tick 内容：自动化规则评估 + 到期定时只读巡检 + 一个队列任务，
#       全部走既有安全门（只读工具/审批门/审计），不启动生产
#       Listener/SCM、不联网、不读凭据。
# 权限：以当前用户身份注册（Interactive + Limited），不需要管理员。
# 卸载：运行同目录 {UNINSTALL_SCRIPT_NAME}。
# 审阅无误后，在 PowerShell 中运行本脚本即可生效：
#   powershell -ExecutionPolicy Bypass -File .\\{INSTALL_SCRIPT_NAME}
$ErrorActionPreference = 'Stop'

$TaskName = {_ps_quote(TASK_NAME)}
$ProjectRoot = {_ps_quote(str(root_path))}
$IntervalMinutes = {interval}

if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot 'tools\\agent_scheduler.py'))) {{
    throw "未找到 tools\\agent_scheduler.py，请确认项目根目录：$ProjectRoot"
}}

$Action = New-ScheduledTaskAction -Execute {_ps_quote(launcher)} `
    -Argument {_ps_quote('"' + str(script_path) + '" tick --once')} `
    -WorkingDirectory $ProjectRoot
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$Principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive -RunLevel Limited

$ExistingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -ne $ExistingTask -and $ExistingTask.Actions[0].Execute -ne {_ps_quote(launcher)}) {{
    throw "已存在同名计划任务但定义不同，拒绝静默覆盖，请先审阅/卸载：$TaskName"
}}
Register-ScheduledTask -TaskName $TaskName -Action $Action `
    -Trigger $Trigger -Settings $Settings -Principal $Principal `
    -Description '轩哥AI智能体平台单步调度 tick（规则+定时巡检+队列，不常驻）' `
    -Force | Out-Null

Write-Host "已注册计划任务 $TaskName：每 $IntervalMinutes 分钟 tick 一次。"
Get-ScheduledTask -TaskName $TaskName |
    Select-Object TaskName, State |
    Format-Table -AutoSize
Get-ScheduledTaskInfo -TaskName $TaskName |
    Select-Object LastRunTime, NextRunTime, LastTaskResult |
    Format-List
Write-Host '查看调度心跳：py tools\\scheduler_setup.py status'
Write-Host '卸载：运行同目录 uninstall_scheduler_task.ps1'
"""


def render_uninstall_script() -> str:
    """生成卸载脚本内容（纯文本，不执行）。"""
    return f"""# 轩哥AI智能体平台 · 调度器计划任务卸载脚本
# 由 py tools\\scheduler_setup.py scripts 生成。
# 作用：注销计划任务 {TASK_NAME}，停止周期 tick；
#       不删除任何平台数据/规则/任务定义。
# 运行：powershell -ExecutionPolicy Bypass -File .\\{UNINSTALL_SCRIPT_NAME}
$ErrorActionPreference = 'Stop'

$TaskName = {_ps_quote(TASK_NAME)}
$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -eq $Existing) {{
    Write-Host "计划任务 $TaskName 不存在，无需卸载。"
}} else {{
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "已注销计划任务 $TaskName，周期 tick 已停止。"
}}
"""


def write_scheduler_scripts(
        root: str | Path | None = None,
        data_dir: str | Path | None = None, *,
        interval_minutes: int = DEFAULT_INTERVAL_MINUTES) -> dict:
    """把安装/卸载脚本原子写入 data/，返回路径与 sha256。

    只写两个 .ps1 文本文件，不执行、不注册计划任务。
    utf-8-sig 编码保证 Windows PowerShell 正确识别中文注释。
    """
    interval = _check_interval(interval_minutes)
    root_path = Path(root) if root else ROOT
    data_path = Path(data_dir) if data_dir else root_path / "data"
    data_path.mkdir(parents=True, exist_ok=True)
    scripts = {
        INSTALL_SCRIPT_NAME: render_install_script(
            root_path, interval_minutes=interval),
        UNINSTALL_SCRIPT_NAME: render_uninstall_script(),
    }
    result: dict[str, Any] = {
        "task_name": TASK_NAME, "interval_minutes": interval,
        "executed": False, "scripts": {}}
    if data_path.is_symlink():
        raise ValueError("data_dir must not be a symlink/junction")
    for name, content in scripts.items():
        target = data_path / name
        if target.is_symlink():
            raise ValueError(f"{name} is a symlink; refusing to write")
        tmp = data_path / f".{name}.{uuid.uuid4().hex[:8]}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig",
                           newline="\r\n") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, target)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        result["scripts"][name] = {
            "path": str(target),
            "sha256": hashlib.sha256(
                target.read_bytes()).hexdigest(),
            "bytes": target.stat().st_size}
    return result


# ------------------------------------------------------ tick 心跳
def _ensure_heartbeat_table(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS scheduler_heartbeats (
            heartbeat_id TEXT PRIMARY KEY, at TEXT NOT NULL,
            source TEXT NOT NULL, status TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '')""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_scheduler_heartbeats_at "
        "ON scheduler_heartbeats(at DESC)")


def record_tick_heartbeat(db_path: str | Path, *,
                          source: str = "scheduler",
                          status: str = "ok", detail: str = "",
                          now: datetime | None = None) -> dict:
    """落一条 tick 心跳（保留最近 HEARTBEAT_KEEP 条）。"""
    if source not in _HEARTBEAT_SOURCES:
        raise ValueError(f"source 须为 {_HEARTBEAT_SOURCES} 之一")
    if status not in ("ok", "failed"):
        raise ValueError("status 须为 ok/failed")
    moment = _aware(now)
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    heartbeat_id = f"hb-{uuid.uuid4().hex[:12]}"
    with closing(sqlite3.connect(path, timeout=30,
                                 isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        _ensure_heartbeat_table(db)
        db.execute(
            "INSERT INTO scheduler_heartbeats VALUES (?,?,?,?,?)",
            (heartbeat_id, moment.isoformat(), source, status,
             str(detail)[:500]))
        db.execute(
            "DELETE FROM scheduler_heartbeats WHERE heartbeat_id NOT IN "
            "(SELECT heartbeat_id FROM scheduler_heartbeats "
            "ORDER BY at DESC, heartbeat_id DESC LIMIT ?)",
            (HEARTBEAT_KEEP,))
        db.commit()
    return {"heartbeat_id": heartbeat_id, "at": moment.isoformat(),
            "source": source, "status": status}


def safe_record_tick_heartbeat(db_path: str | Path, **kwargs) -> None:
    """心跳落表失败不拖垮 tick 主流程。"""
    try:
        record_tick_heartbeat(db_path, **kwargs)
    except Exception:
        pass


def collect_scheduler_health(
        data_dir: str | Path, *, now: datetime | None = None,
        stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
        expected_interval_seconds: int
        = DEFAULT_INTERVAL_MINUTES * 60) -> dict:
    """调度健康只读聚合：上次 tick/下次预计/是否停滞。

    缺失/损坏降级为 never，不建表不写库。从未 tick 时
    stale=False（自动调度可选，未挂载不算故障）。
    """
    if type(stale_after_seconds) is not int or not (
            60 <= stale_after_seconds <= 7 * 24 * 3600):
        raise ValueError("stale_after_seconds 须为 60..604800 的整数")
    if type(expected_interval_seconds) is not int or not (
            60 <= expected_interval_seconds <= 24 * 3600):
        raise ValueError(
            "expected_interval_seconds 须为 60..86400 的整数")
    moment = _aware(now)
    empty = {"available": False, "status": "never",
             "last_tick_at": None, "last_source": None,
             "last_status": None, "last_detail": "",
             "age_seconds": None, "next_expected_at": None,
             "stale": False, "stale_after_seconds": stale_after_seconds,
             "expected_interval_seconds": expected_interval_seconds,
             "heartbeat_count": 0}
    db_path = Path(data_dir) / "agent_state.sqlite3"
    if not db_path.is_file():
        if db_path.exists() or db_path.is_symlink():
            return empty | {"error": "NotRegularFile",
                            "status": "unavailable"}
        return empty
    try:
        with closing(sqlite3.connect(
                Path(db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True,
                timeout=2.0)) as db:
            db.row_factory = sqlite3.Row
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "scheduler_heartbeats" not in tables:
                return empty
            columns = {r[1] for r in db.execute(
                "PRAGMA table_info(scheduler_heartbeats)")}
            if not {"heartbeat_id", "at", "source", "status",
                    "detail"} <= columns:
                return empty | {"available": True, "status": "unknown",
                                "stale": True}
            rows = db.execute(
                "SELECT heartbeat_id, at, source, status, detail "
                "FROM scheduler_heartbeats LIMIT 500").fetchall()
            row = None
            best = None
            for candidate in rows:
                parsed = _parse_stamp(candidate["at"])
                if parsed is None or parsed > moment + timedelta(
                        minutes=5):
                    continue  # forged/garbage/future rows ignored
                if best is None or parsed > best:
                    best, row = parsed, candidate
            if row is None and rows:
                # Rows exist but none is a valid past heartbeat:
                # fail closed as stale, never mask an outage.
                count = len(rows)
                return empty | {"available": True, "status": "unknown",
                                "stale": True,
                                "heartbeat_count": count}
            count = db.execute(
                "SELECT COUNT(*) FROM scheduler_heartbeats"
            ).fetchone()[0]
    except (sqlite3.Error, IndexError, KeyError) as exc:
        # R9 A-M1：不可读明示 unavailable，不伪装 never/未挂载。
        return empty | {"error": type(exc).__name__,
                        "status": "unavailable"}
    if row is None:
        return empty | {"available": True}
    last = _parse_stamp(row["at"])
    if last is None:  # unreachable after filtering, fail closed
        return empty | {"available": True, "status": "unknown",
                        "stale": True, "heartbeat_count": count}
    age = max(0.0, (moment - last).total_seconds())
    stale = age > stale_after_seconds
    return {
        "available": True,
        "status": "stale" if stale else "ok",
        "last_tick_at": last.isoformat(),
        "last_source": row["source"] if row["source"] in _HEARTBEAT_SOURCES else "unknown",
        "last_status": row["status"] if row["status"] in ("ok", "failed") else "unknown",
        "last_detail": "".join(ch for ch in str(row["detail"] or "") if ord(ch) >= 32)[:500],
        "age_seconds": int(age),
        "next_expected_at": (
            last + timedelta(
                seconds=expected_interval_seconds)).isoformat(),
        "stale": stale,
        "stale_after_seconds": stale_after_seconds,
        "expected_interval_seconds": expected_interval_seconds,
        "heartbeat_count": count}


def check_scheduler_stale(
        data_dir: str | Path, *, now: datetime | None = None,
        stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS
        ) -> dict:
    """长时间未 tick 则进告警中心；同一次停滞只报一次。

    dedupe_key 带上次 tick 时刻：确认后若仍无新 tick，下次
    检查可再报；恢复 tick 后新停滞是新 key。未挂载（never）
    不告警。
    """
    moment = _aware(now)
    health = collect_scheduler_health(
        data_dir, now=moment, stale_after_seconds=stale_after_seconds)
    result = {"health": health, "alerted": False, "alert": None}
    if not health["stale"]:
        return result
    from .observability import AlertStore
    age_minutes = (health["age_seconds"] or 0) // 60
    alert = AlertStore(
        Path(data_dir) / "agent_state.sqlite3").raise_alert(
        source="scheduler", category="tick_stale",
        severity="warning",
        message=(f"调度器已 {age_minutes} 分钟未 tick"
                 f"（上次 {str(health['last_tick_at'])[:19]}，"
                 f"阈值 {stale_after_seconds // 60} 分钟）；"
                 "请检查 Windows 计划任务 "
                 f"{TASK_NAME} 是否还在运行"),
        dedupe_key=f"scheduler:tick_stale:{health['last_tick_at']}",
        now=moment)
    result["alerted"] = True
    result["alert"] = alert
    return result


def format_scheduler_health(health: dict) -> str:
    if health.get("status") == "never":
        return ("调度心跳：从未 tick（自动调度未挂载，可选）。"
                "生成挂载脚本：py tools\\scheduler_setup.py scripts，"
                "审阅后自己运行 data\\install_scheduler_task.ps1。")
    age = health.get("age_seconds")
    age_text = f"{age // 60} 分钟前" if isinstance(age, int) \
        else "未知"
    state = "⚠️ 已停滞" if health.get("stale") else "✅ 正常"
    return (f"调度心跳：{state} · 上次 tick "
            f"{str(health.get('last_tick_at') or '-')[:19]}"
            f"（{age_text}，来源 {health.get('last_source') or '-'}，"
            f"状态 {health.get('last_status') or '-'}）· "
            f"下次预计 {str(health.get('next_expected_at') or '-')[:19]}"
            f" · 心跳 {health.get('heartbeat_count', 0)} 条")


# ------------------------------------------------------ 默认规则包
DEFAULT_RULE_PACK = (
    {"name": "每日备份",
     "event_type": "schedule", "condition": {"daily_at": "03:00"},
     "action_type": "create_backup", "params": {"keep": 7},
     "cooldown_seconds": 3600, "daily_limit": 1},
    {"name": "健康告警巡检",
     "event_type": "alert_raised",
     "condition": {"severity": "critical"},
     "action_type": "enqueue_task",
     "params": {"payload": "查看项目结构",
                "title": "critical 告警自动巡检", "priority": 10},
     "cooldown_seconds": 3600, "daily_limit": 10},
    {"name": "队列空闲报告",
     "event_type": "queue_idle", "condition": {},
     "action_type": "generate_report",
     "params": {"output_path": "data/reports/queue_idle_report.md",
                "title": "轩哥AI智能体平台运行报告"},
     "cooldown_seconds": 3600, "daily_limit": 1},
)


def install_default_rule_pack(engine, *,
                              now: datetime | None = None) -> dict:
    """显式添加默认巡检规则包；幂等，同名已存在跳过不覆盖。"""
    added, skipped, mismatched = [], [], []
    for spec in DEFAULT_RULE_PACK:
        existing = engine.get_rule(spec["name"])
        if existing is not None:
            if (existing.event_type != spec["event_type"]
                    or existing.action_type != spec["action_type"]):
                mismatched.append(spec["name"])
            else:
                skipped.append(spec["name"])
            continue
        try:
            rule = engine.add_rule(
            spec["name"], spec["event_type"], spec["action_type"],
            condition=dict(spec["condition"]),
            params=dict(spec["params"]),
                cooldown_seconds=spec["cooldown_seconds"],
                daily_limit=spec["daily_limit"], now=now)
        except Exception:
            if engine.get_rule(spec["name"]) is not None:
                skipped.append(spec["name"])  # concurrent install race
                continue
            raise
        added.append({"name": rule.name, "rule_id": rule.rule_id})
    return {"added": added, "skipped": skipped,
            "mismatched": mismatched}
