"""自然语言理解深化（规则层，全离线、零成本）。

三件事，全部只影响「理解层」，不改变执行与安全门：
1. 口语/同义词归一：帮我瞅瞅/查查/搞一下/咋样等口语说法映射到
   规范意图词，再走既有 route_task；写意图同义词（删掉/改掉/
   写进去）同样归一到写词，确保拦截不因换说法被绕过。
2. 错别字容忍：常见错别字显式映射 + 对规范意图关键词做有界
   编辑距离（Levenshtein）模糊匹配；引号内文本、文件路径、URL
   与代码整体受保护，绝不改写用户给定的字面量。
3. 实体抽取：时间（明天/下周一/3天后/每天9点/每2小时）、数量
   （最近5条）、优先级（紧急/不急）解析为结构化实体，供对话层
   接入任务队列（延迟可用+优先级）与调度器（每日/间隔巡检）。

真实模型接入后可替换本模块，执行/审计/审批门不变；归一与实体
解析永不构成授权，写/交易意图仍在路由层拦截。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta

MAX_INPUT_CHARS = 4000

# ------------------------------------------------------------ 受保护片段
# 引号内容（搜索关键词等字面量）、URL、文件路径、glob 模式不改写。
_PROTECTED_RE = re.compile(
    r"[「\"'“][^」\"'”]{0,200}[」\"'”]"
    r"|https://[^\s，。；;）)]+"
    r"|(?<![A-Za-z0-9_.-])(?:[A-Za-z0-9_-]{1,64}/){0,8}"
    r"[A-Za-z0-9_-]{1,64}(?:\.[A-Za-z0-9_-]{1,32}){0,4}"
    r"\.(?:md|py|json|toml|txt|yaml|yml|ini|cfg|csv|log)"
    r"(?![A-Za-z0-9_.-])"
    r"|\*[A-Za-z0-9_.-]{1,32}"
    r"|[\w.-]{1,64}(?:/[\w.-]{1,64}){1,8}"
    r"\.(?:md|py|json|toml|txt|yaml|yml|ini|cfg|csv|log)")
_CODE_PREFIX_RE = re.compile(
    r"^(?:运行代码|执行代码|跑代码|run code)\s*[:：]", re.I)


def _map_unprotected(text: str, transform) -> str:
    """只对未受保护片段应用 transform，保护片段原样保留。"""
    parts: list[str] = []
    pos = 0
    for match in _PROTECTED_RE.finditer(text):
        parts.append(transform(text[pos:match.start()]))
        parts.append(match.group(0))
        pos = match.end()
    parts.append(transform(text[pos:]))
    return "".join(parts)


# ------------------------------------------------------------ 口语归一
# 顺序即优先级：长词在前，避免短词先吃掉长词的一部分。
_COLLOQUIAL: tuple[tuple[str, str], ...] = (
    # 写意图同义词先归一，保证拦截面只增不减。
    ("删掉", "删除"), ("删了", "删除"), ("干掉", "删除"),
    ("改掉", "修改文件"), ("改一改", "改"), ("改改", "改"),
    ("写进去", "写入"), ("写进", "写入"), ("存进去", "写入"),
    ("新建一个文件", "新建文件"), ("建个文件", "新建文件"),
    ("覆盖掉", "覆盖"),
    # 查看类口语。
    ("帮我瞅瞅", "查看"), ("瞅瞅", "查看"), ("瞅一眼", "查看"),
    ("瞧瞧", "查看"), ("瞧一瞧", "查看"), ("看一看", "查看"),
    ("看一眼", "查看"), ("瞄一眼", "查看"), ("过目", "查看"),
    ("帮我看看", "查看"), ("给我看看", "查看"),
    # 搜索/查询类口语。
    ("查一查", "搜索"), ("查查", "搜索"), ("搜一搜", "搜索"),
    ("搜搜", "搜索"), ("找一找", "查找"), ("找找", "查找"),
    ("有没有", "搜索包含"),
    # 执行/处理类口语（搞一下单独出现时由澄清层反问，见 conversation）。
    ("搞个报告", "生成报告"), ("弄个报告", "生成报告"),
    ("来个报告", "生成报告"), ("出个报告", "生成报告"),
    ("搞一下巡检", "做一次项目巡检"), ("弄一下巡检", "做一次项目巡检"),
    ("搞个巡检", "做一次项目巡检"),
    ("跑一下测试", "跑测试"), ("跑个测试", "跑测试"),
    # 状态询问口语。
    ("咋样了", "怎么样"), ("咋样", "怎么样"), ("咋回事", "怎么回事"),
    ("啥情况", "什么情况"), ("啥状态", "什么状态"),
    ("电脑配置咋样", "系统信息"), ("机器配置", "系统信息"),
    ("电脑啥配置", "系统信息"),
    # 领域同义词（路由到既有领域词）。
    ("币价", "行情"), ("币圈", "行情"), ("大饼", "BTC"),
    ("以太", "ETH"), ("欧易", "OKX"),
    ("上网查", "抓取"), ("网上查", "抓取"),
    # 语气/填充词清理（不改变意图）。
    ("麻烦你", ""), ("麻烦", ""), ("拜托", ""), ("劳驾", ""),
    ("兄弟，", ""), ("兄弟,", ""), ("哥们，", ""),
    ("一下下", "一下"), ("呗", ""), ("嘛", ""),
)
_COLLOQUIAL_RE = re.compile(
    "|".join(re.escape(src) for src, _ in _COLLOQUIAL))
_COLLOQUIAL_MAP = dict(_COLLOQUIAL)


def normalize_colloquial(text: str) -> tuple[str, list[str]]:
    """口语/同义词归一，返回 (归一文本, 命中的口语词列表)。

    代码指令整体不归一；引号/路径/URL 片段受保护。
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if len(text) > MAX_INPUT_CHARS:
        raise ValueError("text exceeds size limit")
    stripped = text.strip()
    if _CODE_PREFIX_RE.match(stripped):
        return stripped, []
    hits: list[str] = []

    def transform(segment: str) -> str:
        def repl(match: re.Match) -> str:
            hits.append(match.group(0))
            return _COLLOQUIAL_MAP[match.group(0)]
        return _COLLOQUIAL_RE.sub(repl, segment)

    normalized = _map_unprotected(stripped, transform)
    normalized = re.sub(r"\s{2,}", " ", normalized).strip(" ，,")
    return normalized or stripped, hits


# ------------------------------------------------------------ 错别字容忍
# 常见错别字/同音字显式映射（两字词编辑距离太宽，只走显式表）。
_TYPO_MAP: dict[str, str] = {
    "读去": "读取", "读区": "读取", "查开": "查看", "看查": "查看",
    "搜所": "搜索", "搜素": "搜索", "查照": "查找", "解折": "解析",
    "解晰": "解析", "巡捡": "巡检", "巡俭": "巡检", "审记": "审计",
    "审记员": "审计员", "系同": "系统", "项木": "项目", "项日": "项目",
    "结够": "结构", "状太": "状态", "状体": "状态", "知只库": "知识库",
    "知识苦": "知识库", "知是库": "知识库", "周抱": "周报",
    "汇抱": "汇报", "报靠": "报告", "侧试": "测试", "测是": "测试",
    "代吗": "代码", "代玛": "代码", "文见": "文件", "文建": "文件",
    "目绿": "目录", "目彔": "目录", "删出": "删除", "删处": "删除",
    "修该": "修改", "修攺": "修改", "配制": "配置", "配直": "配置",
    "健糠": "健康", "健慷": "健康", "日值": "日志", "日之": "日志",
    "依懒": "依赖", "依濑": "依赖", "数剧": "数据", "数锯": "数据",
    "总洁": "总结", "总解": "总结", "盖括": "概括", "摘腰": "摘要",
    "行请": "行情", "交意": "交易", "合越": "合约", "仓为": "仓位",
    "任物": "任务", "任户": "任务", "队例": "队列", "排对": "队列",
    "调渡": "调度", "定是": "定时", "每大": "每天", "明大": "明天",
    "紧机": "紧急", "紧及": "紧急",
}
_TYPO_RE = re.compile(
    "|".join(re.escape(k) for k in
             sorted(_TYPO_MAP, key=len, reverse=True)))

# 编辑距离模糊匹配的规范意图关键词（≥3 字才模糊，防误伤）。
_FUZZY_KEYWORDS = (
    "项目结构", "项目巡检", "系统信息", "生成报告", "测试结果",
    "知识库", "git状态", "巡检报告", "代码审查", "配置审计",
    "日志排查", "依赖检查", "数据质量", "文档摘要", "健康检查",
    "任务队列", "定时任务", "自动化", "智能体",
)


def edit_distance(a: str, b: str, *, limit: int = 2) -> int:
    """有界 Levenshtein 距离；超过 limit 提前返回 limit+1。"""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous = list(range(len(b) + 1))
    before_previous: list[int] | None = None
    for i, ca in enumerate(a, 1):
        current = [i]
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            value = min(previous[j] + 1, current[j - 1] + 1,
                        previous[j - 1] + cost)
            # 相邻转置（打字顺序颠倒）按 1 计。
            if before_previous is not None and j > 1 \
                    and ca == b[j - 2] and a[i - 2] == cb:
                value = min(value, before_previous[j - 2] + 1)
            current.append(value)
            row_min = min(row_min, value)
        if row_min > limit:
            return limit + 1
        before_previous, previous = previous, current
    return previous[-1]


def _is_distance_one(window: str, keyword: str) -> bool:
    """等长字符串编辑距离恰为 1 的等价快速判定。

    等长时距离 1 只可能是单字替换，或相邻转置（且共享字符
    ≥ 半数：转置共享 size-2，故 size=3 的转置共享 1 < 2 被
    原共享门槛排除）。与旧实现（shared 门槛 + edit_distance
    limit=1）逐例等价，有等价性回归测试对拍随机文本。
    """
    size = len(keyword)
    first = -1
    for index in range(size):
        if window[index] == keyword[index]:
            continue
        if first < 0:
            first = index
            continue
        # 第二处不同：仅当与第一处相邻且互换时才是转置距离 1。
        return (index == first + 1 and size >= 4
                and window[first] == keyword[index]
                and window[index] == keyword[first]
                and window[index + 1:] == keyword[index + 1:])
    return first >= 0


def _fuzzy_fix_segment(segment: str) -> tuple[str, list[str]]:
    """对片段做意图关键词模糊纠正：窗口与关键词等长、距离恰为 1、
    且至少共享一半字符才替换，避免把正常词误纠成意图词。"""
    fixes: list[str] = []
    result = segment
    for keyword in _FUZZY_KEYWORDS:
        if keyword in result:
            continue
        size = len(keyword)
        for start in range(0, len(result) - size + 1):
            window = result[start:start + size]
            if _is_distance_one(window, keyword):
                result = (result[:start] + keyword
                          + result[start + size:])
                fixes.append(f"{window}→{keyword}")
                break
    return result, fixes


def correct_typos(text: str) -> tuple[str, list[str]]:
    """错别字纠正：显式映射 + 意图关键词编辑距离模糊匹配。

    代码指令整体不纠正；引号/路径/URL 片段受保护。
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if len(text) > MAX_INPUT_CHARS:
        raise ValueError("text exceeds size limit")
    stripped = text.strip()
    if _CODE_PREFIX_RE.match(stripped):
        return stripped, []
    fixes: list[str] = []

    def transform(segment: str) -> str:
        def repl(match: re.Match) -> str:
            fixes.append(f"{match.group(0)}→{_TYPO_MAP[match.group(0)]}")
            return _TYPO_MAP[match.group(0)]
        segment = _TYPO_RE.sub(repl, segment)
        segment, fuzzy = _fuzzy_fix_segment(segment)
        fixes.extend(fuzzy)
        return segment

    return _map_unprotected(stripped, transform), fixes


def normalize_text(text: str) -> tuple[str, list[str]]:
    """理解层归一流水线：错别字纠正 → 口语同义词归一。

    返回 (归一文本, 说明列表)；说明供回复里透明展示理解过程。
    """
    corrected, typo_fixes = correct_typos(text)
    normalized, colloquial_hits = normalize_colloquial(corrected)
    notes = [f"错别字纠正 {fix}" for fix in typo_fixes]
    notes += [f"口语「{hit}」按规范意图理解"
              for hit in dict.fromkeys(colloquial_hits)]
    return normalized, notes


# ------------------------------------------------------------ 实体抽取
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_NUM = r"(?:\d{1,4}|[零一二两三四五六七八九十]{1,4})"


def parse_number(raw: str) -> int | None:
    """阿拉伯/中文数字（十以内复合如十二、二十三）→ int。"""
    if not isinstance(raw, str) or not raw:
        return None
    if raw.isdigit():
        value = int(raw)
        return value if value <= 9999 else None
    if any(ch not in _CN_DIGITS and ch != "十" for ch in raw):
        return None
    if "十" not in raw:
        if len(raw) == 1:
            return _CN_DIGITS[raw]
        return None
    tens, _, ones = raw.partition("十")
    tens_value = _CN_DIGITS.get(tens, 1) if tens else 1
    ones_value = _CN_DIGITS.get(ones, 0) if ones else 0
    if tens and tens not in _CN_DIGITS:
        return None
    if ones and ones not in _CN_DIGITS:
        return None
    return tens_value * 10 + ones_value


@dataclass(frozen=True)
class Entities:
    """从自然语言抽取的结构化实体（全部可空，缺省不编造）。"""
    scheduled_at: datetime | None = None   # 一次性未来时刻
    schedule_kind: str | None = None       # once | daily | interval
    daily_time: str | None = None          # HH:MM（daily）
    interval_seconds: int | None = None    # 间隔秒（interval）
    time_text: str | None = None           # 命中的时间原文
    priority: int = 0                      # -100..100（队列口径）
    priority_label: str | None = None      # 紧急/重要/普通/不急
    priority_text: str | None = None
    quantity: int | None = None            # 数量实体
    quantity_unit: str | None = None
    quantity_text: str | None = None
    queue_requested: bool = False          # 显式要求排队/稍后执行
    cleaned_text: str = ""                 # 剥掉实体词后的任务文本

    def describe(self) -> str:
        parts = []
        if self.schedule_kind == "once" and self.scheduled_at:
            parts.append(
                f"计划 {self.scheduled_at.strftime('%Y-%m-%d %H:%M')}"
                " 执行（入队等待，到点由 tick 消费）")
        elif self.schedule_kind == "daily" and self.daily_time:
            parts.append(f"每日 {self.daily_time} 定时执行")
        elif self.schedule_kind == "interval" \
                and self.interval_seconds:
            parts.append(
                f"每 {self.interval_seconds // 60} 分钟定时执行")
        if self.priority_label:
            parts.append(
                f"优先级 {self.priority_label}({self.priority})")
        if self.quantity is not None:
            parts.append(
                f"数量 {self.quantity}{self.quantity_unit or ''}")
        return "；".join(parts)


_PRIORITY_RULES: tuple[tuple[tuple[str, ...], int, str], ...] = (
    (("十万火急", "紧急", "加急", "火速", "立刻马上", "最高优先级"),
     80, "紧急"),
    (("重要", "优先处理", "优先", "高优先级", "尽快"), 50, "重要"),
    (("不急", "不着急", "有空再", "有空时", "低优先级", "慢慢来",
      "闲了再"), -50, "不急"),
)
_QUEUE_WORDS = ("排队", "入队", "稍后执行", "等会儿再", "等会再",
                "待会儿再", "回头再", "晚点再", "放队列", "进队列")

_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5,
            "日": 6, "天": 6}
_DAY_OFFSETS = (("大后天", 3), ("后天", 2), ("明天", 1), ("明日", 1),
                ("明早", 1), ("明晚", 1), ("今天", 0), ("今晚", 0),
                ("今早", 0))
_PERIOD_HOUR = (("凌晨", 0), ("早上", 0), ("上午", 0), ("中午", 12),
                ("下午", 12), ("晚上", 12), ("夜里", 12))


def _parse_clock(text: str) -> tuple[int, int, str] | None:
    """解析「下午3点半/9:30/晚上八点」→ (hour, minute, 原文)。"""
    match = re.search(
        r"(凌晨|早上|上午|中午|下午|晚上|夜里)?\s*"
        rf"({_NUM})\s*(?:点|:|：)\s*({_NUM}|半)?\s*分?", text)
    if not match:
        return None
    period, hour_raw, minute_raw = match.groups()
    hour = parse_number(hour_raw)
    if hour is None or hour > 24:
        return None
    if minute_raw == "半":
        minute = 30
    elif minute_raw:
        minute = parse_number(minute_raw)
        if minute is None or minute > 59:
            return None
    else:
        minute = 0
    if period in ("下午", "晚上", "夜里") and hour < 12:
        hour += 12
    elif period == "中午" and hour < 12:
        hour = 12 if hour == 12 else hour + 12
    elif period == "凌晨" and hour == 12:
        hour = 0
    if hour > 23:
        return None
    return hour, minute, match.group(0)


def extract_entities(text: str, *,
                     now: datetime | None = None) -> Entities:
    """抽取时间/数量/优先级实体；now 可注入便于测试。

    时间语义：
    - 每X分钟/小时、每天/每日+时刻 → 周期调度（daily/interval）
    - 明天/下周一/3天后/2小时后等 → 一次性未来时刻（once）
    - 只有时刻（如「9点巡检」）→ 今天该时刻，已过则明天
    解析失败的实体保持空，绝不猜一个默认时间执行。
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if len(text) > MAX_INPUT_CHARS:
        raise ValueError("text exceeds size limit")
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    cleaned = text.strip()
    # 引号/路径/URL 内的字面量不抽实体（如搜索「明天」不排期）：
    # 搜索在等长掩码上做，消费仍作用于原文片段。
    masked = _PROTECTED_RE.sub(
        lambda m: " " * len(m.group(0)), cleaned)
    scheduled_at = None
    schedule_kind = None
    daily_time = None
    interval_seconds = None
    time_text = None

    def consume(fragment: str) -> None:
        nonlocal cleaned
        cleaned = cleaned.replace(fragment, " ", 1)

    # ---- 周期：每X分钟/小时
    interval_match = re.search(
        rf"每\s*({_NUM})\s*(分钟|小时|天)", masked)
    daily_match = re.search(r"(每天|每日|天天)", masked)
    if interval_match:
        amount = parse_number(interval_match.group(1))
        unit_seconds = {"分钟": 60, "小时": 3600, "天": 86400}[
            interval_match.group(2)]
        if amount and amount >= 1:
            interval_seconds = amount * unit_seconds
            schedule_kind = "interval"
            time_text = interval_match.group(0)
            consume(time_text)
    elif daily_match:
        clock = _parse_clock(masked)
        if clock:
            hour, minute, fragment = clock
            daily_time = f"{hour:02d}:{minute:02d}"
            schedule_kind = "daily"
            time_text = daily_match.group(0) + fragment
            consume(daily_match.group(0))
            consume(fragment)
        else:
            # 「每天巡检」无时刻：不猜时刻，留待澄清（实体为空）。
            pass

    # ---- 一次性：相对偏移 X分钟/小时/天后
    if schedule_kind is None:
        rel_match = re.search(
            rf"({_NUM})\s*(分钟|小时|天)\s*(?:后|以后|之后)", masked)
        if rel_match:
            amount = parse_number(rel_match.group(1))
            if amount and amount >= 1:
                unit = {"分钟": timedelta(minutes=amount),
                        "小时": timedelta(hours=amount),
                        "天": timedelta(days=amount)}[rel_match.group(2)]
                scheduled_at = moment + unit
                schedule_kind = "once"
                time_text = rel_match.group(0)
                consume(time_text)

    # ---- 一次性：下周X / 本周X / 周X（可带时刻）
    if schedule_kind is None:
        week_match = re.search(
            r"(下周|下星期|本周|这周|这星期|周|星期)"
            r"([一二三四五六日天])", masked)
        if week_match:
            prefix, weekday_raw = week_match.groups()
            target_weekday = _WEEKDAY[weekday_raw]
            if prefix in ("下周", "下星期"):
                # 下周 = 下一个自然周（周一起）：先到下周一再加偏移。
                to_next_monday = (7 - moment.weekday()) % 7 or 7
                delta = to_next_monday + target_weekday
            else:
                delta = (target_weekday - moment.weekday()) % 7
                if delta == 0:
                    delta = 7  # 「周一」说在周一当天指下周一
            clock = _parse_clock(masked)
            hour, minute = (clock[0], clock[1]) if clock else (9, 0)
            day = moment.date() + timedelta(days=delta)
            scheduled_at = datetime.combine(
                day, time(hour, minute), tzinfo=moment.tzinfo)
            schedule_kind = "once"
            time_text = week_match.group(0) + (
                clock[2] if clock else "")
            consume(week_match.group(0))
            if clock:
                consume(clock[2])

    # ---- 一次性：今天/明天/后天（可带时刻）
    if schedule_kind is None:
        for word, offset in _DAY_OFFSETS:
            if word in masked:
                clock = _parse_clock(masked)
                if clock:
                    hour, minute = clock[0], clock[1]
                elif word in ("明晚", "今晚"):
                    hour, minute = 20, 0
                elif word in ("明早", "今早"):
                    hour, minute = 9, 0
                else:
                    hour, minute = 9, 0
                day = moment.date() + timedelta(days=offset)
                candidate = datetime.combine(
                    day, time(hour, minute), tzinfo=moment.tzinfo)
                # 今天已过的时刻顺延明天，不安排到过去。
                if candidate <= moment and offset == 0:
                    candidate += timedelta(days=1)
                scheduled_at = candidate
                schedule_kind = "once"
                time_text = word + (clock[2] if clock else "")
                consume(word)
                if clock:
                    consume(clock[2])
                break

    # ---- 一次性：只有时刻（「9点巡检」→ 今天/明天该时刻）
    if schedule_kind is None:
        clock = _parse_clock(masked)
        # 裸数字冒号（如版本号 1:2）不算时刻，须带「点」或时段词。
        if clock and ("点" in clock[2] or any(
                p in clock[2] for p, _ in _PERIOD_HOUR)):
            hour, minute, fragment = clock
            candidate = datetime.combine(
                moment.date(), time(hour, minute),
                tzinfo=moment.tzinfo)
            if candidate <= moment:
                candidate += timedelta(days=1)
            scheduled_at = candidate
            schedule_kind = "once"
            time_text = fragment
            consume(fragment)

    # ---- 优先级
    priority, priority_label, priority_text = 0, None, None
    for words, value, label in _PRIORITY_RULES:
        hit = next((w for w in words if w in masked), None)
        if hit:
            priority, priority_label, priority_text = value, label, hit
            consume(hit)
            break

    # ---- 显式排队意图
    queue_requested = False
    for word in _QUEUE_WORDS:
        if word in masked:
            queue_requested = True
            consume(word)
            break

    # ---- 数量（最近5条 / 前3个 / 5份），避开时间数字已消费部分
    quantity, quantity_unit, quantity_text = None, None, None
    quantity_match = re.search(
        rf"(?:最近|最新|前|头)?\s*({_NUM})\s*"
        r"(条|个|份|篇|次|项|行|页)", masked)
    if quantity_match:
        value = parse_number(quantity_match.group(1))
        if value is not None and 1 <= value <= 500:
            quantity = value
            quantity_unit = quantity_match.group(2)
            quantity_text = quantity_match.group(0).strip()
            consume(quantity_match.group(0))

    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ，,。；;、")
    cleaned = re.sub(r"^(?:请|帮我|麻烦)\s*", "", cleaned)
    return Entities(
        scheduled_at=scheduled_at, schedule_kind=schedule_kind,
        daily_time=daily_time, interval_seconds=interval_seconds,
        time_text=time_text, priority=priority,
        priority_label=priority_label, priority_text=priority_text,
        quantity=quantity, quantity_unit=quantity_unit,
        quantity_text=quantity_text, queue_requested=queue_requested,
        cleaned_text=cleaned)
