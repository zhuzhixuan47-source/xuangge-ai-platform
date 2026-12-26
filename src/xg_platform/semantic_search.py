"""本地语义检索：TF-IDF + 字符 n-gram 向量（纯标准库，零成本）。

- 特征：英文词 + 英文字符三元组（容忍词形变化/拼写差异）、
  中文单字 + 双字组 + 三字组（无分词器也能近似语义相似）。
- TF-IDF 加权、L2 归一化、余弦相似度排序；语料与特征数有界，
  坏输入降级为空结果，绝不崩溃、绝不联网。
- 规则摘要（句子按关键词频+位置打分）与关键词标签提取，
  供知识入库自动摘要/打标。
- 混合召回：知识库语义命中 + 长期记忆语义命中统一排序，
  每条带来源引用；记忆命名空间隔离由记忆层自身保证。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

MAX_DOCS = 500
MAX_TEXT_CHARS = 4_000
MAX_FEATURES_PER_DOC = 800
MAX_VOCAB = 60_000
MAX_TOTAL_CHARS = 1_000_000
MAX_QUERY_CHARS = 2_000

_WORD_RE = re.compile(r"[a-z][a-z0-9_]{1,31}|[0-9]+(?:\.[0-9]+)?")
_HAN_RUN_RE = re.compile(r"[一-鿿]+")
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")

_EN_STOP = frozenset(
    "the a an and or of to in is are was were be been for on with as at "
    "by it this that from not no yes if then than so such into over "
    "under about can could should would will may might do does did "
    "have has had i you he she we they my your his her our their me "
    "him us them what which who when where why how all any each more "
    "most other some only own same too very just also".split())
_ZH_STOP = frozenset(
    "的 了 是 在 和 与 及 或 也 都 就 而 但 被 把 让 给 对 从 到 中 "
    "上 下 里 后 前 时 个 这 那 有 无 不 没 很 更 最 还 又 再 已 将 "
    "会 能 可 要 之 其 此 彼 我 你 他 她 我们 你们 他们 自己 什么 "
    "怎么 为什么 如何 哪些 这个 那个 一个 一些 以及 或者 但是 "
    "因为 所以 如果 然后 之后 之前 同时 其中 通过 进行 使用".split())


def _features(text: str) -> Counter:
    """文本 -> 特征计数（词 + 字符 n-gram），有界。"""
    if not isinstance(text, str) or not text:
        return Counter()
    text = text[:MAX_TEXT_CHARS].casefold()
    counts: Counter = Counter()
    for word in _WORD_RE.findall(text):
        if word not in _EN_STOP:
            counts[f"w:{word}"] += 1
        padded = f"#{word}#"
        for i in range(len(padded) - 2):
            counts[f"g:{padded[i:i + 3]}"] += 1
    for run in _HAN_RUN_RE.findall(text):
        for ch in run:
            if ch not in _ZH_STOP:
                counts[f"c:{ch}"] += 1
        for n in (2, 3):
            for i in range(len(run) - n + 1):
                gram = run[i:i + n]
                if gram not in _ZH_STOP:
                    counts[f"n{n}:{gram}"] += 1
    if len(counts) > MAX_FEATURES_PER_DOC:
        counts = Counter(dict(counts.most_common(MAX_FEATURES_PER_DOC)))
    return counts


class TfidfIndex:
    """有界 TF-IDF 索引：build 一次，cosine 查询多次。"""

    def __init__(self, documents: Sequence[tuple[Any, str]]):
        docs = []
        total_chars = 0
        for item in documents:
            if len(docs) >= MAX_DOCS or total_chars >= MAX_TOTAL_CHARS:
                break
            try:
                doc_id, text = item
            except (TypeError, ValueError):
                continue
            text = text[:MAX_TEXT_CHARS] if isinstance(text, str) else ""
            total_chars += len(text)
            docs.append((doc_id, text))
        self.ids: list[Any] = []
        raw: list[Counter] = []
        df: Counter = Counter()
        for doc_id, text in docs:
            feats = _features(text if isinstance(text, str) else "")
            self.ids.append(doc_id)
            raw.append(feats)
            for feat in feats:
                df[feat] += 1
        total = max(len(docs), 1)
        if len(df) > MAX_VOCAB:
            # Keep highest-df features (most shared = most useful);
            # bounds memory regardless of corpus diversity.
            df = Counter(dict(df.most_common(MAX_VOCAB)))
        self._idf = {
            feat: math.log((total + 1) / (count + 1)) + 1.0
            for feat, count in df.items()}
        self._vectors = [self._vectorize(feats) for feats in raw]

    def _vectorize(self, feats: Counter) -> dict[str, float]:
        vec: dict[str, float] = {}
        for feat, count in feats.items():
            idf = self._idf.get(feat)
            if idf is None:
                continue
            vec[feat] = (1.0 + math.log(count)) * idf
        norm = math.sqrt(sum(v * v for v in vec.values()))
        if norm <= 0:
            return {}
        return {feat: value / norm for feat, value in vec.items()}

    def query(self, text: str, *, limit: int = 5,
              min_score: float = 0.0) -> list[tuple[Any, float]]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if isinstance(min_score, bool) or not isinstance(
                min_score, (int, float)) or not math.isfinite(min_score):
            raise ValueError("min_score must be a finite number")
        if not isinstance(text, str) or not text.strip():
            return []
        qvec = self._vectorize(_features(text[:MAX_QUERY_CHARS]))
        if not qvec:
            return []
        scored: list[tuple[Any, float]] = []
        for doc_id, vec in zip(self.ids, self._vectors):
            if not vec:
                continue
            # 遍历较小的一侧做点积。
            if len(qvec) <= len(vec):
                score = sum(w * vec.get(f, 0.0)
                            for f, w in qvec.items())
            else:
                score = sum(w * qvec.get(f, 0.0)
                            for f, w in vec.items())
            if score > min_score and math.isfinite(score):
                scored.append((doc_id, round(float(score), 6)))
        scored.sort(key=lambda item: (-item[1], str(item[0])))
        return scored[:limit]

    def similar_to(self, doc_id: Any, *, limit: int = 5,
                   min_score: float = 0.0) -> list[tuple[Any, float]]:
        """与已索引文档最相似的其他文档（相关推荐）。"""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be within [1, 50]")
        if isinstance(min_score, bool) or not isinstance(
                min_score, (int, float)) or not math.isfinite(min_score):
            raise ValueError("min_score must be a finite number")
        try:
            position = self.ids.index(doc_id)
        except ValueError:
            return []
        base = self._vectors[position]
        if not base:
            return []
        scored: list[tuple[Any, float]] = []
        for other_id, vec in zip(self.ids, self._vectors):
            if other_id == doc_id or not vec:
                continue
            if len(base) <= len(vec):
                score = sum(w * vec.get(f, 0.0)
                            for f, w in base.items())
            else:
                score = sum(w * base.get(f, 0.0)
                            for f, w in vec.items())
            if score > min_score and math.isfinite(score):
                scored.append((other_id, round(float(score), 6)))
        scored.sort(key=lambda item: (-item[1], str(item[0])))
        return scored[:limit]


# ------------------------------------------------------------ 摘要/标签
def extract_keywords(text: str, *, limit: int = 8) -> list[str]:
    """规则关键词：英文词频 + 中文双字组频次，去停用词。"""
    if type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError("limit must be within [1, 30]")
    if not isinstance(text, str) or not text.strip():
        return []
    text = text[:MAX_TEXT_CHARS].casefold()
    counts: Counter = Counter()
    for word in _WORD_RE.findall(text):
        if word not in _EN_STOP and len(word) >= 3:
            counts[word] += 1
    for run in _HAN_RUN_RE.findall(text):
        for i in range(len(run) - 1):
            gram = run[i:i + 2]
            if gram not in _ZH_STOP and not any(
                    ch in _ZH_STOP for ch in gram):
                counts[gram] += 1
    ranked = sorted(counts.items(),
                    key=lambda item: (-item[1], item[0]))
    return [word for word, _ in ranked[:limit]]


def summarize_text(text: str, *, max_chars: int = 300) -> str:
    """抽取式规则摘要：句子按关键词覆盖+位置打分，原序拼回。"""
    if type(max_chars) is not int or not 50 <= max_chars <= 2_000:
        raise ValueError("max_chars must be within [50, 2000]")
    if not isinstance(text, str) or not text.strip():
        return ""
    cleaned = " ".join(text[:MAX_TEXT_CHARS * 5].split())
    if len(cleaned) <= max_chars:
        return cleaned
    sentences = [s.strip() for s in _SENTENCE_RE.findall(cleaned)
                 if len(s.strip()) >= 8]
    if not sentences:
        return cleaned[:max_chars]
    keywords = set(extract_keywords(cleaned, limit=20))
    scored: list[tuple[float, int, str]] = []
    for index, sentence in enumerate(sentences[:200]):
        lowered = sentence.casefold()
        hits = sum(1 for word in keywords if word in lowered)
        position_bonus = 1.0 / (1.0 + index * 0.35)
        length_penalty = 1.0 if len(sentence) <= 160 else 0.6
        score = (hits + position_bonus) * length_penalty
        scored.append((score, index, sentence))
    picked: list[tuple[int, str]] = []
    used = 0
    for _, index, sentence in sorted(
            scored, key=lambda item: -item[0]):
        if used + len(sentence) > max_chars and picked:
            continue
        picked.append((index, sentence))
        used += len(sentence)
        if used >= max_chars:
            break
    picked.sort()
    return "".join(sentence for _, sentence in picked)[:max_chars]


# ------------------------------------------------------------ 混合召回
@dataclass(frozen=True)
class HybridHit:
    kind: str  # "knowledge" | "memory"
    title: str
    source: str
    snippet: str
    score: float
    tags: tuple[str, ...] = field(default_factory=tuple)
    ref_id: str = ""  # knowledge:<doc_id> | memory:<memory_id>
    version: int | None = None
    is_current: bool | None = None

    def citation(self, index: int) -> str:
        label = "知识库" if self.kind == "knowledge" else "长期记忆"
        version = ""
        if self.version is not None:
            version = f" v{self.version}"
            if self.is_current is False:
                version += "（历史版）"
        return (f"[{index}]（{label}）{self.title or '（无标题）'} — "
                f"{self.source}{version}")

    def to_dict(self) -> dict:
        return {"kind": self.kind, "title": self.title,
                "source": self.source, "snippet": self.snippet,
                "score": self.score, "tags": list(self.tags),
                "ref_id": self.ref_id, "version": self.version,
                "is_current": self.is_current}


def hybrid_search(query: str, *, knowledge_base: Any = None,
                  memory_store: Any = None, limit: int = 5,
                  namespace: str | None = "shared",
                  include_history: bool = False) -> list[HybridHit]:
    """知识库 + 长期记忆语义混合召回，统一按相似度排序。

    任一来源缺失/损坏/抛错只降级该来源，不拖垮整体；
    记忆命名空间隔离由 memory_store.semantic_recall 保证；
    知识默认只召当前版，历史版须显式 include_history。
    每条带 ref_id（knowledge:<id>/memory:<id>）供引用溯源
    与检索质量评估对齐标注。
    """
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be within [1, 50]")
    if type(include_history) is not bool:
        raise ValueError("include_history must be bool")
    if not isinstance(query, str) or not query.strip():
        return []
    hits: list[HybridHit] = []
    if knowledge_base is not None:
        try:
            try:
                found = knowledge_base.semantic_search(
                    query, limit=limit,
                    include_history=include_history)
            except TypeError:
                # 旧接口替身/外部实现不支持历史参数时降级调用。
                found = knowledge_base.semantic_search(
                    query, limit=limit)
            for hit in found:
                hits.append(HybridHit(
                    kind="knowledge", title=hit.title,
                    source=hit.source, snippet=hit.snippet[:500],
                    score=float(hit.score),
                    tags=tuple(getattr(hit, "tags", ()) or ()),
                    ref_id=getattr(hit, "ref_id", "")
                    or f"knowledge:{hit.doc_id}",
                    version=getattr(hit, "version", None),
                    is_current=getattr(hit, "is_current", None)))
        except Exception:
            pass  # 降级：知识来源不可用不影响记忆召回
    if memory_store is not None:
        try:
            records = memory_store.semantic_recall(
                query, limit=limit, namespace=namespace)
            for record in records:
                hits.append(HybridHit(
                    kind="memory",
                    title=" ".join(record.content.split())[:60],
                    source=f"记忆/{record.namespace}",
                    snippet=record.content[:500],
                    score=float(record.score),
                    tags=tuple(record.tags),
                    ref_id=f"memory:{record.memory_id}"))
        except Exception:
            pass
    hits.sort(key=lambda hit: (-hit.score, hit.kind, hit.title))
    return hits[:limit]
