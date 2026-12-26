"""内置受信插件处理器：文本分析增强（纯计算、只读、零文件/网络）。

情感分析用本地中英情感词典 + 简单否定翻转，抽取式摘要用词频
打分选句——规则/Mock 层能力，零成本离线，不冒充模型理解。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

MAX_TEXT_CHARS = 4096
MAX_SUMMARY_SENTENCES = 10

_POSITIVE_ZH = (
    "好", "棒", "优秀", "出色", "满意", "喜欢", "开心", "高兴", "成功",
    "顺利", "稳定", "可靠", "强大", "方便", "快速", "清晰", "漂亮",
    "不错", "很好", "非常好", "推荐", "值得", "进步", "提升", "安全",
    "放心", "惊喜", "完美", "流畅", "便宜", "实惠", "专业", "贴心",
)
_NEGATIVE_ZH = (
    "差", "糟糕", "失望", "讨厌", "生气", "失败", "错误", "故障", "卡顿",
    "缓慢", "混乱", "难用", "危险", "风险", "亏损", "下跌", "崩溃",
    "垃圾", "坑", "贵", "麻烦", "问题", "异常", "警告", "严重", "不满",
    "后悔", "骗", "假", "坏", "慢", "乱", "烦",
)
_POSITIVE_EN = frozenset({
    "good", "great", "excellent", "happy", "love", "like", "success",
    "successful", "stable", "reliable", "fast", "clear", "beautiful",
    "recommend", "perfect", "smooth", "safe", "amazing", "awesome",
    "best", "nice", "wonderful", "pleased", "satisfied", "win",
})
_NEGATIVE_EN = frozenset({
    "bad", "terrible", "awful", "hate", "fail", "failed", "failure",
    "error", "slow", "dangerous", "risk", "loss", "crash", "broken",
    "worst", "poor", "disappointed", "angry", "problem", "warning",
    "expensive", "difficult", "wrong", "bug", "down",
})
_NEGATIONS = ("不", "没", "无", "未", "别", "not", "no", "never", "n't")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_'-]*")
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _require_text(arguments: dict[str, Any], keys: set) -> str:
    if not isinstance(arguments, dict) or set(arguments) != keys:
        raise ValueError(f"requires exactly {sorted(keys)}")
    text = arguments.get("text")
    if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
        raise ValueError("text must be a string within the input limit")
    return text


def _negated(text: str, start: int) -> bool:
    window = text[max(0, start - 4):start].casefold()
    return any(neg in window for neg in _NEGATIONS)


def sentiment(arguments: dict[str, Any]) -> str:
    """情感分析：词典命中计数 + 否定翻转，分数 -1..1（纯计算）。"""
    text = _require_text(arguments, {"text"})
    positive: Counter[str] = Counter()
    negative: Counter[str] = Counter()
    lowered = text.casefold()
    for word in _POSITIVE_ZH:
        for match in re.finditer(re.escape(word), text):
            target = negative if _negated(text, match.start()) else positive
            target[word] += 1
    for word in _NEGATIVE_ZH:
        for match in re.finditer(re.escape(word), text):
            target = positive if _negated(text, match.start()) else negative
            target[word] += 1
    for match in _WORD_RE.finditer(lowered):
        word = match.group(0)
        if word in _POSITIVE_EN:
            target = negative if _negated(
                lowered, match.start()) else positive
            target[word] += 1
        elif word in _NEGATIVE_EN:
            target = positive if _negated(
                lowered, match.start()) else negative
            target[word] += 1
    pos_total = sum(positive.values())
    neg_total = sum(negative.values())
    total = pos_total + neg_total
    score = round((pos_total - neg_total) / total, 4) if total else 0.0
    label = "positive" if score > 0.15 else (
        "negative" if score < -0.15 else "neutral")
    payload = {
        "tool": "text.sentiment",
        "label": label,
        "score": score,
        "positive_hits": pos_total,
        "negative_hits": neg_total,
        "positive_terms": [w for w, _ in positive.most_common(10)],
        "negative_terms": [w for w, _ in negative.most_common(10)],
        "method": "local lexicon with negation flip (rule-based)",
    }
    return json.dumps(payload, ensure_ascii=False)


def summarize(arguments: dict[str, Any]) -> str:
    """抽取式摘要：词频打分选句、保持原文顺序（纯计算）。"""
    text = _require_text(arguments, {"text", "max_sentences"})
    limit = arguments.get("max_sentences")
    if type(limit) is not int \
            or not 1 <= limit <= MAX_SUMMARY_SENTENCES:
        raise ValueError(
            f"max_sentences must be an integer 1..{MAX_SUMMARY_SENTENCES}")
    sentences = [s.strip() for s in _SENTENCE_RE.findall(text)
                 if len(s.strip()) >= 4]
    if not sentences:
        payload = {"tool": "text.summarize", "summary": "",
                   "sentences_total": 0, "sentences_kept": 0}
        return json.dumps(payload, ensure_ascii=False)
    freq: Counter[str] = Counter()
    for word in _WORD_RE.findall(text.casefold()):
        if len(word) >= 3:
            freq[word] += 1
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        for index in range(len(run) - 1):
            freq[run[index:index + 2]] += 1

    def score(sentence: str) -> float:
        terms = [w for w in _WORD_RE.findall(sentence.casefold())
                 if len(w) >= 3]
        terms += [sentence[i:i + 2]
                  for i in range(len(sentence) - 1)
                  if _CJK_RE.match(sentence[i])
                  and _CJK_RE.match(sentence[i + 1])]
        if not terms:
            return 0.0
        return sum(freq[t] for t in terms) / (len(terms) ** 0.5)

    ranked = sorted(range(len(sentences)),
                    key=lambda i: (-score(sentences[i]), i))
    keep = sorted(ranked[:min(limit, len(sentences))])
    summary = "".join(
        sentences[i] if sentences[i][-1:] in "。！？!?；;"
        else sentences[i] + "。" for i in keep)
    payload = {
        "tool": "text.summarize",
        "summary": summary,
        "sentences_total": len(sentences),
        "sentences_kept": len(keep),
        "method": "extractive term-frequency scoring (rule-based)",
    }
    return json.dumps(payload, ensure_ascii=False)
