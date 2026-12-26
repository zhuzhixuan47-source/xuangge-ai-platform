"""混合检索质量评估：标注集召回率基准（全本地、零成本）。

- 指标：Recall@K / Precision@K / MRR / nDCG@K，纯函数可复算。
- 标注：每条查询给出相关引用 ID（``knowledge:<doc_id>`` /
  ``memory:<memory_id>``）及可选分级相关度（默认 1）。
- 对比三模式：关键词（知识库 FTS/LIKE）、语义（知识库 TF-IDF）、
  混合（知识库+长期记忆语义）。关键词/语义模式召不回记忆
  标注属口径事实，报告如实呈现，不掩盖。
- 合成基准：内置中英混合小语料+标注查询，临时目录构建，
  不碰真实 data/、不联网、不启动 Listener/SCM。
- 评估只读（R4）：记忆召回走 read_only 模式，不 purge 过期、
  不刷 access_count/last_accessed_at；知识/记忆语义索引
  构建一次缓存复用，标注集与 ranking 迭代均封顶。
"""
from __future__ import annotations

import itertools
import math
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

MAX_CASES = 100
MAX_QUERY_CHARS = 500
MAX_RELEVANT_PER_CASE = 50
DEFAULT_KS = (1, 3, 5, 10)


@dataclass(frozen=True)
class EvalCase:
    query: str
    relevant: tuple[tuple[str, float], ...]  # (ref_id, grade)

    def __post_init__(self) -> None:
        # 直构造同样复验（与 make_case 同口径），规范化后冻结。
        if not isinstance(self.query, str) \
                or not self.query.strip() \
                or len(self.query) > MAX_QUERY_CHARS:
            raise ValueError(
                "query must be a bounded non-empty string")
        if not isinstance(self.relevant, (list, tuple)) \
                or not self.relevant \
                or len(self.relevant) > MAX_RELEVANT_PER_CASE:
            raise ValueError(
                f"relevant must hold 1..{MAX_RELEVANT_PER_CASE} refs")
        cleaned: dict[str, float] = {}
        for item in self.relevant:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError(
                    "relevant entries must be (ref_id, grade)")
            ref, grade = item
            if not isinstance(ref, str) or not ref.strip() \
                    or len(ref) > 200 \
                    or any(ord(c) < 32 for c in ref):
                raise ValueError(
                    "relevant ref_id must be bounded string")
            if isinstance(grade, bool) or not isinstance(
                    grade, (int, float)) \
                    or not math.isfinite(grade) \
                    or not 0 < grade <= 10:
                raise ValueError(
                    "relevance grade must be within (0, 10]")
            key = ref.strip()
            if key in cleaned:
                raise ValueError("relevant contains duplicate ref_id")
            cleaned[key] = float(grade)
        object.__setattr__(self, "query", self.query.strip())
        object.__setattr__(
            self, "relevant", tuple(sorted(cleaned.items())))

    def relevant_map(self) -> dict[str, float]:
        return dict(self.relevant)


def _validate_ks(ks: Sequence[int]) -> tuple[int, ...]:
    if isinstance(ks, (str, bytes)) or not isinstance(
            ks, (list, tuple)) or not ks or len(ks) > 10:
        raise ValueError("ks must be a non-empty list of ints")
    cleaned = []
    for k in ks:
        if type(k) is not int or not 1 <= k <= 50:
            raise ValueError("each k must be within [1, 50]")
        if k not in cleaned:
            cleaned.append(k)
    return tuple(sorted(cleaned))


def make_case(query: Any, relevant: Any) -> EvalCase:
    """校验并构造一条标注用例；relevant 为 {ref_id: grade} 或
    ref_id 列表（grade 默认 1）。"""
    if not isinstance(query, str) or not query.strip() \
            or len(query) > MAX_QUERY_CHARS:
        raise ValueError("query must be a bounded non-empty string")
    if isinstance(relevant, dict):
        items = list(relevant.items())
    elif isinstance(relevant, (list, tuple)):
        items = [(ref, 1.0) for ref in relevant]
    else:
        raise ValueError("relevant must be a dict or list of ref_ids")
    if not items or len(items) > MAX_RELEVANT_PER_CASE:
        raise ValueError(
            f"relevant must hold 1..{MAX_RELEVANT_PER_CASE} refs")
    cleaned: dict[str, float] = {}
    for ref, grade in items:
        if not isinstance(ref, str) or not ref.strip() \
                or len(ref) > 200 or any(ord(c) < 32 for c in ref):
            raise ValueError("relevant ref_id must be bounded string")
        if isinstance(grade, bool) or not isinstance(
                grade, (int, float)) or not math.isfinite(grade) \
                or not 0 < grade <= 10:
            raise ValueError("relevance grade must be within (0, 10]")
        cleaned[ref.strip()] = float(grade)
    return EvalCase(query=query.strip(),
                    relevant=tuple(sorted(cleaned.items())))


def make_cases(raw: Any) -> list[EvalCase]:
    if not isinstance(raw, (list, tuple)) or not raw \
            or len(raw) > MAX_CASES:
        raise ValueError(f"cases must hold 1..{MAX_CASES} entries")
    cases = []
    for entry in raw:
        if isinstance(entry, EvalCase):
            # 复验：防 frozen 绕过（object.__setattr__ 篡改）。
            cases.append(EvalCase(query=entry.query,
                                  relevant=entry.relevant))
        elif isinstance(entry, dict):
            cases.append(make_case(entry.get("query"),
                                   entry.get("relevant")))
        else:
            raise ValueError("each case must be an object")
    return cases


# ------------------------------------------------------------ 指标
MAX_RANKING_SCAN = 1000


def _clean_ranking(ranking: Iterable[Any]) -> list[str]:
    """ranking 迭代封顶：最多扫描 1000 项、保留 50 个有效引用。"""
    seen: list[str] = []
    if ranking is None or isinstance(ranking, (str, bytes, dict)):
        return seen
    try:
        iterator = iter(ranking)
    except TypeError:
        return seen
    for ref in itertools.islice(iterator, MAX_RANKING_SCAN):
        if isinstance(ref, str) and ref.strip() \
                and len(ref) <= 200 \
                and not any(ord(c) < 32 for c in ref) \
                and ref not in seen:
            seen.append(ref)
            if len(seen) >= 50:
                break
    return seen


def recall_at_k(ranking: Sequence[str], relevant: dict, k: int) -> float:
    if not relevant:
        return 0.0
    hits = sum(1 for ref in _clean_ranking(ranking)[:k]
               if ref in relevant)
    return round(hits / len(relevant), 6)


def precision_at_k(ranking: Sequence[str], relevant: dict,
                   k: int) -> float:
    hits = sum(1 for ref in _clean_ranking(ranking)[:k]
               if ref in relevant)
    return round(hits / k, 6)


def reciprocal_rank(ranking: Sequence[str], relevant: dict) -> float:
    for index, ref in enumerate(_clean_ranking(ranking), 1):
        if ref in relevant:
            return round(1.0 / index, 6)
    return 0.0


def ndcg_at_k(ranking: Sequence[str], relevant: dict, k: int) -> float:
    gains = [float(relevant.get(ref, 0.0))
             for ref in _clean_ranking(ranking)[:k]]
    dcg = sum(gain / math.log2(index + 2)
              for index, gain in enumerate(gains))
    ideal = sorted((float(g) for g in relevant.values()),
                   reverse=True)[:k]
    idcg = sum(gain / math.log2(index + 2)
               for index, gain in enumerate(ideal))
    return round(dcg / idcg, 6) if idcg > 0 else 0.0


def evaluate_rankings(cases: Sequence[EvalCase],
                      rankings: Sequence[Sequence[str]],
                      ks: Sequence[int] = DEFAULT_KS) -> dict:
    """给定每条查询的排序结果（ref_id 列表）算平均指标。"""
    if isinstance(cases, (str, bytes, dict)) \
            or not isinstance(cases, (list, tuple)):
        raise ValueError("cases must be a list")
    cases = make_cases(list(cases))
    ks = _validate_ks(ks)
    if isinstance(rankings, (str, bytes, dict)) \
            or not isinstance(rankings, (list, tuple)) \
            or len(rankings) != len(cases):
        raise ValueError("rankings must align with cases")
    per_query = []
    for case, ranking in zip(cases, rankings):
        relevant = case.relevant_map()
        ranked = _clean_ranking(ranking)
        entry: dict[str, Any] = {
            "query": case.query,
            "relevant_total": len(relevant),
            "returned": ranked,
            "mrr": reciprocal_rank(ranked, relevant),
            "missed": sorted(set(relevant) - set(ranked[:max(ks)])),
        }
        for k in ks:
            entry[f"recall@{k}"] = recall_at_k(ranked, relevant, k)
            entry[f"precision@{k}"] = precision_at_k(
                ranked, relevant, k)
            entry[f"ndcg@{k}"] = ndcg_at_k(ranked, relevant, k)
        per_query.append(entry)
    summary: dict[str, float] = {
        "mrr": round(sum(e["mrr"] for e in per_query)
                     / len(per_query), 6)}
    for k in ks:
        for metric in ("recall", "precision", "ndcg"):
            key = f"{metric}@{k}"
            summary[key] = round(
                sum(e[key] for e in per_query) / len(per_query), 6)
    return {"queries": len(cases), "ks": list(ks),
            "metrics": summary, "per_query": per_query}


class _ReadOnlyMemoryProxy:
    """评估只读代理：强制记忆召回 read_only=True。

    底层 store 不支持 read_only 时抛错（该模式 degraded），
    绝不降级为会 purge/刷访问计数的普通召回。
    """

    def __init__(self, store: Any):
        self._store = store

    def semantic_recall(self, *args: Any, **kwargs: Any):
        kwargs["read_only"] = True
        return self._store.semantic_recall(*args, **kwargs)

    def recall(self, *args: Any, **kwargs: Any):
        kwargs["read_only"] = True
        return self._store.recall(*args, **kwargs)


# ------------------------------------------------------------ 三模式
def evaluate_retrieval(cases: Any, *, knowledge_base: Any = None,
                       memory_store: Any = None,
                       ks: Sequence[int] = DEFAULT_KS,
                       namespace: str | None = "shared") -> dict:
    """关键词/语义/混合三模式对比（同一标注集、同一 K）。

    任一模式不可用（来源缺失/抛错）该模式指标按空结果计并
    在报告标注 degraded，不拖垮整体评估。
    """
    cases = make_cases(cases)
    if memory_store is not None:
        memory_store = _ReadOnlyMemoryProxy(memory_store)
    ks = _validate_ks(ks)
    depth = max(ks)
    modes: dict[str, dict] = {}

    def _run(name: str, fetch) -> None:
        rankings, degraded = [], False
        for case in cases:
            try:
                rankings.append(fetch(case.query))
            except Exception:
                degraded = True
                rankings.append([])
        report = evaluate_rankings(cases, rankings, ks)
        report["degraded"] = degraded
        modes[name] = report

    if knowledge_base is not None:
        _run("keyword", lambda q: [
            hit.ref_id for hit in knowledge_base.search(
                q, limit=depth)])
        _run("semantic", lambda q: [
            hit.ref_id for hit in knowledge_base.semantic_search(
                q, limit=depth)])
    if knowledge_base is not None or memory_store is not None:
        def _hybrid(query: str) -> list[str]:
            # 本地合并（不走 hybrid_search 的吞错降级）：任一
            # 来源抛错如实标 degraded；记忆经只读代理召回，
            # 不 purge/不刷访问计数。排序口径与 hybrid_search
            # 一致（score 降序）。
            merged: list[tuple[float, str, str, str]] = []
            if knowledge_base is not None:
                try:
                    found = knowledge_base.semantic_search(
                        query, limit=depth, include_history=False)
                except TypeError:
                    found = knowledge_base.semantic_search(
                        query, limit=depth)
                for hit in found:
                    merged.append((
                        -float(hit.score), "knowledge",
                        str(getattr(hit, "title", "")),
                        getattr(hit, "ref_id", "")
                        or f"knowledge:{hit.doc_id}"))
            if memory_store is not None:
                for record in memory_store.semantic_recall(
                        query, limit=depth, namespace=namespace):
                    merged.append((
                        -float(record.score), "memory",
                        " ".join(record.content.split())[:60],
                        f"memory:{record.memory_id}"))
            merged.sort()
            return [ref for _neg, _kind, _title, ref
                    in merged[:depth]]

        _run("hybrid", _hybrid)
    best = None
    if modes:
        top_k = max(ks)
        best = max(modes, key=lambda name: (
            modes[name]["metrics"][f"recall@{top_k}"],
            modes[name]["metrics"]["mrr"], name))
    return {
        "queries": len(cases), "ks": list(ks), "modes": modes,
        "best_mode_by_recall": best,
        "note": "关键词/语义模式只召知识库，记忆标注只有混合"
                "模式可召回；指标为本地标注集口径，非线上效果保证",
    }


# ------------------------------------------------------------ 合成基准
_SAMPLE_DOCS = (
    ("docs/guardian.md", "Guardian 授权设计",
     "Guardian 通过命名管道做身份握手，校验服务 SID，未授权连接"
     "一律拒绝，审计哈希链记录每次派发与授权结果。"),
    ("docs/approval.md", "写操作审批门",
     "写文件必须走审批门：提交 diff 预览，人工批准后一次性执行"
     "并审计；始终允许仅限项目内小文本，密钥路径永远拒绝。"),
    ("docs/paper.md", "模拟盘与回测",
     "纸面账户模拟交易，策略回测统计收益、最大回撤与胜率，"
     "paper trading backtest 不接真实交易所，实盘须单独批准。"),
    ("docs/backup.md", "备份签名与恢复",
     "备份包 HMAC 签名防篡改，恢复前强制验签；可选口令加密"
     "导出，错误口令直接拒绝，恢复前自动备份当前数据。"),
    ("docs/scheduler.md", "定时调度与心跳",
     "调度器按间隔或每日时间触发只读任务，心跳记录最近运行，"
     "长时间未运行产生告警，任务原子认领防重复执行。"),
    ("docs/cooking.md", "家常菜谱",
     "番茄炒鸡蛋先炒鸡蛋再下番茄，少许盐与糖提鲜，配米饭。"),
)
_SAMPLE_MEMORIES = (
    ("上次巡检发现审批队列有待处理写请求，已提醒 Cameron 批准",
     ["approval"], 0.9),
    ("量化回测参数不要过拟合，样本外验证衰减明显就降仓位",
     ["quant"], 0.8),
    ("控制台手机端详情抽屉已上线，任务与审批点开看详情",
     ["console"], 0.7),
)


def evaluate_sample_benchmark(
        ks: Sequence[int] = DEFAULT_KS) -> dict:
    """合成语料基准：临时目录构建知识库+记忆，标注查询评估。

    确定性、离线、零成本；不碰真实 data/。返回三模式报告，
    附语料规模与每条查询的标注引用，便于复算。
    """
    from .agent_core import AgentMemoryStore
    from .knowledge_base import KnowledgeBase

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        kb = KnowledgeBase(base / "knowledge.sqlite3")
        doc_ids = {}
        for source, title, content in _SAMPLE_DOCS:
            doc_ids[source] = kb.add_document(
                title=title, source_label=source, content=content)
        memory = AgentMemoryStore(base / "agent_memory.sqlite3")
        memory_ids = []
        for content, tags, importance in _SAMPLE_MEMORIES:
            record = memory.remember(
                content, tags=tags, importance=importance,
                source="benchmark")
            memory_ids.append(record.memory_id)
        cases = [
            make_case("命名管道身份校验拒绝未授权连接", {
                f"knowledge:{doc_ids['docs/guardian.md']}": 2}),
            make_case("写文件审批批准流程", {
                f"knowledge:{doc_ids['docs/approval.md']}": 2,
                f"memory:{memory_ids[0]}": 1}),
            make_case("paper trading backtest 回撤胜率", {
                f"knowledge:{doc_ids['docs/paper.md']}": 2,
                f"memory:{memory_ids[1]}": 1}),
            make_case("备份验签恢复口令加密", {
                f"knowledge:{doc_ids['docs/backup.md']}": 2}),
            make_case("定时任务心跳告警防重复执行", {
                f"knowledge:{doc_ids['docs/scheduler.md']}": 2}),
            make_case("番茄炒鸡蛋怎么做", {
                f"knowledge:{doc_ids['docs/cooking.md']}": 2}),
        ]
        report = evaluate_retrieval(
            cases, knowledge_base=kb, memory_store=memory, ks=ks)
    report["benchmark"] = "synthetic_sample"
    report["corpus"] = {"documents": len(_SAMPLE_DOCS),
                        "memories": len(_SAMPLE_MEMORIES)}
    return report
