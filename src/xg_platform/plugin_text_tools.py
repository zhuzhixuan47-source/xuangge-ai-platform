"""内置受信插件处理器：文本处理（纯计算、只读、零网络/文件访问）。

插件清单（plugins/*.json）只能引用本模块这类平台内置、经审计的
处理器键（见 plugins.BUILTIN_PLUGIN_HANDLERS），不能声明任意代码
路径——插件扩展的是工具定义，不是代码执行面。处理器在隔离子
进程中经 ToolGateway 一次性票据+审计执行，输入上限由网关 schema
校验（字符串 ≤4096 字符）与本模块二次校验共同保证。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

MAX_TEXT_CHARS = 4096
MAX_KEYWORDS = 20

_CJK_RE = re.compile(r"[一-鿿]")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_'-]*")
_SENTENCE_RE = re.compile(r"[。！？!?；;]+")
# 中文停用字：bigram 两端均为停用字时丢弃，降低虚词噪声。
_CJK_STOP = frozenset("的了是在和与及或也都就而但被把让从到对为于之其这那有无不没很更最已将要会能可")
_EN_STOP = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are",
    "was", "were", "has", "have", "had", "not", "but", "all",
    "can", "will", "would", "there", "their", "what", "when",
    "which", "into", "than", "then", "them", "they", "been",
})


def _require_text(arguments: dict[str, Any]) -> str:
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    text = arguments.get("text")
    if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
        raise ValueError("text must be a string within the input limit")
    return text


def word_count(arguments: dict[str, Any]) -> str:
    """字数统计：字符/汉字/英文词/行/句计数（纯计算）。"""
    if set(arguments) != {"text"}:
        raise ValueError("word_count requires exactly {text}")
    text = _require_text(arguments)
    payload = {
        "tool": "text.word_count",
        "chars": len(text),
        "chars_no_whitespace": len(re.sub(r"\s", "", text)),
        "cjk_chars": len(_CJK_RE.findall(text)),
        "latin_words": len(_WORD_RE.findall(text)),
        "lines": text.count("\n") + 1 if text else 0,
        "sentences": len([s for s in _SENTENCE_RE.split(text)
                           if s.strip()]),
    }
    return json.dumps(payload, ensure_ascii=False)


def keywords(arguments: dict[str, Any]) -> str:
    """关键词提取：英文词频 + 中文 bigram 词频（纯计算）。"""
    if set(arguments) != {"text", "limit"}:
        raise ValueError("keywords requires exactly {text, limit}")
    text = _require_text(arguments)
    limit = arguments.get("limit")
    if type(limit) is not int or not 1 <= limit <= MAX_KEYWORDS:
        raise ValueError(f"limit must be an integer 1..{MAX_KEYWORDS}")
    counter: Counter[str] = Counter()
    for word in _WORD_RE.findall(text):
        lowered = word.casefold()
        if len(lowered) >= 3 and lowered not in _EN_STOP:
            counter[lowered] += 1
    cjk_runs = re.findall(r"[一-鿿]{2,}", text)
    for run in cjk_runs:
        for index in range(len(run) - 1):
            bigram = run[index:index + 2]
            if bigram[0] in _CJK_STOP and bigram[1] in _CJK_STOP:
                continue
            counter[bigram] += 1
    ranked = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    payload = {
        "tool": "text.keywords",
        "keywords": [{"keyword": word, "count": count}
                     for word, count in ranked[:limit]],
        "distinct_terms": len(counter),
    }
    return json.dumps(payload, ensure_ascii=False)
