"""对话上下文与意图理解增强（规则/Mock 驱动，全离线）。

三件事，全部只影响「理解层」，不改变执行与安全门：
1. 多轮上下文：会话状态（上一个文件/目录/任务/关键词、待澄清问题）
   持久化到 data/agent_state.sqlite3，新进程同 session_id 可恢复；
   指代（刚才那个文件/上一个任务/再来一次）先消解再路由。
2. 意图理解：缺参数时反问澄清而非乱猜落点；复合指令
   （先…再…/然后/；）拆成有序子指令逐个执行；否定/取消
   （算了/不要…/别…）不执行被否定的动作。
3. 主动建议：任务完成后基于结果与平台状态（待审批/未确认告警）
   给出下一步建议；建议只是提示，永不构成授权、不自动执行。

真实模型接入后可替换本模块的规则理解，执行/审计/审批门不变。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_SEGMENTS = 5
MAX_TURNS_KEPT = 500

# 路径正则须线性：目录层数/每段长度/点分段数全部有界，防长串
# "a/a/a/…" 或 "aaaa…" 无扩展名时二次方回溯（ReDoS）。
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])((?:[A-Za-z0-9_-]{1,64}/){0,8}"
    r"[A-Za-z0-9_-]{1,64}(?:\.[A-Za-z0-9_-]{1,32}){0,4}"
    r"\.(?:md|py|json|toml|txt|yaml|yml|ini|cfg|csv|log))"
    r"(?![A-Za-z0-9_.-])")
_TEST_PATH_RE = re.compile(r"(tests/test_[A-Za-z0-9_]+\.py)")
_URL_RE = re.compile(r"https://[^\s，。；;）)]+")

_FILE_REF_RE = re.compile(
    r"刚才那个文件|上一个文件|之前那个文件|刚才的文件|那个文件|这个文件")
_DIR_REF_RE = re.compile(
    r"刚才那个目录|上一个目录|之前那个目录|刚才的目录|那个目录|这个目录")
_QUERY_REF_RE = re.compile(r"刚才的关键词|上一个关键词|刚才搜索的词")
_IT_REF_RE = re.compile(r"(读取|打开|解析|分析|查看|总结)它")
_REPEAT_WORDS = ("再来一次", "重复上一个任务", "重复刚才的任务",
                 "再执行一次", "再跑一次", "重新执行上一个")
_TASK_RECALL_RE = re.compile(
    r"(上一个任务|刚才的任务|上次任务).{0,6}(是什么|结果|怎么样|做了什么|状态)"
    r"|刚才做了什么|上一步做了什么")

_CANCEL_EXACT = {"算了", "取消", "不用了", "不要了", "停止", "别做了",
                 "不用查了", "取消吧", "算了吧", "停", "cancel", "stop"}
_NEGATION_RE = re.compile(
    r"^(?:请)?(?:不要|别|不用|禁止|无需)\s*(.+)$")
_NEGATION_EXCEPTIONS = ("别忘了", "不要忘记", "别担心", "不要紧")


@dataclass
class ConversationContext:
    session_id: str = "default"
    last_path: str | None = None      # 上一个文件路径
    last_dir: str | None = None       # 上一个目录
    last_query: str | None = None     # 上一个搜索关键词
    last_goal: str | None = None      # 上一个任务原文（消解后）
    last_tool_id: str | None = None
    last_task_id: str | None = None
    last_status: str | None = None
    last_summary: str | None = None
    pending_clarification: dict | None = None
    turn_count: int = 0

    def to_state(self) -> dict:
        return {
            "last_path": self.last_path, "last_dir": self.last_dir,
            "last_query": self.last_query, "last_goal": self.last_goal,
            "last_tool_id": self.last_tool_id,
            "last_task_id": self.last_task_id,
            "last_status": self.last_status,
            "last_summary": (self.last_summary or "")[:500] or None,
            "pending_clarification": self.pending_clarification,
            "turn_count": self.turn_count,
        }

    @classmethod
    def from_state(cls, session_id: str, state: dict) -> "ConversationContext":
        """从持久化状态恢复；坏类型字段降级为默认值而非崩溃。

        状态来自 SQLite JSON，可能被篡改/损坏：字符串字段须为
        有界文本、turn_count 须为非负整数、待澄清须为结构合法
        的对象，其余一律丢弃（fail-closed 到无上下文）。
        """
        ctx = cls(session_id=session_id if isinstance(session_id, str)
                  and session_id else "default")
        if not isinstance(state, dict):
            return ctx
        limits = {
            "last_path": 500, "last_dir": 500, "last_query": 500,
            "last_goal": 4000, "last_tool_id": 200,
            "last_task_id": 200, "last_status": 100,
            "last_summary": 2000,
        }
        for key, max_len in limits.items():
            value = state.get(key)
            if isinstance(value, str) and value \
                    and len(value) <= max_len:
                setattr(ctx, key, value)
        pending = state.get("pending_clarification")
        if isinstance(pending, dict):
            kind = pending.get("kind")
            question = pending.get("question")
            original = pending.get("original_text")
            remaining = pending.get("remaining_segments", [])
            if isinstance(kind, str) and 1 <= len(kind) <= 64 \
                    and isinstance(question, str) \
                    and len(question) <= 1000 \
                    and isinstance(original, str) \
                    and len(original) <= 4000 \
                    and isinstance(remaining, list) \
                    and len(remaining) <= MAX_SEGMENTS \
                    and all(isinstance(item, str)
                            and len(item) <= 4000
                            for item in remaining):
                ctx.pending_clarification = {
                    "kind": kind, "question": question,
                    "original_text": original,
                    **({"remaining_segments": list(remaining)}
                       if remaining else {})}
        turn_count = state.get("turn_count")
        if type(turn_count) is int \
                and 0 <= turn_count <= 10_000_000:
            ctx.turn_count = turn_count
        return ctx


@dataclass(frozen=True)
class Clarification:
    kind: str        # file_path|csv_path|search_query|test_path|code|url|vague|knowledge_query
    question: str
    original_text: str


class ConversationStore:
    """会话状态与轮次持久化（agent_state.sqlite3 内两张表）。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS chat_sessions (
                    session_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL)
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS chat_turns (
                    turn_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    task_id TEXT, tool_id TEXT, status TEXT,
                    created_at TEXT NOT NULL)
            """)
            db.commit()

    @staticmethod
    def validate_session_id(session_id: str) -> str:
        if not isinstance(session_id, str) \
                or not SESSION_ID_RE.fullmatch(session_id):
            raise ValueError(
                "session_id must match [A-Za-z0-9_-]{1,64}")
        return session_id

    def load(self, session_id: str) -> ConversationContext:
        self.validate_session_id(session_id)
        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute(
                "SELECT state_json FROM chat_sessions "
                "WHERE session_id=?", (session_id,)).fetchone()
        if not row:
            return ConversationContext(session_id=session_id)
        try:
            state = json.loads(row[0])
        except (TypeError, ValueError, RecursionError):
            state = {}
        return ConversationContext.from_state(
            session_id, state if isinstance(state, dict) else {})

    def save(self, ctx: ConversationContext) -> None:
        self.validate_session_id(ctx.session_id)
        stamp = datetime.now().astimezone().isoformat()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "INSERT INTO chat_sessions VALUES (?,?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "state_json=excluded.state_json, "
                "updated_at=excluded.updated_at",
                (ctx.session_id,
                 json.dumps(ctx.to_state(), ensure_ascii=False),
                 stamp, stamp))
            db.commit()

    def record_turn(self, ctx: ConversationContext, *, role: str,
                    text: str, task_id: str | None = None,
                    tool_id: str | None = None,
                    status: str | None = None) -> None:
        stamp = datetime.now().astimezone().isoformat()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "INSERT INTO chat_turns VALUES (?,?,?,?,?,?,?,?)",
                (f"turn-{uuid.uuid4().hex[:12]}", ctx.session_id,
                 role, (text or "")[:1000], task_id, tool_id,
                 status, stamp))
            # 每会话只保留最近 MAX_TURNS_KEPT 轮，防无限膨胀。
            db.execute(
                "DELETE FROM chat_turns WHERE session_id=? AND "
                "turn_id NOT IN (SELECT turn_id FROM chat_turns "
                "WHERE session_id=? ORDER BY created_at DESC, "
                "turn_id DESC LIMIT ?)",
                (ctx.session_id, ctx.session_id, MAX_TURNS_KEPT))
            db.commit()

    def recent_turns(self, session_id: str,
                     limit: int = 10) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be within [1, 100]")
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(
                "SELECT * FROM chat_turns WHERE session_id=? "
                "ORDER BY created_at DESC, turn_id DESC LIMIT ?",
                (session_id, limit))]

    def reset(self, session_id: str) -> None:
        self.validate_session_id(session_id)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("DELETE FROM chat_sessions WHERE session_id=?",
                       (session_id,))
            db.execute("DELETE FROM chat_turns WHERE session_id=?",
                       (session_id,))
            db.commit()


# ------------------------------------------------------------ 指代消解
def resolve_references(
        text: str, ctx: ConversationContext
) -> tuple[str, list[str], Clarification | None]:
    """把指代替换成上下文实体；缺上下文时返回澄清问题。

    返回 (消解后文本, 消解说明, 澄清或 None)。
    「上一个任务结果/再来一次」由调用方先行处理，不在此替换。
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    # 上下文值可能含 \g<0>、\1、尾随反斜杠等：替换一律用函数
    # 返回字面文本，禁止把上下文拼进 re.sub 替换串被解释注入。
    last_path = ctx.last_path if isinstance(ctx.last_path, str) \
        and ctx.last_path else None
    last_dir = ctx.last_dir if isinstance(ctx.last_dir, str) \
        and ctx.last_dir else None
    last_query = ctx.last_query if isinstance(ctx.last_query, str) \
        and ctx.last_query else None
    notes: list[str] = []
    resolved = text
    if _FILE_REF_RE.search(resolved):
        if not last_path:
            return text, notes, Clarification(
                "file_path",
                "你说的「那个文件」我这边还没有记录——"
                "具体是哪个文件？（如 README.md、docs/AGENT_RUNTIME.md）",
                text)
        resolved = _FILE_REF_RE.sub(
            lambda _m: f" {last_path} ", resolved).strip()
        notes.append(f"那个文件 = {last_path}")
    if _DIR_REF_RE.search(resolved):
        target = last_dir or (
            str(Path(last_path).parent).replace("\\", "/")
            if last_path and "/" in last_path else None)
        if not target:
            return text, notes, Clarification(
                "file_path",
                "你说的「那个目录」我这边还没有记录——"
                "具体是哪个目录？（如 src、docs、tests）",
                text)
        resolved = _DIR_REF_RE.sub(
            lambda _m: f" {target} ", resolved).strip()
        notes.append(f"那个目录 = {target}")
    if _QUERY_REF_RE.search(resolved):
        if not last_query:
            return text, notes, Clarification(
                "search_query",
                "刚才的关键词我这边没有记录——要搜索什么关键词？",
                text)
        resolved = _QUERY_REF_RE.sub(
            lambda _m: f" {last_query} ", resolved).strip()
        notes.append(f"刚才的关键词 = {last_query}")
    it_match = _IT_REF_RE.search(resolved)
    if it_match:
        if not last_path:
            return text, notes, Clarification(
                "file_path",
                "你说的「它」指的是哪个文件？（如 README.md）",
                text)
        resolved = _IT_REF_RE.sub(
            lambda m: f"{m.group(1)} {last_path}", resolved)
        notes.append(f"它 = {last_path}")
    return resolved, notes, None


def is_repeat_request(text: str) -> bool:
    stripped = (text or "").strip().rstrip("。！!")
    return stripped in _REPEAT_WORDS or any(
        w in stripped for w in ("重复上一个任务", "重复刚才的任务"))


def is_task_recall(text: str) -> bool:
    return bool(_TASK_RECALL_RE.search(text or ""))


# ------------------------------------------------------------ 否定/取消
@dataclass(frozen=True)
class Negation:
    kind: str            # cancel | negated | negated_then_rest
    negated_part: str    # 被否定的动作描述
    rest: str = ""       # 否定之后仍要执行的正向指令


def detect_negation(text: str) -> Negation | None:
    stripped = (text or "").strip().rstrip("。！!")
    if not stripped:
        return None
    if stripped.casefold() in _CANCEL_EXACT:
        return Negation("cancel", stripped)
    if any(stripped.startswith(w) for w in _NEGATION_EXCEPTIONS):
        return None
    match = _NEGATION_RE.match(stripped)
    if not match:
        return None
    body = match.group(1).strip()
    # 「不要生成报告，查看项目结构」：前段否定、后段正向，只执行后段。
    for sep in ("，", ",", "；", ";"):
        if sep in body:
            negated, rest = body.split(sep, 1)
            rest = rest.strip()
            if rest and not _NEGATION_RE.match(rest):
                return Negation("negated_then_rest",
                                negated.strip(), rest)
    return Negation("negated", body)


# ------------------------------------------------------------ 复合拆分
@dataclass(frozen=True)
class CompoundSegment:
    """复合子指令：文本 + 与上一步的依赖关系（顺序永不重排）。"""
    text: str
    connector: str = ""            # 连接词（然后/还有/顺便/之后…）
    depends_on_previous: bool = False  # 明确依赖上一步产出/结果


# 子指令意图线索：连接词两侧都须像任务才拆，防误拆搜索词/问句。
_INTENT_HINTS = (
    "查看", "读取", "解析", "搜索", "查找", "巡检", "生成", "审计",
    "分析", "总结", "系统信息", "git", "状态", "结构", "报告",
    "知识库", "测试", "目录", "文件", "瞅瞅", "查查", "看看",
    "检查", "审查", "排查", "周报", "健康",
)
_DEPENDENCY_RE = re.compile(
    r"^(?:基于|根据|用|拿|按)(?:上一步|刚才|上面|前面|前一步)"
    r"(?:的)?(?:结果|产出|输出)?|上一步(?:的)?(?:结果|产出)")
# 强连接词：出现即按顺序拆（两侧仍须非空）。
_STRONG_CONNECTORS = (
    "然后", "接着", "随后", "最后", "完了再", "之后再", "完了",
    "之后", "再然后",
)
# 弱连接词：两侧都带意图线索才拆（如「查看结构和系统信息」拆，
# 「搜索包含 A 和 B 的文件」不拆）。
_WEAK_CONNECTORS = ("还有", "另外", "同时", "顺便", "以及", "和", "、")


def _looks_like_task(fragment: str) -> bool:
    lowered = fragment.casefold()
    return bool(_PATH_RE.search(fragment)) or any(
        hint in lowered for hint in _INTENT_HINTS)


def _split_weak(chunk: str) -> list[tuple[str, str]]:
    """弱连接词拆分：递归找第一个两侧都像任务的连接点。"""
    for connector in _WEAK_CONNECTORS:
        index = chunk.find(connector)
        while index > 0:
            left = chunk[:index].strip(" ，,")
            right = chunk[index + len(connector):].strip(" ，,")
            # 「包含 X 和 Y 的文件」：左段是搜索参数未闭合，不拆。
            if left and right and "包含" not in left \
                    and _looks_like_task(left) \
                    and _looks_like_task(right):
                return _split_weak(left) + [
                    (text, connector if i == 0 else conn)
                    for i, (text, conn) in enumerate(
                        _split_weak(right))]
            index = chunk.find(connector, index + 1)
    return [(chunk, "")]


def split_compound_detailed(text: str) -> list[CompoundSegment]:
    """拆复合指令为有序子指令（含连接词与依赖标记）。

    支持：先A再B / A，然后B / A接着B / A；B / A，最后B /
    A完了再B / A之后B / A还有B / A顺便B / 查看结构和系统信息 /
    编号列表 1.A 2.B。依赖上一步的子指令（基于刚才的结果…）
    标记 depends_on_previous，执行顺序严格按原文，永不重排。
    运行代码：… 整体不拆（代码内可能含分号）；引号内连接词不拆。
    """
    stripped = (text or "").strip()
    if not stripped:
        return []
    if re.match(r"^(?:运行代码|执行代码|跑代码|run code)\s*[:：]",
                stripped, re.I):
        return [CompoundSegment(stripped)]
    # 编号列表：1. A 2. B / ①A ②B
    numbered = re.split(r"(?:^|\s)(?:\d{1,2}[.、)]|[①②③④⑤])\s*",
                        stripped)
    chunks = [c.strip() for c in numbered if c.strip()] \
        if len([c for c in numbered if c.strip()]) > 1 \
        and re.match(r"^(?:\d{1,2}[.、)]|[①②③④⑤])", stripped) \
        else [stripped]
    raw: list[tuple[str, str]] = []
    for chunk in chunks:
        for piece in re.split(r"[；;]", chunk):
            piece = piece.strip()
            if not piece:
                continue
            first_then = re.match(
                r"^先(.+?)[，,]?\s*再(.+)$", piece)
            if first_then:
                raw.append((first_then.group(1).strip(" ，,"), ""))
                piece = first_then.group(2).strip()
                raw.extend((t, "再" if i == 0 else c)
                           for i, (t, c) in enumerate(
                               _split_strong(piece)))
            else:
                raw.extend(_split_strong(piece))
    segments: list[CompoundSegment] = []
    for fragment, connector in raw:
        fragment = fragment.strip(" ，,。")
        if len(fragment) < 2:
            continue
        segments.append(CompoundSegment(
            fragment, connector,
            depends_on_previous=bool(
                segments and _DEPENDENCY_RE.search(fragment))))
    return segments or [CompoundSegment(stripped)]


def _split_strong(chunk: str) -> list[tuple[str, str]]:
    """强连接词拆分后，再对每段做弱连接词拆分。"""
    pattern = r"[，,]?\s*(" + "|".join(_STRONG_CONNECTORS) \
        + r"|再)\s*"
    parts = re.split(pattern, chunk)
    # re.split 带捕获组：[段, 连接词, 段, 连接词, …]
    pieces: list[tuple[str, str]] = []
    connector = ""
    for index, part in enumerate(parts):
        if index % 2 == 1:
            connector = part
            continue
        part = part.strip(" ，,")
        if not part:
            continue
        # 「再」作连接词须两侧像任务，防「再来一次/再看看」误拆；
        # 强连接词同样要求右段像任务或带依赖标记。
        pieces.append((part, connector))
        connector = ""
    if pieces and pieces[0][1]:
        # 句首连接词无前段（如「再来一次」）：拼回原文不误拆。
        first_text, first_conn = pieces[0]
        pieces[0] = (f"{first_conn}{first_text}", "")
    if len(pieces) > 1:
        merged: list[tuple[str, str]] = [pieces[0]]
        for fragment, conn in pieces[1:]:
            if conn == "再" and not _looks_like_task(fragment):
                prev_text, prev_conn = merged[-1]
                merged[-1] = (f"{prev_text}再{fragment}", prev_conn)
            else:
                merged.append((fragment, conn))
        pieces = merged
    result: list[tuple[str, str]] = []
    for fragment, conn in pieces:
        weak = _split_weak(fragment)
        result.extend(
            (t, conn if i == 0 else c)
            for i, (t, c) in enumerate(weak))
    return result


def split_compound(text: str) -> list[str]:
    """拆复合指令为有序子指令文本；非复合返回单元素列表。"""
    return [segment.text
            for segment in split_compound_detailed(text)]


# ------------------------------------------------------------ 澄清
def detect_clarification(text: str) -> Clarification | None:
    """缺关键参数时反问，而不是猜一个默认落点执行。"""
    stripped = (text or "").strip()
    lowered = stripped.casefold()
    has_path = bool(_PATH_RE.search(stripped)) \
        or "readme" in lowered
    if re.match(r"^(?:运行代码|执行代码|跑代码|run code)\s*[:：]?\s*$",
                stripped, re.I):
        return Clarification(
            "code", "要运行什么代码？直接把代码发我"
            "（沙箱执行，需显式开启）。", stripped)
    if re.match(r"^(?:跑测试|运行测试|run tests?)\s*[:：]?\s*$",
                stripped, re.I) or (
            any(w in lowered for w in ("跑测试", "运行测试"))
            and not _TEST_PATH_RE.search(stripped)):
        return Clarification(
            "test_path", "要跑哪个测试文件？"
            "（如 tests/test_skills.py，只支持 tests/ 白名单）",
            stripped)
    if any(w in lowered for w in ("抓取", "抓一下", "获取网页",
                                  "打开网页", "fetch")) \
            and not _URL_RE.search(stripped):
        return Clarification(
            "url", "要抓取哪个网页？把完整 https:// 链接发我"
            "（仅 allowlist 域名，transport 需显式开启）。", stripped)
    if any(w in lowered for w in ("分析数据", "分析一下数据",
                                  "统计数据", "数据分析")) \
            and not has_path:
        return Clarification(
            "csv_path", "要分析哪个 CSV 文件？"
            "（如 data/example.csv，可再指定列名）", stripped)
    if not has_path and re.search(
            r"(读取|打开|解析|总结|概括)(一下)?(这个|那个)?"
            r"(文件|文档)?\s*$", stripped):
        return Clarification(
            "file_path", "要处理哪个文件？"
            "（如 README.md、docs/AGENT_RUNTIME.md）", stripped)
    if not has_path and any(w in lowered for w in (
            "解析文件", "解析文档", "读取文件", "打开文件",
            "分析文件")):
        return Clarification(
            "file_path", "要处理哪个文件？"
            "（如 README.md、docs/AGENT_RUNTIME.md）", stripped)
    if re.match(r"^(帮我)?(搜索|查找|找一下|grep|搜一下|查查|搜搜|查一查)"
                r"(一下)?(文件|代码)?\s*$", lowered) or \
            stripped in ("搜索文件", "查找文件", "搜索", "查找"):
        return Clarification(
            "search_query", "要搜索什么关键词？"
            "（如 Guardian；也可以说「查找文件 *.py」按文件名找）",
            stripped)
    if stripped in ("查一下资料", "查资料", "根据知识库",
                    "根据资料", "知识库"):
        return Clarification(
            "knowledge_query", "想在知识库里查什么？把问题发我。",
            stripped)
    if stripped in ("帮我看看", "看一下", "查看一下", "帮我看一下",
                    "处理一下", "弄一下", "看看", "查看",
                    "帮我瞅瞅", "瞅瞅", "瞧瞧", "搞一下", "搞一搞",
                    "弄一弄", "整一下"):
        return Clarification(
            "vague", "想让我看什么？比如「查看项目结构」"
            "「读取 README.md」「查看 git 状态」「做一次项目巡检」。",
            stripped)
    return None


def build_from_clarification_answer(
        pending: dict, answer: str) -> str | None:
    """把用户对澄清问题的回答拼回完整指令；拼不出返回 None。"""
    kind = pending.get("kind", "")
    original = pending.get("original_text", "")
    stripped = (answer or "").strip()
    if not stripped:
        return None
    if kind == "vague":
        return stripped
    if kind == "code":
        return f"运行代码：{stripped}"
    if kind == "knowledge_query":
        return f"根据知识库 {stripped}"
    if kind == "search_query":
        query = stripped.strip("「」\"'“”")
        return f"搜索包含 {query} 的文件" if query else None
    if kind == "url":
        match = _URL_RE.search(stripped)
        return f"抓取 {match.group(0)}" if match else None
    if kind == "test_path":
        match = _TEST_PATH_RE.search(stripped)
        if match:
            return f"跑测试 {match.group(1)}"
        name = re.search(r"(test_[A-Za-z0-9_]+)", stripped)
        if name:
            return f"跑测试 tests/{name.group(1)}.py"
        return None
    if kind in ("file_path", "csv_path"):
        match = _PATH_RE.search(stripped)
        path = match.group(1) if match else (
            "README.md" if "readme" in stripped.casefold() else None)
        if not path:
            # 目录回答（如 src）也接受，拼成查看目录。
            dir_match = re.match(
                r"^((?:src|tests|docs|config|tools|data)"
                r"(?:/[A-Za-z0-9_-]+)*)/?$", stripped)
            if dir_match:
                return f"查看 {dir_match.group(1)} 目录"
            return None
        if kind == "csv_path" or "分析" in original:
            return f"分析 {path}"
        if "解析" in original:
            return f"解析 {path}"
        if "总结" in original or "概括" in original:
            return f"文档摘要 {path}"
        return f"读取 {path}"
    return stripped


# ------------------------------------------------------------ 主动建议
def suggest_next_steps(*, status: str, action: str,
                       tool_id: str | None,
                       pending_approvals: int = 0,
                       unack_alerts: int = 0,
                       last_path: str | None = None) -> list[str]:
    """基于任务结果与平台状态的下一步建议（仅提示，不自动执行）。"""
    suggestions: list[str] = []
    if pending_approvals > 0:
        suggestions.append(
            f"有 {pending_approvals} 条待审批写请求，"
            "可用 /approvals 查看，决定用 tools/approvals.py 处理")
    if unack_alerts > 0:
        suggestions.append(
            f"有 {unack_alerts} 条未确认告警，可用 /alerts 查看")
    if status == "failed":
        suggestions.append("可用 /health 检查平台健康、/reviews 看复盘找原因")
    elif action == "blocked_write":
        suggestions.append(
            "写操作需提交写请求走审批门（tools/approvals.py），"
            "批准后才会执行")
    elif status == "planned_not_executable":
        suggestions.append("可用 /status 查看各智能体启用状态与安全门")
    elif status == "completed":
        if tool_id == "project.list_directory":
            suggestions.append("可以接着说「读取 README.md」看项目说明")
            suggestions.append("或「做一次项目巡检」汇总结构/Git/系统")
        elif tool_id == "project.read_text" and last_path:
            suggestions.append(f"可以说「解析 {last_path}」看文档大纲")
            suggestions.append("或搜索相关关键词，如「搜索包含 CompositeAgentService 的文件」")
        elif tool_id in ("project.grep_files",
                         "project.search_files"):
            suggestions.append("可以指定命中的文件说「读取 <路径>」看内容")
        elif tool_id == "doc.parse":
            suggestions.append("可以把文档入库后用「根据知识库…」提问")
            suggestions.append("或「生成报告」汇总平台状态")
        elif tool_id == "data.analyze":
            suggestions.append("可以「生成报告」把分析结果汇总进平台报告")
        elif tool_id == "report.generate":
            suggestions.append(
                "报告已落盘，可运行 py tools\\dashboard.py "
                "在仪表盘 DOCUMENTS 区查看")
        elif tool_id and tool_id.startswith("skill:"):
            suggestions.append("可以「生成报告」汇总，或 /evaluate 看能力评估")
        elif tool_id == "knowledge.search":
            suggestions.append("知识库无命中时可先用 tools/knowledge.py 入库文档")
    # 去重保序，最多 3 条，避免刷屏。
    seen: set[str] = set()
    unique = []
    for item in suggestions:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique[:3]
