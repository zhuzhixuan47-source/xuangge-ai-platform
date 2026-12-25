"""平台性能基准：各模块耗时测量（离线、零成本、隔离数据）。

基准在临时目录里种子合成数据（长期记忆/知识库），不污染现网
data/；任务执行走真实对话/复合服务（只读工具、ticket、审计门
不变），数据目录同样隔离。结果可保存为 data/benchmark.json 供
仪表盘展示。不启动 Listener/SCM，不发网络请求，不读凭据值。
"""
from __future__ import annotations

import json
import os
import statistics
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
BENCHMARK_FILENAME = "benchmark.json"
# 迭代数硬上限：基准本身不能变成压力源拖垮机器。
MAX_ITERATIONS = 2000
MAX_TASK_ITERATIONS = 50


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def _measure(name: str, label: str, iterations: int,
             fn: Callable[[int], object]) -> dict:
    """逐次计时 fn(i)，输出 p50/p95/max/均值/吞吐。"""
    samples_ms: list[float] = []
    errors = 0
    started = time.perf_counter()
    for index in range(iterations):
        tick = time.perf_counter()
        try:
            fn(index)
        except Exception:
            errors += 1
        samples_ms.append((time.perf_counter() - tick) * 1000.0)
    total_ms = (time.perf_counter() - started) * 1000.0
    ordered = sorted(samples_ms)

    def percentile(pct: float) -> float:
        if not ordered:
            return 0.0
        rank = min(len(ordered) - 1,
                   max(0, int(round(pct / 100.0 * len(ordered))) - 1))
        return ordered[rank]

    return {
        "name": name,
        "label": label,
        "iterations": iterations,
        "errors": errors,
        "total_ms": round(total_ms, 3),
        "mean_ms": round(statistics.fmean(samples_ms), 3)
        if samples_ms else 0.0,
        "p50_ms": round(percentile(50), 3),
        "p95_ms": round(percentile(95), 3),
        "max_ms": round(max(samples_ms), 3) if samples_ms else 0.0,
        "ops_per_sec": round(iterations / (total_ms / 1000.0), 2)
        if total_ms > 0 else 0.0,
    }


def run_benchmarks(*, root: Path | None = None,
                   memory_items: int = 200,
                   knowledge_items: int = 100,
                   recall_iterations: int = 50,
                   search_iterations: int = 50,
                   task_iterations: int = 3,
                   include_task: bool = True) -> dict:
    """隔离环境跑基准；返回可 JSON 序列化的结果字典。"""
    from .agent_core import AgentMemoryStore, CoordinationAudit
    from .knowledge_base import KnowledgeBase
    from .observability import collect_health, verify_audit_chains

    root = Path(root) if root else ROOT
    memory_items = _clamp(memory_items, 1, 5000)
    knowledge_items = _clamp(knowledge_items, 1, 2000)
    recall_iterations = _clamp(recall_iterations, 1, MAX_ITERATIONS)
    search_iterations = _clamp(search_iterations, 1, MAX_ITERATIONS)
    task_iterations = _clamp(task_iterations, 1, MAX_TASK_ITERATIONS)

    results: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="xg-benchmark-") as tmp:
        data_dir = Path(tmp) / "data"
        data_dir.mkdir(parents=True)

        memory = AgentMemoryStore(data_dir / "agent_memory.sqlite3")
        for index in range(memory_items):
            memory.remember(
                f"基准记忆 {index}：Guardian 审计 巡检 经验 "
                f"topic-{index % 20}",
                tags=["benchmark", f"topic-{index % 20}"],
                importance=0.5)
        results.append(_measure(
            "memory_recall", "长期记忆召回", recall_iterations,
            lambda i: memory.recall(
                f"Guardian 审计 topic-{i % 20}", limit=5)))

        knowledge = KnowledgeBase(data_dir / "knowledge.sqlite3")
        for index in range(knowledge_items):
            knowledge.add(
                title=f"基准文档 {index}",
                source=f"benchmark:{index}",
                content=(f"轩哥AI智能体平台 知识条目 {index}："
                         f"Guardian 安全门 审计链 备份恢复 "
                         f"section-{index % 10}"),
                source_type="document")
        results.append(_measure(
            "knowledge_search", "知识库检索", search_iterations,
            lambda i: knowledge.search(
                f"Guardian 审计链 section-{i % 10}", limit=5)))

        audit = CoordinationAudit(
            data_dir / "coordination_audit.sqlite3")
        results.append(_measure(
            "audit_chain_write", "协调审计链写入", recall_iterations,
            lambda i: audit.record(
                "benchmark", from_role="general_manager",
                to_role="auditor", envelope_id=f"bench-{i}",
                detail="benchmark audit chain write")))
        results.append(_measure(
            "audit_chain_verify", "审计哈希链校验", 5,
            lambda i: verify_audit_chains(data_dir)))
        results.append(_measure(
            "health_collect", "健康检查聚合", 5,
            lambda i: collect_health(root, data_dir)))

        if include_task:
            from .agent_chat import AgentChatService
            service = AgentChatService(
                root=root, data_dir=data_dir,
                registry_path=root / "config" / "agents.json",
                session_id="benchmark")
            results.append(_measure(
                "task_execute", "对话任务执行（只读）",
                task_iterations,
                lambda i: service.handle_text(
                    "查看项目结构", source="benchmark")))

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "seed": {"memory_items": memory_items,
                 "knowledge_items": knowledge_items},
        "results": results,
        "total_errors": sum(r["errors"] for r in results),
        "note": "隔离临时数据测量，不污染现网；任务执行为只读工具，"
                "含子进程启动开销。",
    }


def save_benchmark(data_dir: Path, result: dict) -> Path:
    """原子保存基准结果到 data/benchmark.json（仪表盘读取）。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / BENCHMARK_FILENAME
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    os.replace(tmp, target)
    return target


def collect_benchmark(data_dir: Path) -> dict:
    """仪表盘只读读取最近基准；缺失/损坏优雅降级，不创建文件。"""
    path = Path(data_dir) / BENCHMARK_FILENAME
    if not path.is_file():
        return {"available": False, "results": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) \
                or not isinstance(data.get("results"), list):
            raise ValueError("benchmark shape invalid")
    except (OSError, ValueError) as exc:
        return {"available": False, "results": [],
                "error": type(exc).__name__}
    return {"available": True, **data}


def format_benchmark(result: dict) -> str:
    lines = ["平台性能基准（隔离数据，离线零成本）",
             f"种子：记忆 {result['seed']['memory_items']} 条 · "
             f"知识 {result['seed']['knowledge_items']} 条"]
    for row in result["results"]:
        lines.append(
            f"- {row['label']}（{row['name']}）："
            f"{row['iterations']} 次 · p50 {row['p50_ms']} ms · "
            f"p95 {row['p95_ms']} ms · max {row['max_ms']} ms · "
            f"{row['ops_per_sec']} ops/s"
            + (f" · 错误 {row['errors']}" if row["errors"] else ""))
    lines.append(result["note"])
    return "\n".join(lines)
