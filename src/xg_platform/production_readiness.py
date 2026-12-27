"""生产就绪准备（v0.6）：上线清单 + 演练脚本生成 + UNKNOWN 处置 + 就绪聚合。

安全边界（GPT 规矩）：
- 本模块**不启动**生产 Listener/SCM、不安装/启动/停止任何服务、
  不发网络请求、不读凭据值。脚本只生成文本到 data/（同 scheduler
  挂载脚本口径），由 Cameron 审阅后在单独批准时自己运行。
- 生成的安装/回滚脚本默认 dry-run（只打印计划命令）；真正执行须
  Cameron 显式加 -Execute 并在交互终端输入确认短语，且生产入口
  文件不存在时脚本直接拒绝——当前生产入口尚未实现，脚本必然
  fail-closed，这正是预期口径，不等于已可上线。
- UNKNOWN（UNKNOWN_QUARANTINED）处置只做证据包结构校验与只读
  扫描：永不自动清除隔离、永不重放任务；清除须四类 OS 证据齐全
  + 审计记录 + 审计员签字，且由既有 Guardian ledger 的证据门
  执行，本模块不写 ledger。
- 就绪聚合如实报告 blockers（H2-D NOT TESTED 项 + Cameron 单独
  批准未下）：结论最多是 ready_for_approval，永不宣称可直接上线。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .windows_service_identity import (
    GUARDIAN_SERVICE_ACCOUNT, GUARDIAN_SERVICE_NAME,
    SERVICE_ACCOUNT, SERVICE_NAME)

ROOT = Path(__file__).resolve().parents[2]

# 生产入口（尚未实现）：安装脚本以它存在为硬前置，缺失即拒绝。
PRODUCTION_ENTRY_RELATIVE = "tools/production_service_entry.py"

REHEARSAL_SCRIPT_NAME = "production_rehearsal.ps1"
INSTALL_SCRIPT_NAME = "install_production_services.ps1"
ROLLBACK_SCRIPT_NAME = "rollback_production_services.ps1"
SCRIPT_NAMES = (REHEARSAL_SCRIPT_NAME, INSTALL_SCRIPT_NAME,
                ROLLBACK_SCRIPT_NAME)
SCRIPTS_MANIFEST_NAME = "production_scripts_manifest.json"

# H2-D 隔离验收 NOT TESTED 项（docs/H2D_ACCEPTANCE_R1.md）：上线前
# 必须逐项现场验收，离线测试通过不得替代。
H2D_NOT_TESTED = (
    ("scm_service_install_start_stop", "SCM 注册/启动/停止真实服务"),
    ("service_sid_in_process_token", "服务 SID 进入进程 token"),
    ("atomic_job_createprocess_membership",
     "生产 Worker 的 Job 原子成员关系"),
    ("tpm_nv_counter_write_increment", "TPM NV 计数器写入/递增"),
    ("system_restart_recovery", "系统重启后恢复对账"),
    ("production_listener_accept_worker",
     "生产 Listener 接受连接并拉起 Worker"),
    ("cross_session_pipe_access", "跨登录会话管道访问拒绝"),
)

_PHASES = ("preflight", "approval", "install", "verify", "rollback")
_GATES = ("blocking", "approval", "manual")
_RESOURCES = ("worker_terminated", "pipe_closed", "job_closed",
              "worker_handles_closed")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MAX_BUNDLE_BYTES = 256 * 1024
_MAX_SCAN_DATABASES = 50
# R5 M3：observed_value 枚举（Guardian ledger 要求 "CLOSED"，
# 证据包兼容既有 "confirmed"；其余值一律不构成关闭证据）。
_OBSERVED_VALUES = {
    kind: frozenset({"CLOSED", "confirmed"}) for kind in _RESOURCES}
_BUNDLE_KEYS = frozenset({
    "request_id", "recovery_generation", "decision", "evidence",
    "audit_record_id", "auditor_signoff"})
_EVIDENCE_KEYS = frozenset({
    "kind", "adapter_id", "observed_value", "nonce",
    "signature_hex", "observed_at"})
_EVIDENCE_MAX_AGE = timedelta(days=30)
_EVIDENCE_CLOCK_SKEW = timedelta(seconds=300)
# R5 低危：production_started 本模块未实测，如实标注 unknown；
# 字段保留 False 兼容既有消费者（doctor/测试），不得解读为
# 已核实生产未启动。
_PRODUCTION_STARTED_STATUS = "unknown_not_measured"


def _production_started_fields() -> dict:
    return {
        "production_started": False,
        "production_started_status": _PRODUCTION_STARTED_STATUS,
        "production_started_note":
            "本模块不启动也不实测生产 Listener/SCM 状态；"
            "production_started=False 仅为兼容字段，"
            "真实状态 unknown/未实测",
    }


def _is_link_or_junction(path: Path) -> bool:
    """Symlink / Windows junction / reparse point（R5 M7）。"""
    try:
        info = Path(path).lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _check_no_link_ancestors(path: Path, label: str) -> None:
    absolute = Path(path).absolute()
    for candidate in (absolute, *absolute.parents):
        if _is_link_or_junction(candidate):
            raise ValueError(
                f"{label}路径含链接/junction 祖先"
                f"（{candidate.name or candidate}），拒绝")


def _tighten_parent(parent: Path, label: str) -> None:
    if os.name != "posix":
        return
    try:
        info = parent.stat()
    except OSError as exc:
        raise ValueError(f"{label}目录不可访问") from exc
    if not info.st_mode & 0o077:
        return
    getuid = getattr(os, "getuid", None)
    resolved = parent.resolve()
    if getuid is None or info.st_uid != getuid() \
            or resolved == Path(parent.anchor) \
            or resolved == Path.cwd().resolve() \
            or resolved == Path.home().resolve():
        raise ValueError(f"{label}父目录权限过宽且无法收紧，拒绝")
    try:
        os.chmod(parent, 0o700)
    except OSError as exc:
        raise ValueError(f"{label}父目录权限过宽且无法收紧，拒绝") \
            from exc
    if parent.stat().st_mode & 0o077:
        raise ValueError(f"{label}父目录权限过宽，拒绝")


def _item(item_id: str, phase: str, title: str, gate: str,
          evidence: str, command: str = "",
          rollback: str = "") -> dict:
    return {"id": item_id, "phase": phase, "title": title,
            "gate": gate, "evidence": evidence, "command": command,
            "rollback": rollback, "auto_execute": False}


def build_launch_checklist() -> dict:
    """生产 Listener/SCM 上线清单（纯数据，不执行任何一项）。"""
    items = [
        _item("preflight-doctor", "preflight",
              "doctor 全检无 fail（warn 均为已知项并记录）", "blocking",
              "doctor 报告结论与逐项结果留存",
              "py tools\\doctor.py"),
        _item("preflight-acceptance", "preflight",
              "整合验收全 PASS + Windows 全量测试全绿", "blocking",
              "验收 PASS 数与测试数回填 README/CHANGELOG",
              "py tools\\acceptance.py"),
        _item("preflight-backup", "preflight",
              "发布前备份并 verify/drill 通过（签名密钥另行保管）",
              "blocking", "备份包路径、sha256 与演练结果",
              "py tools\\backup.py create"),
        _item("preflight-unknown-zero", "preflight",
              "UNKNOWN_QUARANTINED 存量为零（或逐项完成审计处置）",
              "blocking", "unknown-scan 输出；非零时按处置流程留痕",
              "py tools\\production_readiness.py unknown-scan"),
        _item("preflight-entry", "preflight",
              f"生产入口 {PRODUCTION_ENTRY_RELATIVE} 已实现并通过审计",
              "blocking",
              "入口代码审计结论（当前未实现，本项必然未满足）"),
        _item("approval-cameron", "approval",
              "Cameron 单独批准：生产 Listener/SCM 安装与启动",
              "approval",
              "批准原文留存（范围：服务名/启动方式/回滚窗口）；"
              "无批准不得进入 install 阶段"),
        _item("install-guardian", "install",
              f"安装 Guardian 服务 {GUARDIAN_SERVICE_NAME}"
              f"（{GUARDIAN_SERVICE_ACCOUNT}，手动启动）", "manual",
              "sc.exe qc 输出与服务 SID 核对记录",
              f"data\\{INSTALL_SCRIPT_NAME} -Execute（审阅后手动）",
              rollback=f"data\\{ROLLBACK_SCRIPT_NAME} -Execute"),
        _item("install-gateway", "install",
              f"安装 Gateway 服务 {SERVICE_NAME}"
              f"（{SERVICE_ACCOUNT}，手动启动）", "manual",
              "sc.exe qc 输出与服务 SID 核对记录",
              f"data\\{INSTALL_SCRIPT_NAME} -Execute（审阅后手动）",
              rollback=f"data\\{ROLLBACK_SCRIPT_NAME} -Execute"),
        _item("install-no-autostart", "install",
              "两服务保持手动启动，首启由 Cameron 现场手动启动",
              "manual", "sc.exe qc 的 START_TYPE 为 DEMAND_START",
              rollback="sc.exe config <服务> start= demand"),
    ]
    for check_id, title in H2D_NOT_TESTED:
        items.append(_item(
            f"verify-h2d-{check_id}", "verify",
            f"H2-D 现场验收：{title}（{check_id}）", "blocking",
            "现场证据 JSON（PASS/FAIL/NOT TESTED）；FAIL 保留现场，"
            "不得以离线测试替代",
            "py tools\\h2d_acceptance.py"))
    items += [
        _item("verify-unknown-rehearsal", "verify",
              "UNKNOWN 处置演练：隔离→证据包校验→审计签字全流程",
              "blocking", "演练记录与证据包校验输出",
              "py tools\\production_readiness.py unknown-validate "
              "--file <证据包.json>"),
        _item("verify-health", "verify",
              "上线后健康分/审计链/告警中心复查", "manual",
              "health 与 verify-chains 输出",
              "py tools\\health.py"),
        _item("rollback-services", "rollback",
              "回滚：停止并删除两服务（不删平台数据）", "manual",
              "Get-Service 确认两服务不存在",
              f"data\\{ROLLBACK_SCRIPT_NAME} -Execute（审阅后手动）"),
        _item("rollback-data", "rollback",
              "回滚：必要时从上线前备份恢复（预览+确认码）", "manual",
              "恢复预览清单与确认记录",
              "py tools\\backup.py restore <备份包>"),
        _item("rollback-unknown", "rollback",
              "回滚后 UNKNOWN 复查：隔离项不得自动清除/重放",
              "blocking", "unknown-scan 输出与审计处置记录",
              "py tools\\production_readiness.py unknown-scan"),
    ]
    checklist = {
        "version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "services": [
            {"name": GUARDIAN_SERVICE_NAME,
             "account": GUARDIAN_SERVICE_ACCOUNT},
            {"name": SERVICE_NAME, "account": SERVICE_ACCOUNT},
        ],
        "production_entry": PRODUCTION_ENTRY_RELATIVE,
        "production_entry_present":
            _production_entry_status(ROOT)["present"],
        "production_entry_status":
            _production_entry_status(ROOT)["status"],
        "approval_required": True,
        **_production_started_fields(),
        "phases": list(_PHASES),
        "items": items,
    }
    checklist["validation"] = validate_checklist(checklist)
    return checklist


def validate_checklist(checklist: dict) -> dict:
    """清单结构校验：批准门在安装前、回滚齐全、永不自动执行。"""
    problems: list[str] = []
    items = checklist.get("items")
    if not isinstance(items, list) or not items:
        return {"ok": False, "problems": ["清单 items 为空或非列表"]}
    ids = [i.get("id") for i in items if isinstance(i, dict)]
    if len(ids) != len(items) or len(set(ids)) != len(ids):
        problems.append("清单 item id 缺失或重复")
    phase_index = {phase: n for n, phase in enumerate(_PHASES)}
    last = -1
    approval_at = install_at = None
    for n, item in enumerate(items):
        if not isinstance(item, dict):
            problems.append(f"第 {n} 项非对象")
            continue
        phase, gate = item.get("phase"), item.get("gate")
        if phase not in phase_index:
            problems.append(f"{item.get('id')} 阶段非法：{phase}")
            continue
        if phase_index[phase] < last:
            problems.append(f"{item.get('id')} 阶段顺序倒退")
        last = max(last, phase_index[phase])
        if gate not in _GATES:
            problems.append(f"{item.get('id')} 门类型非法：{gate}")
        if item.get("auto_execute") is not False:
            problems.append(f"{item.get('id')} auto_execute 必须为 False")
        if not str(item.get("evidence") or "").strip():
            problems.append(f"{item.get('id')} 缺证据要求")
        if phase == "approval" and gate == "approval" \
                and approval_at is None:
            approval_at = n
        if phase == "install":
            if install_at is None:
                install_at = n
            if not str(item.get("rollback") or "").strip():
                problems.append(f"{item.get('id')} 安装项缺回滚说明")
    if approval_at is None:
        problems.append("缺 Cameron 单独批准门（approval 阶段）")
    elif install_at is not None and approval_at > install_at:
        problems.append("批准门必须在安装项之前")
    if not any(i.get("phase") == "rollback" for i in items
               if isinstance(i, dict)):
        problems.append("缺 rollback 阶段")
    present = {i.get("id") for i in items if isinstance(i, dict)}
    for check_id, _title in H2D_NOT_TESTED:
        if f"verify-h2d-{check_id}" not in present:
            problems.append(f"缺 H2-D NOT TESTED 项 {check_id}")
    if checklist.get("approval_required") is not True:
        problems.append("approval_required 必须为 True")
    if checklist.get("production_started") is not False:
        problems.append("production_started 必须为 False（兼容字段）")
    status = checklist.get("production_started_status")
    if status is not None and status != _PRODUCTION_STARTED_STATUS:
        problems.append(
            "production_started_status 须为 unknown_not_measured"
            "（本模块未实测生产状态）")
    return {"ok": not problems, "problems": problems}


# ---------------------------------------------------------- 脚本生成
def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def render_rehearsal_script(root: str | Path | None = None) -> str:
    """演练脚本（只读）：查服务状态 + doctor，不改任何系统状态。"""
    root_path = Path(root) if root else ROOT
    return f"""# 轩哥AI智能体平台 · 生产上线演练脚本（只读）
# 由 py tools\\production_readiness.py scripts 生成，生成与运行均不
# 安装/启动/停止任何服务，不修改系统状态。
# 作用：打印两生产服务的当前状态（应为不存在）并运行 doctor 自检，
#       供 Cameron 在批准前审阅现状。
$ErrorActionPreference = 'Stop'
$ProjectRoot = {_ps_quote(str(root_path))}
$PythonExe = {_ps_quote(sys.executable)}
foreach ($Name in @({_ps_quote(GUARDIAN_SERVICE_NAME)}, {_ps_quote(SERVICE_NAME)})) {{
    $Svc = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if ($null -eq $Svc) {{ Write-Host "服务 $Name：未安装（预期）" }}
    else {{ Write-Host "服务 $Name：已存在，状态 $($Svc.Status)，启动类型 $($Svc.StartType)" }}
}}
Write-Host '--- doctor 自检（只读）---'
& $PythonExe (Join-Path $ProjectRoot 'tools\\doctor.py')
Write-Host '--- 就绪聚合（只读）---'
& $PythonExe (Join-Path $ProjectRoot 'tools\\production_readiness.py') readiness
Write-Host '演练结束：未做任何系统变更。生产安装须 Cameron 单独批准。'
"""


def render_install_script(root: str | Path | None = None) -> str:
    """安装脚本模板：默认 dry-run；执行须 -Execute + 输入确认短语。

    生产入口不存在时直接拒绝（当前必然拒绝，属预期 fail-closed）。
    只安装、手动启动，不自动启动服务。
    """
    root_path = Path(root) if root else ROOT
    entry = root_path / PRODUCTION_ENTRY_RELATIVE
    return f"""# 轩哥AI智能体平台 · 生产服务安装脚本（模板，默认 dry-run）
# 由 py tools\\production_readiness.py scripts 生成，生成过程不执行。
# 铁律：无 Cameron 单独批准不得运行 -Execute；默认只打印计划命令。
# 真正执行：powershell -ExecutionPolicy Bypass -File .\\{INSTALL_SCRIPT_NAME} -Execute
# 并在交互终端输入确认短语。仅安装（手动启动），不自动启动服务；
# 首启由 Cameron 现场手动进行。回滚见 {ROLLBACK_SCRIPT_NAME}。
param([switch]$Execute)
$ErrorActionPreference = 'Stop'
$ProjectRoot = {_ps_quote(str(root_path))}
$PythonExe = {_ps_quote(sys.executable)}
$Entry = {_ps_quote(str(entry))}
$Services = @(
    @{{ Name = {_ps_quote(GUARDIAN_SERVICE_NAME)}; Account = {_ps_quote(GUARDIAN_SERVICE_ACCOUNT)} }},
    @{{ Name = {_ps_quote(SERVICE_NAME)}; Account = {_ps_quote(SERVICE_ACCOUNT)} }}
)
foreach ($Svc in $Services) {{
    $BinPath = '"' + $PythonExe + '" "' + $Entry + '" --service ' + $Svc.Name
    Write-Host "计划：sc.exe create $($Svc.Name) binPath= $BinPath obj= $($Svc.Account) start= demand"
}}
if (-not $Execute) {{
    Write-Host 'dry-run：未做任何系统变更。批准后加 -Execute 并输入确认短语。'
    exit 0
}}
if (-not (Test-Path -LiteralPath $Entry)) {{
    throw "生产入口不存在：$Entry（尚未实现，拒绝安装）"
}}
$Identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$Principal = [Security.Principal.WindowsPrincipal]$Identity
if (-not $Principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {{
    throw '需要管理员 PowerShell'
}}
$Typed = Read-Host '输入 INSTALL PRODUCTION 确认已获 Cameron 单独批准'
if ($Typed -cne 'INSTALL PRODUCTION') {{ throw '确认短语不符，已取消，未做变更' }}
foreach ($Svc in $Services) {{
    if (Get-Service -Name $Svc.Name -ErrorAction SilentlyContinue) {{
        throw "服务 $($Svc.Name) 已存在，拒绝覆盖；先人工核查或回滚"
    }}
}}
foreach ($Svc in $Services) {{
    $BinPath = '"' + $PythonExe + '" "' + $Entry + '" --service ' + $Svc.Name
    & sc.exe create $Svc.Name binPath= $BinPath obj= $Svc.Account start= demand
    if ($LASTEXITCODE -ne 0) {{ throw "创建服务 $($Svc.Name) 失败（sc.exe $LASTEXITCODE），用回滚脚本清理" }}
    Write-Host "已安装 $($Svc.Name)（手动启动，未启动）"
}}
Write-Host '安装完成。首启前逐项过上线清单 verify 阶段，手动启动由 Cameron 现场进行。'
"""


def render_rollback_script(root: str | Path | None = None) -> str:
    """回滚脚本模板：默认 dry-run；执行须 -Execute + 输入确认短语。

    只停止并删除两生产服务，不删除任何平台数据/备份/审计记录。
    """
    return f"""# 轩哥AI智能体平台 · 生产服务回滚脚本（模板，默认 dry-run）
# 由 py tools\\production_readiness.py scripts 生成，生成过程不执行。
# 作用：停止并删除 {GUARDIAN_SERVICE_NAME} / {SERVICE_NAME} 两服务；
#       不删除平台数据、备份与审计记录。默认只打印计划命令。
# 真正执行：powershell -ExecutionPolicy Bypass -File .\\{ROLLBACK_SCRIPT_NAME} -Execute
# 并在交互终端输入确认短语。
param([switch]$Execute)
$ErrorActionPreference = 'Stop'
$Names = @({_ps_quote(GUARDIAN_SERVICE_NAME)}, {_ps_quote(SERVICE_NAME)})
foreach ($Name in $Names) {{
    Write-Host "计划：sc.exe stop $Name（如运行中）；sc.exe delete $Name"
}}
if (-not $Execute) {{
    Write-Host 'dry-run：未做任何系统变更。'
    exit 0
}}
$Identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$Principal = [Security.Principal.WindowsPrincipal]$Identity
if (-not $Principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {{
    throw '需要管理员 PowerShell'
}}
$Typed = Read-Host '输入 ROLLBACK PRODUCTION 确认回滚两生产服务'
if ($Typed -cne 'ROLLBACK PRODUCTION') {{ throw '确认短语不符，已取消，未做变更' }}
foreach ($Name in $Names) {{
    $Svc = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if ($null -eq $Svc) {{ Write-Host "服务 $Name 不存在，跳过"; continue }}
    if ($Svc.Status -ne 'Stopped') {{
        & sc.exe stop $Name | Out-Null
        $Svc.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30))
    }}
    & sc.exe delete $Name
    if ($LASTEXITCODE -ne 0) {{ throw "删除服务 $Name 失败（sc.exe $LASTEXITCODE）" }}
    Write-Host "已删除服务 $Name"
}}
Write-Host '回滚完成：服务已删除，平台数据未动。复查 UNKNOWN 存量与审计链。'
"""


_SCRIPT_MARKERS = {
    REHEARSAL_SCRIPT_NAME: ("Get-Service", "doctor"),
    INSTALL_SCRIPT_NAME: ("sc.exe create", "INSTALL PRODUCTION"),
    ROLLBACK_SCRIPT_NAME: ("sc.exe delete", "ROLLBACK PRODUCTION"),
}


def _read_bounded(path: Path, max_bytes: int) -> bytes:
    """fd 限长读，拒链接/junction 祖先（R5 低危/M7）。"""
    _check_no_link_ancestors(path, "文件")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("不是普通文件")
        if info.st_size > max_bytes:
            raise ValueError("文件过大")
        chunks, remaining = [], max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise ValueError("文件过大")
    return raw


def _script_content_ok(path: Path, name: str) -> bool:
    """脚本存在性须内容校验：空文件/无关内容不算（R5 低危）。"""
    try:
        if _is_link_or_junction(path) or not path.is_file():
            return False
        raw = _read_bounded(path, 1024 * 1024)
    except (OSError, ValueError):
        return False
    if not raw.strip():
        return False
    text = raw.decode("utf-8-sig", errors="replace")
    return all(marker in text
               for marker in _SCRIPT_MARKERS.get(name, ()))


def _production_entry_status(root_path: Path) -> dict:
    """生产入口内容校验：空文件/非 Python 不算已实现。"""
    entry = root_path / PRODUCTION_ENTRY_RELATIVE
    if _is_link_or_junction(entry):
        return {"present": False, "status": "link_rejected"}
    if not entry.is_file():
        return {"present": False, "status": "missing"}
    try:
        raw = _read_bounded(entry, 1024 * 1024)
    except (OSError, ValueError):
        return {"present": False, "status": "unreadable_or_too_large"}
    if not raw.strip():
        return {"present": False, "status": "empty"}
    try:
        compile(raw.decode("utf-8"), str(entry), "exec")
    except (SyntaxError, UnicodeError, ValueError):
        return {"present": False, "status": "invalid_python"}
    return {"present": True, "status": "present_content_checked"}


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    tmp = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _check_no_link_ancestors(target, "脚本")
        os.replace(tmp, target)
    except BaseException:
        try:
            if tmp.exists() and not _is_link_or_junction(tmp):
                tmp.unlink()
        except OSError:
            pass
        raise


def write_production_scripts(
        root: str | Path | None = None,
        data_dir: str | Path | None = None) -> dict:
    """把演练/安装/回滚脚本写入 data/，返回路径与全量 sha256。

    R5 M8：先全校验全部目标（含 manifest，symlink/junction
    祖先拒绝、既有目录目标拒绝）再统一落盘，任一目标不合
    法时零写入；同时写 data/production_scripts_manifest.json
    记录哈希供 scripts --verify 比对。只写文本，不执行。
    utf-8-sig 保证 PowerShell 识别中文注释。
    """
    root_path = Path(root) if root else ROOT
    data_path = Path(data_dir) if data_dir else root_path / "data"
    scripts = {
        REHEARSAL_SCRIPT_NAME: render_rehearsal_script(root_path),
        INSTALL_SCRIPT_NAME: render_install_script(root_path),
        ROLLBACK_SCRIPT_NAME: render_rollback_script(root_path),
    }
    targets = {name: data_path / name for name in scripts}
    manifest_path = data_path / SCRIPTS_MANIFEST_NAME
    # ---- 先全校验（零写入阶段）----
    _check_no_link_ancestors(data_path, "data_dir")
    for name, target in {**targets,
                         SCRIPTS_MANIFEST_NAME: manifest_path}.items():
        _check_no_link_ancestors(target, name)
        if target.exists() and not target.is_file():
            raise ValueError(f"{name} 已存在且不是普通文件，拒绝")
    # ---- 建目录并收紧权限 ----
    missing = []
    cursor = data_path.absolute()
    while not cursor.exists():
        missing.append(cursor)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        if _is_link_or_junction(directory):
            raise ValueError("data_dir 是链接/junction，拒绝")
        if os.name == "posix":
            os.chmod(directory, 0o700)
    _check_no_link_ancestors(data_path, "data_dir")
    _tighten_parent(data_path, "data_dir")
    # ---- 统一落盘：先写全部临时文件，再逐一 replace ----
    encoded = {name: b"\xef\xbb\xbf" + content.replace(
        "\n", "\r\n").encode("utf-8")
        for name, content in scripts.items()}
    tmps: dict[str, Path] = {}
    try:
        for name, data in encoded.items():
            tmp = data_path / f".{name}.{uuid.uuid4().hex}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            tmps[name] = tmp
        for name, tmp in tmps.items():
            _check_no_link_ancestors(targets[name], name)
            os.replace(tmp, targets[name])
        tmps.clear()
    finally:
        for tmp in tmps.values():
            try:
                if tmp.exists() and not _is_link_or_junction(tmp):
                    tmp.unlink()
            except OSError:
                pass
    result: dict[str, Any] = {
        "executed": False, "approval_required": True,
        **_production_started_fields(), "scripts": {}}
    for name in scripts:
        raw = targets[name].read_bytes()
        result["scripts"][name] = {
            "path": str(targets[name]),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw)}
    manifest = {
        "schema_version": 1, "kind": "production_scripts_manifest",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "python_executable": sys.executable,
        "scripts": {name: {"sha256": info["sha256"],
                           "bytes": info["bytes"]}
                    for name, info in result["scripts"].items()},
    }
    manifest_raw = json.dumps(
        manifest, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(manifest_path, manifest_raw)
    result["manifest"] = {
        "path": str(manifest_path),
        "sha256": hashlib.sha256(manifest_raw).hexdigest()}
    return result


def verify_production_scripts(
        root: str | Path | None = None,
        data_dir: str | Path | None = None) -> dict:
    """比对脚本与 manifest 哈希（R5 M8 scripts --verify）。"""
    root_path = Path(root) if root else ROOT
    data_path = Path(data_dir) if data_dir else root_path / "data"
    manifest_path = data_path / SCRIPTS_MANIFEST_NAME
    problems: list[str] = []
    manifest: dict = {}
    try:
        raw = _read_bounded(manifest_path, 256 * 1024)
    except (OSError, ValueError) as exc:
        problems.append(f"manifest 不可读：{exc}")
        raw = b""
    if raw:
        def _no_dupes(pairs: list) -> dict:
            obj: dict = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("manifest 含重复字段")
                obj[key] = value
            return obj
        try:
            parsed = json.loads(raw.decode("utf-8"),
                                object_pairs_hook=_no_dupes)
            if not isinstance(parsed, dict) \
                    or parsed.get("kind") \
                    != "production_scripts_manifest" \
                    or not isinstance(parsed.get("scripts"), dict):
                problems.append("manifest 格式不合法")
            else:
                manifest = parsed
        except (UnicodeError, ValueError, RecursionError) as exc:
            problems.append(f"manifest 不可读/损坏：{exc}")
    expected = manifest.get("scripts") or {}
    scripts: dict[str, Any] = {}
    for name in SCRIPT_NAMES:
        target = data_path / name
        entry = expected.get(name) if isinstance(expected, dict) \
            else None
        expected_hash = entry.get("sha256") \
            if isinstance(entry, dict) else None
        actual_hash = None
        if _is_link_or_junction(target):
            problems.append(f"{name} 是链接/junction")
        elif not target.is_file():
            problems.append(f"{name} 缺失")
        else:
            try:
                actual_hash = hashlib.sha256(
                    _read_bounded(target, 1024 * 1024)).hexdigest()
            except (OSError, ValueError) as exc:
                problems.append(f"{name} 不可读：{exc}")
            if not _script_content_ok(target, name):
                problems.append(f"{name} 内容校验未通过（空/无关）")
        match = actual_hash is not None \
            and expected_hash is not None \
            and actual_hash == expected_hash
        if expected_hash is None:
            problems.append(f"{name} 在 manifest 中无哈希记录")
        elif actual_hash is not None and not match:
            problems.append(f"{name} sha256 与 manifest 不一致"
                            "（疑似被改）")
        scripts[name] = {"path": str(target), "sha256": actual_hash,
                         "expected_sha256": expected_hash,
                         "match": match}
    return {"ok": not problems, "problems": problems,
            "manifest": str(manifest_path), "scripts": scripts,
            "executed": False, **_production_started_fields()}


# ------------------------------------------------- UNKNOWN 处置骨架
def _parse_stamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def validate_unknown_evidence(bundle: Any, *,
                              now: datetime | None = None) -> dict:
    """校验 UNKNOWN 处置证据包（纯结构校验，不写 ledger、不清除隔离）。

    R5 M3：未知字段拒绝（bundle+evidence）、observed_value
    枚举校验、observed_at 新鲜度（不早于 now-30 天、不晚于
    now+300s）。结果以 structure_ok 标注结构结论，
    clearance_decision 恒 keep_quarantined——结构校验通过
    不构成清除依据；decision 字段仅为兼容既有消费者保留
    请求回显语义，不得解读为清除通过。签名真伪由 Guardian
    ledger 证据门核验，本校验不替代它。
    """
    problems: list[str] = []
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if not isinstance(bundle, dict):
        return {"ok": False, "structure_ok": False,
                "decision": "keep_quarantined",
                "clearance_decision": "keep_quarantined",
                "decision_is_clearance": False,
                "auto_clear": False,
                "problems": ["证据包必须是 JSON 对象"],
                "note": "结构校验不构成清除依据，保持隔离。"}
    unknown_bundle = sorted(str(k) for k in bundle
                            if k not in _BUNDLE_KEYS)
    if unknown_bundle:
        problems.append("证据包含未知字段：" + "、".join(unknown_bundle))
    request_id = bundle.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip() \
            or len(request_id) > 200:
        problems.append("request_id 缺失或非法")
    generation = bundle.get("recovery_generation")
    if type(generation) is not int or generation < 0:
        problems.append("recovery_generation 须为非负整数")
    decision = bundle.get("decision")
    if decision not in ("resources_closed", "keep_quarantined"):
        problems.append("decision 须为 resources_closed 或 "
                        "keep_quarantined")
        decision = "keep_quarantined"
    evidence = bundle.get("evidence")
    seen: dict[str, dict] = {}
    if not isinstance(evidence, list):
        problems.append("evidence 须为列表")
        evidence = []
    elif len(evidence) > 32:
        problems.append("evidence 数量超限")
        evidence = evidence[:32]
    nonces: set[tuple[str, str]] = set()
    for n, entry in enumerate(evidence):
        if not isinstance(entry, dict):
            problems.append(f"evidence[{n}] 非对象")
            continue
        unknown_entry = sorted(str(k) for k in entry
                               if k not in _EVIDENCE_KEYS)
        if unknown_entry:
            problems.append(f"evidence[{n}] 含未知字段："
                            + "、".join(unknown_entry))
        kind = entry.get("kind")
        if kind not in _RESOURCES:
            problems.append(f"evidence[{n}] kind 非法：{kind}")
            continue
        if kind in seen:
            problems.append(f"evidence kind 重复：{kind}")
        seen[kind] = entry
        for field in ("adapter_id", "nonce"):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip() \
                    or len(value) > 500:
                problems.append(f"{kind}.{field} 缺失或非法")
        observed_value = entry.get("observed_value")
        if observed_value not in _OBSERVED_VALUES[kind]:
            problems.append(
                f"{kind}.observed_value 非法：{observed_value!r}"
                "（须为 CLOSED/confirmed，不构成关闭证据）")
        signature = entry.get("signature_hex")
        if not isinstance(signature, str) \
                or not _HEX64.fullmatch(signature):
            problems.append(f"{kind}.signature_hex 须为 64 位小写 hex")
        observed_at = _parse_stamp(entry.get("observed_at"))
        if observed_at is None:
            problems.append(f"{kind}.observed_at 须为带时区 ISO 时间")
        elif observed_at > moment + _EVIDENCE_CLOCK_SKEW:
            problems.append(f"{kind}.observed_at 在未来（时钟/伪造嫌疑）")
        elif observed_at < moment - _EVIDENCE_MAX_AGE:
            problems.append(
                f"{kind}.observed_at 过旧（早于 30 天，新鲜度不足）")
        key = (str(entry.get("adapter_id")), str(entry.get("nonce")))
        if key in nonces:
            problems.append(f"{kind} nonce 与其他证据重复（重放嫌疑）")
        nonces.add(key)
    missing = [kind for kind in _RESOURCES if kind not in seen]
    if decision == "resources_closed":
        if missing:
            problems.append("请求清除隔离须四类证据齐全，缺："
                            + "、".join(missing))
        for field, label in (("audit_record_id", "审计记录 id"),
                             ("auditor_signoff", "审计员签字")):
            value = bundle.get(field)
            if not isinstance(value, str) or not value.strip() \
                    or len(value) > 500:
                problems.append(f"请求清除隔离须{label}（{field}）")
    ok = not problems
    return {
        "ok": ok,
        "structure_ok": ok,
        "request_id": request_id if isinstance(request_id, str) else None,
        # 兼容字段：仅回显结构校验下的请求决定，不是清除结论。
        "decision": decision if ok else "keep_quarantined",
        "clearance_decision": "keep_quarantined",
        "decision_is_clearance": False,
        "requested_decision": bundle.get("decision"),
        "evidence_kinds": sorted(seen),
        "missing_kinds": missing,
        "auto_clear": False,
        "problems": problems,
        "note": "结构校验通过不构成清除依据：签名核验与状态迁移由 "
                "Guardian ledger 证据门执行；保持隔离，"
                "永不自动清除、永不重放。",
    }


def load_unknown_bundle(path: str | Path) -> dict:
    """fd 限长读取证据包 JSON（≤256KB）。

    拒绝符号链接/junction 祖先、重复键；深嵌套 RecursionError
    转 ValueError（R5 低危）。
    """
    target = Path(path)
    if _is_link_or_junction(target) or not target.is_file():
        raise ValueError("证据包文件不存在或是符号链接")
    try:
        raw = _read_bounded(target, _MAX_BUNDLE_BYTES)
    except OSError as exc:
        raise ValueError("证据包文件不可读") from exc

    def _no_dupes(pairs: list) -> dict:
        obj: dict = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("证据包含重复字段")
            obj[key] = value
        return obj

    try:
        data = json.loads(raw.decode("utf-8"),
                          object_pairs_hook=_no_dupes)
    except ValueError:
        raise
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("证据包不可读或损坏") from exc
    if not isinstance(data, dict):
        raise ValueError("证据包必须是 JSON 对象")
    return data


def scan_unknown_requests(data_dir: str | Path | None = None) -> dict:
    """只读扫描 data/ 下 Guardian ledger 的 UNKNOWN 存量（不建库）。

    R5 M4 fail-closed：ledger 打开错误、扫描截断（>50）、
    围栏值非预期、symlink DB、guardian_requests/meta 为 VIEW
    一律记 blockers（collect 聚合为硬 blocker），不再静默
    当作零存量。嵌套目录扫描一层（data/*/*.sqlite3）。
    围栏真值集 "1"/1/true，假值集 "0"/0/false。
    """
    data_path = Path(data_dir) if data_dir else ROOT / "data"
    result: dict[str, Any] = {
        "data_dir": str(data_path), "ledgers": [],
        "unknown_quarantined": 0, "non_closed": 0,
        "quarantine_fenced": False, "readonly": True,
        "blockers": [], "truncated": False,
        "databases_found": 0, "databases_scanned": 0}
    if _is_link_or_junction(data_path):
        result["blockers"].append(
            "data_dir 是符号链接/junction，拒绝扫描")
        return result
    if not data_path.is_dir():
        return result
    try:
        candidates: list[Path] = sorted(data_path.glob("*.sqlite3"))
        children = sorted(data_path.iterdir())
    except OSError:
        result["blockers"].append(
            "data_dir 不可读，UNKNOWN 存量未知")
        return result
    for child in children:
        if child.is_dir():
            if _is_link_or_junction(child):
                if any(child.glob("*.sqlite3")):
                    result["blockers"].append(
                        f"嵌套目录 {child.name} 是链接/junction，"
                        "其中 ledger 未扫描")
                continue
            candidates.extend(sorted(child.glob("*.sqlite3")))
    candidates = sorted(set(candidates),
                        key=lambda item: str(item.relative_to(
                            data_path)))
    result["databases_found"] = len(candidates)
    if len(candidates) > _MAX_SCAN_DATABASES:
        result["truncated"] = True
        result["blockers"].append(
            f"ledger 扫描截断：发现 {len(candidates)} 个数据库，"
            f"仅扫描前 {_MAX_SCAN_DATABASES} 个，存量可能低估")
        candidates = candidates[:_MAX_SCAN_DATABASES]
    for path in candidates:
        rel = str(path.relative_to(data_path))
        result["databases_scanned"] += 1
        if _is_link_or_junction(path):
            result["ledgers"].append({
                "file": rel, "error": "符号链接/junction，拒绝打开",
                "symlink": True})
            result["blockers"].append(
                f"{rel} 是符号链接/junction，UNKNOWN 存量未知")
            continue
        try:
            uri = path.absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                objects = {row[0]: row[1] for row in db.execute(
                    "SELECT name, type FROM sqlite_master "
                    "WHERE type IN ('table', 'view')")}
                if "guardian_requests" not in objects:
                    continue
                is_view = objects["guardian_requests"] == "view" \
                    or objects.get("guardian_meta") == "view"
                rows = db.execute(
                    "SELECT state, COUNT(*) FROM guardian_requests "
                    "GROUP BY state").fetchall()
                fenced = False
                fenced_unexpected = False
                if "guardian_meta" in objects:
                    values = [row[0] for row in db.execute(
                        "SELECT value FROM guardian_meta "
                        "WHERE key='quarantine_fenced'")]
                    if len(values) > 1:
                        fenced_unexpected = True
                        fenced = True
                    elif values:
                        value = values[0]
                        if value == "1" or type(value) is int \
                                and value == 1 or value is True:
                            fenced = True
                        elif value == "0" or type(value) is int \
                                and value == 0 or value is False:
                            fenced = False
                        else:
                            fenced_unexpected = True
                            fenced = True  # 非预期值 fail-closed
                else:
                    fenced_unexpected = True
            counts = {str(state): int(count) for state, count in rows}
            unknown = counts.get("UNKNOWN_QUARANTINED", 0)
            non_closed = sum(count for state, count in counts.items()
                             if state != "CLOSED")
            entry: dict[str, Any] = {
                "file": rel, "states": counts,
                "unknown_quarantined": unknown,
                "non_closed": non_closed,
                "quarantine_fenced": fenced}
            if is_view:
                entry["view"] = True
                result["blockers"].append(
                    f"{rel} guardian 表为 VIEW，计数可能被视图"
                    "过滤/伪造，须人工核查")
            if fenced_unexpected:
                entry["fenced_value_unexpected"] = True
                result["blockers"].append(
                    f"{rel} 围栏值非预期或 guardian_meta 缺失，"
                    "围栏状态按锁存 fail-closed")
            result["ledgers"].append(entry)
            result["unknown_quarantined"] += unknown
            result["non_closed"] += non_closed
            result["quarantine_fenced"] = \
                result["quarantine_fenced"] or fenced
        except sqlite3.Error:
            result["ledgers"].append(
                {"file": rel, "error": "只读打开失败"})
            result["blockers"].append(
                f"{rel} 只读打开失败，UNKNOWN 存量未知")
    return result


# -------------------------------------------------------- 就绪聚合
def production_readiness_summary(
        root: str | Path | None = None,
        data_dir: str | Path | None = None) -> dict:
    """轻量只读摘要（供 doctor 安全门）：清单校验 + UNKNOWN 存量。

    不调用 doctor（避免递归），不生成脚本、不写任何文件。
    """
    root_path = Path(root) if root else ROOT
    data_path = Path(data_dir) if data_dir else root_path / "data"
    checklist = build_launch_checklist()
    scan = scan_unknown_requests(data_path)
    scripts_present = [name for name in SCRIPT_NAMES
                       if _script_content_ok(data_path / name, name)]
    entry = _production_entry_status(root_path)
    return {
        "checklist_ok": checklist["validation"]["ok"],
        "checklist_items": len(checklist["items"]),
        "scripts_present": scripts_present,
        "unknown_quarantined": scan["unknown_quarantined"],
        "quarantine_fenced": scan["quarantine_fenced"],
        "unknown_scan_blockers": scan["blockers"],
        "unknown_scan_truncated": scan["truncated"],
        "h2d_not_tested": [check_id for check_id, _ in H2D_NOT_TESTED],
        "production_entry_present": entry["present"],
        "production_entry_status": entry["status"],
        "approval_required": True,
        **_production_started_fields(),
    }


def collect_production_readiness(
        root: str | Path | None = None,
        data_dir: str | Path | None = None) -> dict:
    """上线前检查聚合（只读）：doctor + 清单 + 脚本 + UNKNOWN + blockers。

    结论最多 ready_for_approval：H2-D NOT TESTED 与 Cameron 单独
    批准未下之前永不宣称可直接上线。
    """
    root_path = Path(root) if root else ROOT
    data_path = Path(data_dir) if data_dir else root_path / "data"
    from .doctor import collect_doctor
    doctor = collect_doctor(root_path, data_path)
    checklist = build_launch_checklist()
    summary = production_readiness_summary(root_path, data_path)
    scan = scan_unknown_requests(data_path)
    blockers: list[str] = []
    if doctor["counts"]["fail"]:
        blockers.append(f"doctor 有 {doctor['counts']['fail']} 项 fail")
    if not checklist["validation"]["ok"]:
        blockers.append("上线清单校验未通过："
                        + "；".join(checklist["validation"]["problems"]))
    if not summary["production_entry_present"]:
        blockers.append(f"生产入口 {PRODUCTION_ENTRY_RELATIVE} 未实现")
    if scan["unknown_quarantined"]:
        blockers.append(
            f"UNKNOWN_QUARANTINED 存量 {scan['unknown_quarantined']} 项"
            "未处置")
    if scan["quarantine_fenced"]:
        blockers.append("隔离围栏已锁存（quarantine_fenced）")
    # R5 M4：扫描错误/截断/围栏异常/symlink/VIEW 均为硬 blocker。
    for scan_blocker in scan["blockers"]:
        blockers.append(f"UNKNOWN 扫描：{scan_blocker}")
    hard_blockers = list(blockers)
    for check_id, title in H2D_NOT_TESTED:
        blockers.append(f"H2-D 现场验收未做：{title}（{check_id}）")
    blockers.append("Cameron 单独批准未下（生产 Listener/SCM）")
    return {
        "version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        # 准备项全清时最多 ready_for_approval：现场验收与批准
        # 未完成前永不宣称可直接上线。
        "verdict": "not_ready" if hard_blockers
        else "ready_for_approval",
        "hard_blockers": hard_blockers,
        "approval_required": True,
        **_production_started_fields(),
        "readonly": True,
        "doctor": {"verdict": doctor["verdict"],
                   "counts": doctor["counts"]},
        "checklist": {
            "ok": checklist["validation"]["ok"],
            "items": len(checklist["items"]),
            "problems": checklist["validation"]["problems"]},
        "scripts_present": summary["scripts_present"],
        "unknown": scan,
        "blockers": blockers,
    }


def format_production_readiness(report: dict) -> str:
    lines = [
        f"生产就绪聚合 v{report['version']}（只读，不启动生产）："
        f"结论 {report['verdict']}",
        f"doctor：{report['doctor']['verdict']} "
        f"✅{report['doctor']['counts']['ok']} "
        f"⚠️{report['doctor']['counts']['warn']} "
        f"❌{report['doctor']['counts']['fail']}",
        f"上线清单：{report['checklist']['items']} 项，"
        f"校验 {'通过' if report['checklist']['ok'] else '未通过'}",
        "演练脚本："
        + ("、".join(report["scripts_present"])
           if report["scripts_present"]
           else "未生成（py tools\\production_readiness.py scripts）"),
        f"UNKNOWN 存量：{report['unknown']['unknown_quarantined']} 项"
        f"（围栏锁存={report['unknown']['quarantine_fenced']}）",
        "上线 blockers：",
    ]
    lines += [f"  - {blocker}" for blocker in report["blockers"]]
    if report["unknown"].get("truncated"):
        lines.append("⚠️ UNKNOWN 扫描已截断，存量可能低估。")
    lines.append("生产 Listener/SCM 状态未实测（unknown，"
                 "本工具不启动）；安装/启动须 Cameron "
                 "单独批准后按清单手动执行。")
    return "\n".join(lines)
