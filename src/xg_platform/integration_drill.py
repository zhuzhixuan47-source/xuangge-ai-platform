"""v1.0 准备：全平台整合演练（端到端 + 故障恢复 + 上线清单草案）。

全部在临时隔离沙箱离线运行：拷贝真实 config/skills/plugins/
pipelines 与版本文档，data 全新隔离，绝不读写真实 data/，
不启动 Listener/SCM、不发网络请求、不连真实/本地模型、
不接真实交易、不读凭据值。写文件仍走审批门，崩溃回收
绝不自动重放，损坏/篡改一律如实检出，绝不把失败洗成 PASS。

上线清单只是草案（纯数据）：每项 auto_execute 恒 False、
status 恒 pending，不构成上线批准；生产 Listener/SCM、
真实模型、联邦互联、实盘仍须 Cameron 单独批准。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__
from .acceptance import (
    _is_link_or_reparse, _read_bounded_text, _sanitize_detail)

ROOT = Path(__file__).resolve().parents[2]

DRILL_SCHEMA = "xg-integration-drill/1"
TARGET_VERSION = "1.0.0"

_SAFETY = {
    "isolated_sandbox": True,
    "real_data_touched": False,
    "network_requests": False,
    "listener_started": False,
    "scm_started": False,
    "real_model_connected": False,
    "live_trading": False,
    "credentials_read": False,
}


DRILL_DEADLINE_SECONDS = 600
_MAX_BACKUP_STREAM_BYTES = 128 * 1024 * 1024
_MAX_DB_COPY_BYTES = 64 * 1024 * 1024
_MAX_CONFIG_HASH_BYTES = 1024 * 1024
_MAX_CHECKLIST_DOC_BYTES = 1024 * 1024


def _clean(text: object, limit: int = 500, roots=()) -> str:
    """detail 脱敏（R8 M2）：剥 bidi/零宽、路径变体替换、密钥
    样式打码，先脱敏后截断。与验收共用同一实现防漂移。"""
    return _sanitize_detail(text, roots, limit=limit)


def _deadline_budget(deadline_seconds: float) -> float:
    try:
        budget = float(deadline_seconds)
    except (TypeError, ValueError):
        return 0.0
    if budget != budget or budget in (float("inf"), float("-inf")):
        return 0.0
    return max(0.0, budget)


class _Stages:
    """逐段记录 PASS/FAIL；单段失败不拖垮其余段，如实报告。

    R8: detail 脱敏（沙箱父目录/源根多变体）、整体 deadline
    段间检查、caveats 披露（磁盘 fail 豁免/健康 warn/清理
    失败），空段集 verdict=FAIL 绝不洗 PASS（M6）。
    """

    def __init__(self, roots=(), *, deadline: float | None = None,
                 deadline_seconds: float = DRILL_DEADLINE_SECONDS):
        self.items: list[dict] = []
        self.caveats: list[dict] = []
        self.roots = list(roots)
        self.deadline = deadline
        self.deadline_seconds = deadline_seconds

    def run(self, stage_id: str, name: str, fn) -> None:
        started = time.monotonic()
        if self.deadline is not None and started >= self.deadline:
            self.items.append({
                "id": stage_id, "name": name, "status": "FAIL",
                "detail": (f"整体 deadline（{self.deadline_seconds:g}s）"
                           "已超限，本段未执行"),
                "duration_ms": 0,
            })
            return
        try:
            detail = fn()
            status = "PASS"
        except Exception as exc:  # 如实记录，继续其余段
            detail = f"{type(exc).__name__}: {exc}"
            status = "FAIL"
        self.items.append({
            "id": stage_id, "name": name, "status": status,
            "detail": _clean(detail, roots=self.roots),
            "duration_ms": round((time.monotonic() - started) * 1000),
        })

    def fail_setup(self, exc: BaseException) -> None:
        """setup/种子失败纳入报告（M1），脱敏且不抛堆栈。"""
        self.items.append({
            "id": "setup", "name": "setup（沙箱/服务/种子初始化）",
            "status": "FAIL",
            "detail": _clean(
                f"{type(exc).__name__}: {exc}", roots=self.roots),
            "duration_ms": 0,
        })

    def report(self, kind: str) -> dict:
        passed = sum(1 for s in self.items if s["status"] == "PASS")
        failed = len(self.items) - passed
        downgrades = [c for c in self.caveats
                      if c["kind"].startswith("exempted_")
                      or c["kind"] == "cleanup_failed"]
        if failed or not self.items:
            verdict = "FAIL"
        elif downgrades:
            verdict = "PASS_WITH_WARNINGS"
        else:
            verdict = "PASS"
        return {
            "schema": DRILL_SCHEMA,
            "kind": kind,
            "version": __version__,
            "target_version": TARGET_VERSION,
            "mode": "isolated_offline",
            "verdict": verdict,
            "passed": passed,
            "total": len(self.items),
            "stages": self.items,
            "caveats": self.caveats,
            "safety": dict(_SAFETY),
        }


def _bounded_stream_copy(source: Path, dest: Path, *, limit: int,
                         flip_offset: int | None = None) -> int:
    """有界流拷贝（M3）：拒链接/特殊文件，超限 fail-closed。

    flip_offset 给定时流式翻转该偏移单字节（备份篡改演练，
    不再整包 read_bytes 进内存）。
    """
    info = source.lstat()
    if _is_link_or_reparse(source, info) \
            or not stat.S_ISREG(info.st_mode):
        raise ValueError("源文件是链接或非普通文件，拒绝拷贝")
    if info.st_size > limit:
        raise ValueError(f"源文件超有界拷贝上限 {limit}B")
    if flip_offset is not None and not 0 <= flip_offset < info.st_size:
        raise ValueError("篡改偏移越界")
    read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL \
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    src_fd = os.open(source, read_flags)
    copied = 0
    try:
        opened = os.fstat(src_fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit:
            raise ValueError("源文件打开后复核失败")
        dst_fd = os.open(dest, write_flags, 0o600)
        try:
            while True:
                chunk = os.read(src_fd, 64 * 1024)
                if not chunk:
                    break
                if flip_offset is not None \
                        and copied <= flip_offset < copied + len(chunk):
                    mutated = bytearray(chunk)
                    mutated[flip_offset - copied] ^= 0xFF
                    chunk = bytes(mutated)
                copied += len(chunk)
                if copied > limit:
                    raise ValueError("流式拷贝超限")
                view = memoryview(chunk)
                while view:
                    view = view[os.write(dst_fd, view):]
        except BaseException:
            os.close(dst_fd)
            dest.unlink(missing_ok=True)
            raise
        os.close(dst_fd)
    finally:
        os.close(src_fd)
    return copied


def _sha256_bounded(path: Path, limit: int) -> str:
    """有界流式 sha256：拒链接/特殊文件/超限。"""
    info = path.lstat()
    if _is_link_or_reparse(path, info) \
            or not stat.S_ISREG(info.st_mode) \
            or info.st_size > limit:
        raise ValueError("文件是链接/非普通文件或超哈希上限")
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError("文件流式超哈希上限")
            digest.update(chunk)
    return digest.hexdigest()


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _sandbox(source: Path, base: Path) -> Path:
    # 复用验收沙箱搭建口径，避免两套隔离规则漂移。
    from .acceptance import _build_sandbox
    return _build_sandbox(source, base)


def _service(root: Path, data: Path):
    from .agent_chat import build_chat_service
    # R8 M4: 演练服务显式关 web/sandbox/本地模型，不靠默认；
    # 沙箱 config 亦已收紧（acceptance._tighten_sandbox_config）。
    return build_chat_service(
        root=root, data_dir=data,
        registry_path=root / "config" / "agents.json",
        enable_web_fetch=False, enable_code_sandbox=False,
        enable_local_model=False)


# ---------------------------------------------------------- 端到端演练

def run_end_to_end_drill(
        source_root: Path | None = None, *,
        deadline_seconds: float = DRILL_DEADLINE_SECONDS) -> dict:
    """对话→目标→协作→报告→备份→健康/控制台全链路离线演练。

    setup/种子失败纳入 FAIL 报告（脱敏 detail，不抛堆栈）；
    整体 deadline 段间检查（默认 600s）；临时目录
    ignore_cleanup_errors，清理失败进 caveat 不掩盖 verdict。
    """
    source = Path(source_root) if source_root else ROOT
    budget = _deadline_budget(deadline_seconds)
    stages = _Stages(
        roots=[(source, "<source>")],
        deadline=time.monotonic() + budget,
        deadline_seconds=budget)
    tmp = tempfile.TemporaryDirectory(
        prefix="xg-drill-e2e-", ignore_cleanup_errors=True)
    try:
        if time.monotonic() >= stages.deadline:
            raise TimeoutError(
                f"整体 deadline（{budget:g}s）已超限，setup 未执行")
        base = Path(tmp.name)
        root = _sandbox(source, base)
        data = root / "data"
        stages.roots = [(root, "<sandbox>"), (base, "<sandbox>"),
                        (source, "<source>")]
        ctx: dict = {}
        service = _service(root, data)

        def dialogue():
            reply = service.handle_text("帮我瞅瞅项目结构咋样")
            _expect(reply.status == "completed",
                    f"对话状态 {reply.status}：{reply.summary}")
            _expect(bool(reply.audit_id), "对话缺审计记录")
            blocked = service.handle_text("删除 README.md")
            _expect(blocked.status != "completed",
                    "写意图被直接执行，安全门失效")
            _expect((root / "README.md").is_file(), "README.md 被删除")
            return (f"口语对话完成（工具 {reply.tool_id}，有审计 id）；"
                    f"写意图被拦截（{blocked.status}），文件完好")
        stages.run("dialogue", "对话（只读执行 + 写意图拦截）", dialogue)

        def goal():
            from .agent_goals import GoalRunner, GoalStore, StepResult
            store = GoalStore(data / "agent_state.sqlite3")
            goal = store.create(
                title="v1.0 演练目标",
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
            return "自主目标自分解+自检完成，审计 PASS，终身预算内"
        stages.run("goal", "自主目标（分解/执行/自检）", goal)

        def collaboration():
            result = service.collaboration.run(
                task_id="drill-collab-1",
                goal="查看项目结构和代码",
                tool_id="project.list_directory",
                arguments={"path": ""},
                acceptance_markers=("src",))
            _expect(result.status == "completed",
                    f"协作状态 {result.status}：{result.summary}")
            _expect(result.verdict == "PASS",
                    f"协作审计 {result.verdict}")
            _expect([s.name for s in result.stages]
                    == ["research", "execute", "audit"]
                    and all(s.status == "completed"
                            for s in result.stages),
                    f"协作三段异常：{result.stages}")
            _expect(result.stages[2].agent_id == "safety_supervisor",
                    "审计段不是审计员角色")
            planned = service.collaboration.run(
                task_id="drill-collab-2",
                goal="分析 BTC 行情并回测策略",
                tool_id="project.list_directory",
                arguments={"path": ""})
            _expect(planned.status == "planned_only"
                    and planned.audit_id is None,
                    f"未启用角色应只规划不执行：{planned.status}")
            return ("研究→执行→审计三段完成且审计员独立复核 PASS；"
                    "未启用量化角色只规划不执行")
        stages.run("collaboration", "多智能体协作（三段流水线）",
                   collaboration)

        def report():
            reply = service.handle_text("生成报告")
            _expect(reply.status == "completed",
                    f"报告状态 {reply.status}：{reply.summary}")
            path = data / "reports" / "platform_report.md"
            _expect(path.is_file() and not _is_link_or_reparse(path),
                    "报告文件未落盘或是链接")
            _expect("能力评估" in _read_bounded_text(
                        path, 1024 * 1024),
                    "报告缺能力评估内容（或超 1MB/不可读）")
            return "报告经审批门落盘 data/reports/platform_report.md"
        stages.run("report", "报告生成（审批门）", report)

        def backup():
            from .data_backup import (
                create_backup, restore_drill, verify_backup)
            made = create_backup(root, keep=3)
            path = Path(made["path"])
            ctx["backup_path"] = path
            verified = verify_backup(path, root=root)
            _expect(verified["ok"] and verified["signature_verified"],
                    f"备份签名校验失败：{verified['issues'][:2]}")
            drill_dir = data / "drill-restore"
            drill = restore_drill(path, drill_dir, root=root)
            _expect(drill["ok"] and drill["signature_verified"],
                    f"恢复演练失败：{drill['issues'][:2]}")
            shutil.rmtree(drill_dir, ignore_errors=True)
            return (f"备份 {made['manifest']['file_count']} 文件"
                    "签名校验+恢复演练通过（不触碰现网）")
        stages.run("backup", "备份与恢复演练（签名）", backup)

        def health_console():
            from .local_console import collect_overview
            from .observability import (
                collect_health, verify_audit_chains)
            health = collect_health(root, data)
            platform_fails = [c for c in health["checks"]
                              if c["status"] == "fail"
                              and c["name"] != "磁盘空间"]
            _expect(not platform_fails,
                    f"健康 fail：{platform_fails[:3]}")
            # R8 M3/M6: 磁盘 fail 不静默排除——进 caveat 且
            # verdict 降 PASS_WITH_WARNINGS；健康 warn 同样
            # 进 caveat 披露（不降 verdict）。
            disk = next((c for c in health["checks"]
                         if c["name"] == "磁盘空间"), None)
            if disk and disk["status"] == "fail":
                stages.caveats.append({
                    "kind": "exempted_host_disk_fail",
                    "detail": "健康检查「磁盘空间」fail"
                              f"（{disk['detail']}）属宿主环境，"
                              "豁免不计入演练判定，已披露",
                })
            warns = [c for c in health["checks"]
                     if c["status"] == "warn"]
            if warns:
                stages.caveats.append({
                    "kind": "health_warn",
                    "detail": "健康检查 warn "
                              f"{len(warns)} 项："
                              + "；".join(
                                  f"{c['name']}（{c['detail']}）"
                                  for c in warns[:5])
                              + "，已披露不计入 FAIL",
                })
            bad = [c for c in verify_audit_chains(data) if not c["ok"]]
            _expect(not bad,
                    f"审计链异常 {[c['table'] for c in bad]}")
            overview = collect_overview(root, data)
            for key in ("home", "queue", "rules", "health",
                        "visualization", "topology"):
                _expect(key in overview, f"控制台聚合缺 {key}")
            _expect(overview["home"]["today_completed"] >= 1,
                    "首页今日完成数为 0，与演练任务不符")
            caveat_note = (
                f"，caveats {len(stages.caveats)} 项见报告"
                if stages.caveats else "")
            return (f"健康分 {health['score']}/100，审计哈希链完整，"
                    f"控制台聚合齐全（不启动服务）{caveat_note}")
        stages.run("health-console", "健康/审计链/控制台聚合",
                   health_console)

    except Exception as exc:
        stages.fail_setup(exc)
    finally:
        tmp.cleanup()
        if os.path.lexists(tmp.name):
            stages.caveats.append({
                "kind": "cleanup_failed",
                "detail": "演练临时沙箱清理未完全成功"
                          "（ignore_cleanup_errors），"
                          "残留临时目录待系统回收，已披露",
            })
    return stages.report("end_to_end")


# ---------------------------------------------------------- 故障恢复演练

def run_fault_recovery_drill(
        source_root: Path | None = None, *,
        deadline_seconds: float = DRILL_DEADLINE_SECONDS) -> dict:
    """崩溃回收/损坏检出/回滚恢复演练（隔离沙箱，绝不自动重放）。

    setup/种子失败纳入 FAIL 报告（脱敏 detail，不抛堆栈）；
    整体 deadline 段间检查（默认 600s）；临时目录
    ignore_cleanup_errors，清理失败进 caveat 不掩盖 verdict。
    """
    source = Path(source_root) if source_root else ROOT
    budget = _deadline_budget(deadline_seconds)
    stages = _Stages(
        roots=[(source, "<source>")],
        deadline=time.monotonic() + budget,
        deadline_seconds=budget)
    tmp = tempfile.TemporaryDirectory(
        prefix="xg-drill-fault-", ignore_cleanup_errors=True)
    try:
        if time.monotonic() >= stages.deadline:
            raise TimeoutError(
                f"整体 deadline（{budget:g}s）已超限，setup 未执行")
        base = Path(tmp.name)
        root = _sandbox(source, base)
        data = root / "data"
        stages.roots = [(root, "<sandbox>"), (base, "<sandbox>"),
                        (source, "<source>")]
        ctx: dict = {}
        service = _service(root, data)
        seed = service.handle_text("帮我瞅瞅项目结构咋样")
        _expect(seed.status == "completed", "演练种子任务未完成")
        old = (datetime.now(timezone.utc)
               - timedelta(hours=2)).isoformat()

        def crash_queue():
            task = service.queue.submit(
                "查看系统信息", title="演练崩溃队列任务",
                source="integration-drill")
            with closing(sqlite3.connect(
                    data / "agent_state.sqlite3")) as db:
                db.execute(
                    "UPDATE task_queue SET status='running', "
                    "claimed_at=?, updated_at=?, attempts=1 "
                    "WHERE queue_id=?", (old, old, task.queue_id))
                db.commit()
            recovered = service.queue.recover_stale(
                stale_after_seconds=3600)
            mine = [t for t in recovered
                    if t.queue_id == task.queue_id]
            _expect(len(mine) == 1 and mine[0].status == "failed",
                    f"队列崩溃回收异常：{recovered}")
            done = service.queue.get(task.queue_id)
            _expect(done is not None and done.status == "failed"
                    and done.attempts == 1,
                    "回收后状态/尝试次数异常（疑似自动重放）")
            return "stale running 队列任务回收为 failed，未自动重放"
        stages.run("crash-queue", "崩溃恢复（任务队列）", crash_queue)

        def crash_goal():
            from .agent_goals import GoalStore
            store = GoalStore(data / "agent_state.sqlite3")
            stale = store.create(
                title="演练崩溃目标", description="查看项目结构",
                acceptance=["src"], max_steps=3,
                max_cost_usd="0.10")
            fresh = store.create(
                title="演练新鲜目标", description="查看项目结构",
                acceptance=["src"], max_steps=3,
                max_cost_usd="0.10")
            now = datetime.now(timezone.utc).isoformat()
            with closing(sqlite3.connect(
                    data / "agent_state.sqlite3")) as db:
                db.execute(
                    "UPDATE agent_goals SET status='running', "
                    "updated_at=? WHERE goal_id=?",
                    (old, stale.goal_id))
                db.execute(
                    "UPDATE agent_goals SET status='running', "
                    "updated_at=? WHERE goal_id=?",
                    (now, fresh.goal_id))
                db.commit()
            recovered = store.recover_interrupted(
                stale_after_seconds=3600)
            _expect([r["goal_id"] for r in recovered]
                    == [stale.goal_id],
                    f"目标崩溃回收异常：{recovered}")
            with closing(sqlite3.connect(
                    data / "agent_state.sqlite3")) as db:
                status = dict(db.execute(
                    "SELECT goal_id, status FROM agent_goals "
                    "WHERE goal_id IN (?, ?)",
                    (stale.goal_id, fresh.goal_id)).fetchall())
                events = [r[0] for r in db.execute(
                    "SELECT event FROM goal_audit WHERE goal_id=?",
                    (stale.goal_id,))]
            _expect(status[stale.goal_id] == "failed"
                    and status[fresh.goal_id] == "running",
                    f"回收误伤新鲜目标：{status}")
            _expect("goal_interrupted_recovered" in events,
                    "回收缺审计事件")
            return ("中断目标回收为 failed 并留审计事件，"
                    "新鲜 running 不误伤，未自动重放")
        stages.run("crash-goal", "崩溃恢复（自主目标）", crash_goal)

        def make_backup():
            from .data_backup import create_backup, verify_backup
            made = create_backup(root, keep=3)
            ctx["backup_path"] = Path(made["path"])
            verified = verify_backup(ctx["backup_path"], root=root)
            _expect(verified["ok"] and verified["signature_verified"],
                    "演练备份基线校验失败")
            return f"演练基线备份 {made['manifest']['file_count']} 文件"

        def corruption_backup():
            from .data_backup import verify_backup
            make_backup()
            # R8 M3: 流式单字节篡改，有界拷贝不整包进内存。
            backup_size = ctx["backup_path"].lstat().st_size
            tampered = data / "drill-tampered.zip"
            _bounded_stream_copy(
                ctx["backup_path"], tampered,
                limit=_MAX_BACKUP_STREAM_BYTES,
                flip_offset=backup_size // 2)
            ctx["tampered_path"] = tampered
            result = verify_backup(tampered, root=root)
            _expect(result["ok"] is False,
                    "篡改备份被校验放行")
            original = verify_backup(ctx["backup_path"], root=root)
            _expect(original["ok"] is True,
                    "原备份被篡改演练污染")
            return ("篡改备份校验拒绝（"
                    f"{_clean(result['issues'][0], 80, stages.roots) if result['issues'] else '签名/哈希不符'}"
                    "），原备份仍完好")
        stages.run("corruption-backup", "损坏检出（备份篡改）",
                   corruption_backup)

        def corruption_audit_chain():
            from .observability import verify_audit_chains
            fault = base / "fault-data"
            fault.mkdir()
            _bounded_stream_copy(
                data / "tool_audit.sqlite3",
                fault / "tool_audit.sqlite3",
                limit=_MAX_DB_COPY_BYTES)
            with closing(sqlite3.connect(
                    fault / "tool_audit.sqlite3")) as db:
                db.execute(
                    "UPDATE tool_audit SET tool_id='tampered.tool' "
                    "WHERE rowid=(SELECT MIN(rowid) FROM tool_audit)")
                db.commit()
            rows = {c["table"]: c
                    for c in verify_audit_chains(fault)}
            _expect(rows["tool_audit"]["ok"] is False,
                    "审计链篡改未检出")
            live = {c["table"]: c
                    for c in verify_audit_chains(data)}
            _expect(live["tool_audit"]["ok"] is True,
                    "真实审计链被演练污染")
            return "审计链行篡改被哈希链检出，沙箱原链完好"
        stages.run("corruption-audit-chain", "损坏检出（审计链篡改）",
                   corruption_audit_chain)

        def corruption_database():
            from .observability import verify_audit_chains
            garbage = base / "garbage-data"
            garbage.mkdir()
            (garbage / "tool_audit.sqlite3").write_bytes(
                b"not-a-sqlite-database" * 64)
            rows = {c["table"]: c
                    for c in verify_audit_chains(garbage)}
            _expect(rows["tool_audit"]["ok"] is False
                    and rows["tool_audit"]["issues"],
                    "损坏数据库未 fail-closed 报告")
            return ("损坏数据库 fail-closed 报告 issue，"
                    "不崩溃、不洗成健康")
        stages.run("corruption-database", "损坏检出（数据库损坏）",
                   corruption_database)

        def rollback_refuses_tampered():
            from .data_backup import BackupError, restore_backup
            _expect("tampered_path" in ctx, "缺篡改备份前置段")
            cfg = root / "config" / "write_policy.json"
            before = _sha256_bounded(cfg, _MAX_CONFIG_HASH_BYTES)
            # R8 M6: 只有 BackupError 且原因为验签/校验类才算
            # 拒绝证据；其它异常（如根目录不存在、IO 错误）
            # 不得冒充篡改检出，直接 FAIL。
            try:
                outcome = restore_backup(
                    ctx["tampered_path"], root, force=True)
            except BackupError as exc:
                reason = str(exc)
                _expect(any(marker in reason for marker in (
                            "校验", "验签", "签名", "哈希", "清单",
                            "损坏", "signature", "hash")),
                        f"回滚拒绝原因非验签/校验类：{reason[:120]}")
            except Exception as exc:
                raise AssertionError(
                    "回滚拒绝抛非 BackupError 异常，不算篡改检出"
                    f"证据：{type(exc).__name__}") from None
            else:
                issues = outcome.get("issues") or []
                _expect(outcome.get("ok") is False and any(
                            marker in "；".join(map(str, issues))
                            for marker in (
                                "校验", "验签", "签名", "哈希",
                                "清单", "损坏", "signature", "hash")),
                        f"篡改备份被恢复放行或拒绝无验签原因：{outcome}")
            _expect(_sha256_bounded(cfg, _MAX_CONFIG_HASH_BYTES)
                    == before,
                    "拒绝恢复后现网文件被改动")
            return ("篡改备份恢复被 BackupError 验签/校验拒绝，"
                    "现网文件未被改动")
        stages.run("rollback-refuses-tampered",
                   "回滚护栏（拒绝篡改备份）",
                   rollback_refuses_tampered)

        def rollback_restore():
            from .data_backup import restore_backup
            _expect("backup_path" in ctx, "缺基线备份前置段")
            cfg = root / "config" / "write_policy.json"
            original = _sha256_bounded(cfg, _MAX_CONFIG_HASH_BYTES)
            _expect(not _is_link_or_reparse(cfg),
                    "回滚演练目标是链接")
            fd = os.open(cfg, os.O_WRONLY | os.O_APPEND
                         | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.write(fd, b"\n")
            finally:
                os.close(fd)
            _expect(_sha256_bounded(cfg, _MAX_CONFIG_HASH_BYTES)
                    != original, "回滚演练改动未生效")
            outcome = restore_backup(
                ctx["backup_path"], root, force=True)
            _expect(outcome.get("ok") is True,
                    f"回滚恢复失败：{outcome}")
            _expect(_sha256_bounded(cfg, _MAX_CONFIG_HASH_BYTES)
                    == original,
                    "回滚后文件哈希与备份时不一致")
            _expect(bool(outcome.get("pre_restore_backup")),
                    "恢复前自动备份缺失")
            return ("改动文件经签名备份回滚至原哈希，"
                    "恢复前自动备份已生成")
        stages.run("rollback-restore", "回滚恢复（签名备份）",
                   rollback_restore)

    except Exception as exc:
        stages.fail_setup(exc)
    finally:
        tmp.cleanup()
        if os.path.lexists(tmp.name):
            stages.caveats.append({
                "kind": "cleanup_failed",
                "detail": "演练临时沙箱清理未完全成功"
                          "（ignore_cleanup_errors），"
                          "残留临时目录待系统回收，已披露",
            })
    return stages.report("fault_recovery")


# ---------------------------------------------------------- v1.0 上线清单草案

_PHASES = ("preflight", "drill", "approval", "launch", "verify",
           "rollback")
_GATES = ("blocking", "approval", "manual")

_REQUIRED_IDS = (
    "preflight-windows-full",
    "preflight-acceptance",
    "preflight-doctor",
    "preflight-backup",
    "preflight-unknown-zero",
    "drill-end-to-end",
    "drill-fault-recovery",
    "approval-cameron-v1",
    "approval-production-listener-scm",
    "approval-real-model",
    "approval-okx-live",
    "launch-version-bump",
    "launch-package-export",
    "verify-post-launch-health",
    "rollback-from-backup",
    "rollback-unknown-recheck",
)


def _item(item_id: str, phase: str, title: str, gate: str,
          evidence: str, command: str = "",
          rollback: str = "") -> dict:
    return {"id": item_id, "phase": phase, "title": title,
            "gate": gate, "evidence": evidence, "command": command,
            "rollback": rollback, "auto_execute": False,
            "status": "pending"}


def build_v1_launch_checklist() -> dict:
    """v1.0 上线清单草案（纯数据，不执行任何一项）。

    不构成上线批准：全部条目 pending、auto_execute=False；
    生产 Listener/SCM、真实模型、联邦互联、实盘各自仍须
    Cameron 单独批准，清单通过也不自动开启任何一项。
    """
    items = [
        _item("preflight-windows-full", "preflight",
              "Windows 全量测试全绿（连接恢复后复验，"
              "不以 Linux 基线冒充）", "blocking",
              "Windows 全量 Ran/OK 输出与测试数记录",
              "set PYTHONPATH=src&& py -m unittest discover -s tests"),
        _item("preflight-acceptance", "preflight",
              "整合验收全 PASS（项数与手册一致）", "blocking",
              "验收 PASS 数与 caveats 披露记录",
              "py tools\\acceptance.py"),
        _item("preflight-doctor", "preflight",
              "doctor 全检无 fail（warn 均为已知项并记录）",
              "blocking", "doctor 报告结论与逐项结果留存",
              "py tools\\doctor.py"),
        _item("preflight-backup", "preflight",
              "发布前备份 verify/drill 通过，签名密钥与"
              "联邦检查点密钥另行保管", "blocking",
              "备份包 sha256、验签与恢复演练结果",
              "py tools\\backup.py create"),
        _item("preflight-unknown-zero", "preflight",
              "UNKNOWN_QUARANTINED 存量为零"
              "（或逐项完成审计处置）", "blocking",
              "unknown-scan 输出；非零时按处置流程留痕",
              "py tools\\production_readiness.py unknown-scan"),
        _item("preflight-security-audit", "preflight",
              "最新安全审计残余逐项确认（接真实能力前"
              "处理对应项）", "blocking",
              "审计报告残余清单与处置/接受记录"),
        _item("drill-end-to-end", "drill",
              "全平台整合演练端到端全 PASS"
              "（对话→目标→协作→报告→备份）", "blocking",
              "integration_drill e2e 逐段结果",
              "py tools\\integration_drill.py e2e"),
        _item("drill-fault-recovery", "drill",
              "故障恢复演练全 PASS"
              "（崩溃回收/损坏检出/回滚）", "blocking",
              "integration_drill fault 逐段结果",
              "py tools\\integration_drill.py fault"),
        _item("approval-cameron-v1", "approval",
              "Cameron 批准发布 v1.0.0（范围与回滚窗口留存）",
              "approval",
              "批准原文留存；无批准不得进入 launch 阶段"),
        _item("approval-production-listener-scm", "approval",
              "生产 Listener/SCM：单独批准才可安装/启动"
              "（v1.0 发布不自动开启）", "approval",
              "单独批准原文；未批准时保持未启动并如实标注",
              rollback="py tools\\production_readiness.py readiness"),
        _item("approval-real-model", "approval",
              "真实远程模型：单独批准+预算上限才可启用"
              "（默认 Mock/本地回环）", "approval",
              "单独批准原文与预算/熔断配置记录"),
        _item("approval-okx-live", "approval",
              "OKX 实盘：只读→模拟→小额实盘分阶段单独批准，"
              "永不开启提币权限", "approval",
              "单独批准原文、限额与 kill switch 记录"),
        _item("approval-federation-transport", "approval",
              "联邦互联传输：单独批准+非对称签名/公钥钉住"
              "就绪才可接网", "approval",
              "单独批准原文与对端公钥钉住记录"),
        _item("launch-version-bump", "launch",
              "版本号统一 1.0.0（__version__/pyproject/README/"
              "CHANGELOG/控制台/doctor/发布包同口径）", "manual",
              "版本一致性校验与测试基线回填记录",
              "py tools\\doctor.py",
              rollback="回退版本提交并重新导出发布包"),
        _item("launch-package-export", "launch",
              "发布包导出并 verify 通过"
              "（不含 data/密钥，清单哈希一致）", "manual",
              "发布包文件名、sha256 与 verify 输出",
              "py tools\\export_package.py",
              rollback="删除问题发布包，以上一版包为准"),
        _item("launch-github-sync", "launch",
              "GitHub 私有仓库同步 v1.0.0 全部文件", "manual",
              "推送提交 sha 与文件清单核对记录",
              rollback="以 GitHub 上一提交为回退基线"),
        _item("verify-post-launch-health", "verify",
              "发布后健康分/审计链/告警中心复查", "manual",
              "health 与 verify-chains 输出",
              "py tools\\health.py"),
        _item("verify-acceptance-rerun", "verify",
              "发布后整合验收+整合演练复跑全 PASS", "blocking",
              "acceptance 与 integration_drill all 输出",
              "py tools\\integration_drill.py all"),
        _item("rollback-from-backup", "rollback",
              "回滚：从发布前签名备份恢复"
              "（预览+确认，恢复前自动备份）", "manual",
              "恢复预览清单与确认记录",
              "py tools\\backup.py restore <备份包>"),
        _item("rollback-unknown-recheck", "rollback",
              "回滚后 UNKNOWN 复查：隔离项不得自动清除/重放",
              "blocking", "unknown-scan 输出与审计处置记录",
              "py tools\\production_readiness.py unknown-scan"),
    ]
    checklist = {
        "schema": "xg-v1-launch-checklist/1",
        "status": "draft_not_approved",
        "current_version": __version__,
        "target_version": TARGET_VERSION,
        "approval_required": True,
        "auto_execute": False,
        "production_started": False,
        "phases": list(_PHASES),
        "items": items,
    }
    checklist["validation"] = validate_v1_launch_checklist(checklist)
    return checklist


_MAX_CHECKLIST_ITEMS = 100
_MAX_CHECKLIST_PROBLEMS = 100
_ITEM_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_ITEM_TEXT_LIMITS = {"title": 500, "evidence": 1000,
                     "command": 500, "rollback": 500}


def validate_v1_launch_checklist(checklist: object) -> dict:
    """清单结构校验：批准门在 launch 前、回滚齐全、永不自动执行。

    R8 M5 全函数：任意畸形类型（不可哈希 id/phase、非字符串
    字段、超长文本、items 超上限）都返回 problems，绝不抛
    异常；problems 本身有界。
    """
    problems: list[str] = []

    def add(problem: str) -> None:
        if len(problems) < _MAX_CHECKLIST_PROBLEMS:
            problems.append(problem[:300])

    if not isinstance(checklist, dict):
        return {"ok": False, "problems": ["清单非对象"]}
    if len(checklist) > 32:
        add("清单顶层字段过多")
    if checklist.get("schema") != "xg-v1-launch-checklist/1":
        add("schema 必须为 xg-v1-launch-checklist/1")
    if checklist.get("status") != "draft_not_approved":
        add("status 必须为 draft_not_approved（草案）")
    if checklist.get("target_version") != TARGET_VERSION:
        add(f"target_version 必须为 {TARGET_VERSION}")
    current_version = checklist.get("current_version")
    if not isinstance(current_version, str) \
            or not current_version or len(current_version) > 64:
        add("current_version 必须为非空短字符串")
    if checklist.get("approval_required") is not True:
        add("approval_required 必须为 True")
    if checklist.get("auto_execute") is not False:
        add("清单 auto_execute 必须为 False")
    if checklist.get("production_started") is not False:
        add("production_started 必须为 False（清单声明）")
    if checklist.get("phases") != list(_PHASES):
        add("phases 必须与阶段口径一致")
    items = checklist.get("items")
    if not isinstance(items, list) or not items:
        add("清单 items 为空或非列表")
        return {"ok": False, "problems": problems}
    if len(items) > _MAX_CHECKLIST_ITEMS:
        add(f"清单 items 超上限 {_MAX_CHECKLIST_ITEMS}")
        items = items[:_MAX_CHECKLIST_ITEMS]
    ids: list[str] = []
    for n, item in enumerate(items):
        if not isinstance(item, dict):
            add(f"第 {n} 项非对象")
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) \
                or not _ITEM_ID_PATTERN.fullmatch(item_id):
            add(f"第 {n} 项 id 非法（须小写短横线标识）")
        else:
            ids.append(item_id)
    if len(ids) != len(set(ids)):
        add("清单 item id 重复")
    for required in _REQUIRED_IDS:
        if required not in ids:
            add(f"缺必需项 {required}")
    phase_index = {phase: n for n, phase in enumerate(_PHASES)}
    last = -1
    approval_at = launch_at = None
    has_rollback = False
    for n, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        if len(item) > 20:
            add(f"第 {n} 项字段过多")
        label = item.get("id") if isinstance(item.get("id"), str) \
            else f"第 {n} 项"
        label = label[:64]
        phase, gate = item.get("phase"), item.get("gate")
        if not isinstance(phase, str) or phase not in phase_index:
            add(f"{label} 阶段非法")
            continue
        if phase_index[phase] < last:
            add(f"{label} 阶段顺序倒退")
        last = max(last, phase_index[phase])
        if not isinstance(gate, str) or gate not in _GATES:
            add(f"{label} 门类型非法")
        if item.get("auto_execute") is not False:
            add(f"{label} auto_execute 必须为 False")
        if item.get("status") != "pending":
            add(f"{label} 草案 status 必须为 pending")
        for field, limit in _ITEM_TEXT_LIMITS.items():
            value = item.get(field)
            if field in ("command", "rollback") \
                    and value in (None, ""):
                continue
            if not isinstance(value, str) or len(value) > limit:
                add(f"{label} {field} 必须为 ≤{limit} 字符字符串")
            elif field in ("title", "evidence") \
                    and not value.strip():
                add(f"{label} 缺 {field}")
        if phase == "approval" and gate == "approval" \
                and approval_at is None:
            approval_at = n
        if phase == "launch" and launch_at is None:
            launch_at = n
        if phase == "rollback":
            has_rollback = True
    if approval_at is None:
        add("缺 Cameron 批准门（approval 阶段）")
    elif launch_at is not None and approval_at > launch_at:
        add("批准门必须在 launch 项之前")
    if not has_rollback:
        add("缺 rollback 阶段")
    return {"ok": not problems, "problems": problems}


def _escape_markdown(value: object, limit: int = 1000) -> str:
    """Markdown 渲染转义（M5）：换行/反引号/HTML/bidi 零宽。"""
    text = _clean(value, limit=limit)
    # HTML 标签样式转义（<script 等）；<备份包> 类中文占位符
    # 不是标签，保持与清单文档同口径。
    text = re.sub(r"&(?=[A-Za-z#])", "&amp;", text)
    text = re.sub(r"<(?=[A-Za-z/!])", "&lt;", text)
    text = text.replace(">", "&gt;") if "&lt;" in text else text
    return text.replace("`", "&#96;").replace("|", "\\|")


def render_v1_launch_checklist_markdown(
        checklist: dict | None = None) -> str:
    """渲染清单草案 Markdown（与 docs/V1_LAUNCH_CHECKLIST.md 同口径）。

    畸形清单也不抛异常：字段一律转义后渲染（换行/反引号/
    HTML 不得注入新行或标记）。
    """
    if not isinstance(checklist, dict) or not checklist:
        checklist = build_v1_launch_checklist()
    lines = [
        "# 轩哥AI智能体平台 · v1.0 上线清单（草案记录）",
        "",
        f"> 当前版本 {_escape_markdown(checklist.get('current_version'), 64)}"
        "（正式版，2026-12-27 发布；Windows 复验 2427 passed、"
        "9 skipped，整合验收 45/45 PASS）；"
        "本清单保留为发布草案记录，状态 draft_not_approved。",
        "> 本清单是草案，不构成上线批准：全部条目 pending、"
        "auto_execute=False；正式发布已由 Cameron 批准，"
        "生产能力仍逐项单独批准。",
        "> 生产 Listener/SCM、真实远程模型、联邦互联、OKX 实盘"
        "各自仍须单独批准，v1.0 发布不自动开启任何一项。",
        "",
    ]
    phase_titles = {
        "preflight": "发布前检查", "drill": "整合演练",
        "approval": "批准门", "launch": "发布",
        "verify": "发布后验证", "rollback": "回滚",
    }
    items = checklist.get("items")
    if not isinstance(items, list):
        items = []
    current = None
    for item in items[:_MAX_CHECKLIST_ITEMS]:
        if not isinstance(item, dict):
            continue
        phase = item.get("phase")
        if phase != current:
            current = phase
            phase_text = _escape_markdown(phase, 64)
            lines += [f"## {phase_titles.get(phase, phase_text)}"
                      f"（{phase_text}）", ""]
        lines.append(
            f"- [ ] `{_escape_markdown(item.get('id'), 64)}`"
            f"（{_escape_markdown(item.get('gate'), 64)}）"
            f"{_escape_markdown(item.get('title'), 500)}")
        lines.append(
            f"  - 证据：{_escape_markdown(item.get('evidence'))}")
        if item.get("command"):
            lines.append(
                f"  - 命令：`{_escape_markdown(item.get('command'), 500)}`")
        if item.get("rollback"):
            lines.append(
                f"  - 回滚：{_escape_markdown(item.get('rollback'), 500)}")
    lines += [
        "",
        "校验：`py tools\\integration_drill.py checklist`"
        "（结构校验：批准门在 launch 前、回滚齐全、"
        "永不自动执行）。",
        "",
    ]
    return "\n".join(lines)


def check_v1_checklist_doc(root: Path | None = None) -> dict:
    """docs/V1_LAUNCH_CHECKLIST.md 与清单数据对照校验（只读）。

    R8 M3: 有界读（≤1MB）且拒绝链接/特殊文件，缺失/超限/
    链接一律如实报 problems，不跟随解引用。
    """
    root = Path(root) if root else ROOT
    path = root / "docs" / "V1_LAUNCH_CHECKLIST.md"
    text = _read_bounded_text(path, _MAX_CHECKLIST_DOC_BYTES)
    if not text:
        return {"ok": False,
                "problems": ["docs/V1_LAUNCH_CHECKLIST.md 缺失、"
                             "不可读、是链接或超 1MB 上限"]}
    problems = []
    for marker in ("不构成上线批准", "draft_not_approved",
                   "单独批准", TARGET_VERSION):
        if marker not in text:
            problems.append(f"清单文档缺口径标记：{marker}")
    for item in build_v1_launch_checklist()["items"]:
        if f"`{item['id']}`" not in text:
            problems.append(f"清单文档缺条目 {item['id']}")
    return {"ok": not problems, "problems": problems}


# ---------------------------------------------------------- 聚合与渲染

def _failed_subreport(kind: str, exc: BaseException,
                      source: Path) -> dict:
    stages = _Stages(roots=[(source, "<source>")])
    stages.fail_setup(exc)
    return stages.report(kind)


def run_integration_drill(
        source_root: Path | None = None, *,
        deadline_seconds: float = DRILL_DEADLINE_SECONDS) -> dict:
    """端到端 + 故障恢复 + 清单校验聚合（隔离离线）。

    R8 M1: 三部分各自隔离——任一部分抛异常都变成该部分
    FAIL 报告（脱敏），不短路其余部分、不抛堆栈。整体
    deadline 在三部分之间检查，剩余预算传给子演练（M3）。
    """
    source = Path(source_root) if source_root else ROOT
    budget = _deadline_budget(deadline_seconds)
    deadline = time.monotonic() + budget

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    try:
        e2e = run_end_to_end_drill(
            source, deadline_seconds=remaining())
    except Exception as exc:  # 聚合隔离：不拖垮其余部分
        e2e = _failed_subreport("end_to_end", exc, source)
    try:
        fault = run_fault_recovery_drill(
            source, deadline_seconds=remaining())
    except Exception as exc:
        fault = _failed_subreport("fault_recovery", exc, source)
    try:
        if remaining() <= 0:
            raise TimeoutError(
                f"整体 deadline（{budget:g}s）已超限，清单校验未执行")
        checklist = build_v1_launch_checklist()
        doc = check_v1_checklist_doc(source)
        validation = checklist["validation"]
        checklist_items = len(checklist["items"])
        checklist_status = checklist["status"]
        checklist_ok = bool(validation["ok"] and doc["ok"])
    except Exception as exc:
        validation = {"ok": False, "problems": [_clean(
            f"{type(exc).__name__}: {exc}",
            roots=[(source, "<source>")])]}
        doc = {"ok": False, "problems": []}
        checklist_items = 0
        checklist_status = "draft_not_approved"
        checklist_ok = False
    sub_verdicts = (e2e["verdict"], fault["verdict"])
    if not checklist_ok or "FAIL" in sub_verdicts:
        verdict = "FAIL"
    elif "PASS_WITH_WARNINGS" in sub_verdicts:
        verdict = "PASS_WITH_WARNINGS"
    else:
        verdict = "PASS"
    return {
        "schema": DRILL_SCHEMA,
        "kind": "all",
        "version": __version__,
        "target_version": TARGET_VERSION,
        "mode": "isolated_offline",
        "verdict": verdict,
        "end_to_end": e2e,
        "fault_recovery": fault,
        "checklist": {
            "status": checklist_status,
            "items": checklist_items,
            "validation": validation,
            "doc": doc,
            "ok": checklist_ok,
        },
        "caveats": (list(e2e.get("caveats") or [])
                    + list(fault.get("caveats") or [])),
        "safety": dict(_SAFETY),
    }


def format_drill(report: dict) -> str:
    lines = []
    if report.get("kind") == "all":
        lines.append(
            f"全平台整合演练 v{report['version']} → "
            f"v{report['target_version']} 准备"
            "（隔离沙箱离线，不污染真实 data/）")
        for sub in (report["end_to_end"], report["fault_recovery"]):
            lines.append(format_drill(sub))
        check = report["checklist"]
        lines.append(
            f"{'✅' if check['ok'] else '❌'} v1.0 上线清单草案："
            f"{check['items']} 项，状态 {check['status']}，"
            "结构+文档校验"
            f"{'通过' if check['ok'] else '失败：' + '；'.join(check['validation']['problems'] + check['doc']['problems'])}"
            "（草案，不构成上线批准）")
        lines.append(f"结论：{report['verdict']}")
        return "\n".join(lines)
    title = ("端到端场景演练" if report.get("kind") == "end_to_end"
             else "故障恢复演练")
    lines.append(f"{title}（隔离沙箱离线）："
                 f"{report['passed']}/{report['total']} PASS")
    for stage in report["stages"]:
        mark = "✅" if stage["status"] == "PASS" else "❌"
        lines.append(f"{mark} [{stage['status']}] {stage['name']}"
                     f"（{stage['duration_ms']}ms）：{stage['detail']}")
    for caveat in report.get("caveats") or []:
        lines.append(f"⚠️ 披露[{caveat.get('kind', 'caveat')}]："
                     f"{caveat.get('detail', '')}")
    lines.append(f"结论：{report['verdict']}")
    return "\n".join(lines)
