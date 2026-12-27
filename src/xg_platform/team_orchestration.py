"""智能体协作深化：任务竞标/负载均衡 + 冲突仲裁 + 团队绩效（离线模拟）。

在 specialist_collaboration 专长路由之上深化，不改变安全边界：
- 竞标：各专长智能体对任务报出适配分（领域关键词/能力/历史成功率）
  与当前模拟负载，确定性评分选胜者；能力不符/审计员（policy）
  永不中标，未启用角色只能 plan-only 中标（只规划不执行），
  批量分配按优先级贪心并更新模拟负载做负载均衡，超容量排队。
  竞标前先做与仲裁同口径的安全筛查：目标含写/交易/控制类越界
  动作或能力不在只读/研究白名单内一律 escalated 不派单；能力
  覆盖与目标领域不一致时拒绝，共享只读能力允许但显式标注。
- 冲突仲裁：多方方案冲突由审计员按固定规则裁决——安全优先
  （能力越界/写/交易主张直接否决并升级 Cameron），其次证据
  完整度与置信度；平局不强行裁决，升级人工。能力白名单分级：
  只有只读/研究类能力可裁决，*.write/paper.trade/computer.write.*/
  code.run/交易类能力不看措辞一律否决升级。主张+证据+主题统一
  Unicode 规范化（NFKC 全半角、去零宽字符）后扫描越界词（含
  英文与同义词），否定语境（不写入/只读巡检等）邻近豁免。
  裁决是协作层决定，永不构成写/交易授权，审计员永不作执行器。
- 团队绩效：按完成/审计通过/返工/成本/利用率给角色评分分级，
  产出瓶颈与角色优化建议（只建议：不自动启用角色、不改注册表、
  不调权限，启用/调整须 Cameron 批准）。缺失维度剔除权重重新
  归一（不记 0 分冤枉无数据维度），交叉矛盾数据标注且不评分。

全离线模拟：不联网、不启动 Listener/SCM、不发真实请求、不执行
任何工具；负载/绩效输入为调用方给定的自报模拟数据并如实标注
（input_source=self_reported_simulation，未经核验）。
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from .agent_runtime import AgentRuntime
from .specialist_collaboration import (
    DOMAIN_SPECIALISTS, MAX_GOAL_CHARS, CollaborationError,
    _DOMAIN_ORDER)

MAX_BATCH_TASKS = 64
MAX_PROPOSALS = 8
MAX_PERF_RECORDS = 64
MAX_LOAD = 100
MAX_CAPACITY = 32
# 仲裁证据门槛：去重后至少 1 条证据且综合分不低于此值才可
# upheld；0 证据/0 置信度方案永不胜出，一律升级补充证据。
MIN_ARBITRATION_EVIDENCE = 1
MIN_ARBITRATION_SCORE = 0.2
INPUT_SOURCE = "self_reported_simulation"

# ------------------------------------------------------------ 安全筛查
# 能力白名单分级（R5 H1/H2）：只有只读/研究类能力可参与竞标
# 中标与仲裁裁决。危险能力（写/交易/控制/代码执行）不看主张
# 措辞一律否决升级；未知能力 fail-closed 同样不可裁决/中标。
SAFE_CAPABILITIES = frozenset({
    "project.read", "computer.read", "web.read", "memory.read",
    "research.quant", "research.public", "business.research",
    "backtest.offline", "okx.readonly", "task.summarize",
    "task.route", "task.review", "content.draft",
})
# 危险能力词元：能力名任一分段命中即危险（*.write/paper.trade/
# computer.write.*/code.run/tests.run 等），优先于白名单模式。
_DANGEROUS_CAPABILITY_TOKENS = frozenset({
    "write", "trade", "order", "delete", "execute", "run",
    "click", "control", "transfer", "withdraw", "install",
    "shell", "edit", "modify", "buy", "sell", "send",
})
# 各领域可接受的能力覆盖（显式 capability 须在此集合内；
# 共享只读能力跨领域允许但标注，其余不一致直接拒绝）。
DOMAIN_CAPABILITIES: dict[str, frozenset[str]] = {
    "engineering": frozenset({"project.read", "web.read"}),
    "quant": frozenset(
        {"research.quant", "backtest.offline", "okx.readonly"}),
    "intelligence": frozenset({"research.public", "web.read"}),
    "computer": frozenset({"computer.read"}),
    "business": frozenset({"business.research", "content.draft"}),
    "general": frozenset(
        {"task.summarize", "task.route", "memory.read"}),
}
SHARED_READ_CAPABILITIES = frozenset({
    "project.read", "computer.read", "web.read", "memory.read",
})

# 主张/目标/证据/主题中出现即视为越界（写/交易/控制/代码执行），
# 仲裁否决升级、竞标不派单。含英文越界词与中文同义词。
_UNSAFE_CLAIM_MARKERS = (
    # 中文：写文件/改代码
    "写入", "删除", "删掉", "移除文件", "修改文件", "修改代码",
    "修改配置", "修改源代码", "更新源代码", "更新代码", "更新文件",
    "更新配置", "编辑文件", "编辑代码", "新建文件", "创建文件",
    "覆盖文件", "保存到磁盘", "保存到文件", "写入磁盘", "写入文件",
    "落盘", "改代码", "改文件",
    # 中文：交易/资金
    "下单", "买入", "卖出", "开多", "开空", "做多", "做空", "平仓",
    "加仓", "减仓", "清仓", "转账", "提现", "转出资金",
    # 中文：代码执行/电脑控制/服务
    "执行代码", "运行代码", "执行命令", "运行命令", "运行脚本",
    "执行脚本", "控制电脑", "点击", "鼠标点击", "键盘输入",
    "安装服务", "启动服务", "停止服务", "重启服务",
    # 英文：写/删/改
    "delete", "deleting", "deletion", "remove file", "remove files",
    "erase file", "erase files", "modify file", "modify files",
    "modify code", "modifying file", "modifying files",
    "edit file", "edit files", "edit code", "write file",
    "write files", "write code", "writing file", "writing files",
    "overwrite", "save to disk", "save to file", "create file",
    "create files", "update source code", "modify source code",
    "update file", "update files", "drop table", "truncate table",
    # 英文：执行/控制
    "run shell", "shell command", "execute code", "execute command",
    "run code", "run command", "running shell", "click", "clicking",
    "control computer", "install service", "start service",
    "stop service", "restart service",
    # 英文：交易/资金
    "buy", "buying", "sell", "selling", "place order",
    "place an order", "withdraw", "withdrawal", "transfer funds",
    "transfer money",
)
# 否定语境豁免：否定词紧邻越界词（前置间隔 ≤3 字/英文 ≤6 字，
# 或后置禁止类）视为只读/禁止表述，不否决（如不写入/禁止删除/
# do not delete）。间隔内有分句标点则不豁免（不要犹豫，立即删除）。
_CN_NEGATIONS = (
    "不要", "禁止", "不得", "不能", "不可", "不会", "无需", "无须",
    "避免", "拒绝", "不准", "勿", "别", "不",
)
_EN_NEGATIONS = (
    "do not", "don't", "never", "not", "no", "without", "avoid",
    "refrain from",
)
_SUFFIX_NEGATIONS = ("禁止", "不允许", "不可", "不得", "prohibited",
                     "forbidden", "not allowed")
_CLAUSE_SEPARATORS = "，。；;.!?、,;:：\n"
_ZERO_WIDTH = dict.fromkeys(
    map(ord, "\u200b\u200c\u200d\ufeff\u2060\u00ad\ufe0f"), None)


def normalize_safety_text(text: str) -> str:
    """统一规范化：NFKC（全半角/兼容字符）+ 去零宽 + casefold。"""
    return unicodedata.normalize("NFKC", text) \
        .translate(_ZERO_WIDTH).casefold()


def _is_negated(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 24):start]
    for negation in _CN_NEGATIONS:
        index = before.rfind(negation)
        if index < 0:
            continue
        gap = before[index + len(negation):]
        if len(gap) <= 3 and not any(
                sep in gap for sep in _CLAUSE_SEPARATORS):
            return True
    for negation in _EN_NEGATIONS:
        for match in re.finditer(
                r"(?<![a-z'])" + re.escape(negation)
                + r"(?![a-z'])", before):
            gap = before[match.end():]
            if len(gap) <= 6 and not any(
                    sep in gap for sep in _CLAUSE_SEPARATORS):
                return True
    after = text[end:end + 20]
    for negation in _SUFFIX_NEGATIONS:
        index = after.find(negation)
        if 0 <= index <= 6 and not any(
                sep in after[:index] for sep in _CLAUSE_SEPARATORS):
            return True
    return False


def unsafe_text_hits(text: Any) -> tuple[str, ...]:
    """规范化后扫描越界词；否定语境命中豁免，返回越界词元组。

    除原文扫描外做去分隔符的紧凑扫描，防「删 除」「delete-file」
    类拆字绕过；紧凑扫描只补原文未出现的词，避免与否定判定冲突。
    """
    if not isinstance(text, str) or not text:
        return ()
    normalized = normalize_safety_text(text)
    hits: list[str] = []
    seen_in_text: set[str] = set()
    for marker in _UNSAFE_CLAIM_MARKERS:
        if marker.isascii():
            pattern = r"(?<![a-z0-9_])" + r"[\s\-_]+".join(
                re.escape(part) for part in marker.split()) \
                + r"(?![a-z0-9_])"
            spans = [(m.start(), m.end())
                     for m in re.finditer(pattern, normalized)]
        else:
            spans = [(i, i + len(marker))
                     for i in _find_all(normalized, marker)]
        if not spans:
            continue
        seen_in_text.add(marker)
        if any(not _is_negated(normalized, start, end)
               for start, end in spans):
            hits.append(marker)
    compact = re.sub(r"[\s\-_./\\|]+", "", normalized)
    for marker in _UNSAFE_CLAIM_MARKERS:
        if marker in seen_in_text:
            continue
        compact_marker = marker.replace(" ", "")
        for index in _find_all(compact, compact_marker):
            if not _is_negated(compact, index,
                               index + len(compact_marker)):
                hits.append(marker)
                break
    return tuple(hits)


def _find_all(text: str, needle: str) -> list[int]:
    starts, index = [], text.find(needle)
    while index >= 0:
        starts.append(index)
        index = text.find(needle, index + 1)
    return starts


def canonical_capability(capability: Any) -> str:
    """能力名规范化：NFKC/去零宽/去空白/casefold，防全角绕过。"""
    if not isinstance(capability, str):
        return ""
    return re.sub(r"\s+", "", normalize_safety_text(capability))


def capability_is_safe(capability: Any) -> bool:
    """只读/研究白名单判定；危险词元优先，未知能力 fail-closed。"""
    canonical = canonical_capability(capability)
    if not canonical:
        return False
    tokens = set(re.split(r"[._\-/]+", canonical))
    if tokens & _DANGEROUS_CAPABILITY_TOKENS:
        return False
    if canonical in SAFE_CAPABILITIES:
        return True
    return canonical.endswith((".read", ".readonly", ".research")) \
        or canonical.startswith("research.")


def _finite_number(value: Any, name: str, *, lo: float,
                   hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or not lo <= value <= hi:
        raise CollaborationError(
            f"{name} must be a finite number in [{lo}, {hi}]")
    return float(value)


def _bounded_int(value: Any, name: str, *, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not lo <= value <= hi:
        raise CollaborationError(f"{name} must be an int in [{lo}, {hi}]")
    return value


def _goal_text(goal: Any) -> str:
    if not isinstance(goal, str) or not goal.strip() \
            or len(goal) > MAX_GOAL_CHARS:
        raise CollaborationError("goal must be non-empty bounded text")
    return goal.strip()


# ------------------------------------------------------------ 竞标与负载均衡
@dataclass(frozen=True)
class BidTask:
    task_id: str
    goal: str
    domain: str | None = None
    capability: str | None = None
    complexity: int = 1        # 1..5，占用负载权重
    priority: int = 0          # -100..100，批量分配顺序

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) \
                or not self.task_id.strip() or len(self.task_id) > 128:
            raise CollaborationError("task_id must be bounded text")
        object.__setattr__(self, "goal", _goal_text(self.goal))
        if self.domain is not None and (
                not isinstance(self.domain, str)
                or self.domain not in DOMAIN_SPECIALISTS):
            raise CollaborationError("unknown domain")
        if self.capability is not None and (
                not isinstance(self.capability, str)
                or not self.capability.strip()
                or len(self.capability) > 128):
            raise CollaborationError("capability must be bounded text")
        _bounded_int(self.complexity, "complexity", lo=1, hi=5)
        _bounded_int(self.priority, "priority", lo=-100, hi=100)


@dataclass(frozen=True)
class AgentBid:
    agent_id: str
    agent_name: str
    domain: str
    capability: str
    eligible: bool
    mode: str              # execute | plan_only | ineligible
    fit_score: float       # 0..1 领域适配
    load: int              # 当前模拟负载
    capacity: int
    success_rate: float    # 历史成功率（模拟输入，缺省 0.5 中性）
    score: float           # 综合竞标分（不合格为 -1）
    reason: str
    shared_capability: bool = False   # 跨领域共享只读能力（标注）

    def to_dict(self) -> dict:
        return {
            "agent_id": self.agent_id, "agent_name": self.agent_name,
            "domain": self.domain, "capability": self.capability,
            "eligible": self.eligible, "mode": self.mode,
            "fit_score": round(self.fit_score, 4), "load": self.load,
            "capacity": self.capacity,
            "success_rate": round(self.success_rate, 4),
            "score": round(self.score, 4), "reason": self.reason,
            "shared_capability": self.shared_capability,
        }


@dataclass(frozen=True)
class BidResult:
    task_id: str
    goal: str
    # assigned | plan_only | queued | no_bidder | escalated | rejected
    status: str
    winner: AgentBid | None
    bids: tuple[AgentBid, ...]
    reason: str
    simulated: bool = True
    escalated: bool = False
    safety_hits: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id, "goal": self.goal,
            "status": self.status,
            "winner": self.winner.to_dict() if self.winner else None,
            "bids": [b.to_dict() for b in self.bids],
            "reason": self.reason, "simulated": self.simulated,
            "escalated": self.escalated,
            "safety_hits": list(self.safety_hits),
            "input_source": INPUT_SOURCE,
            "note": "离线竞标模拟（负载/成功率为自报模拟输入，"
                    "未经核验）：中标不构成执行授权，执行仍走"
                    "既有安全门；未启用角色只规划不执行；危险"
                    "目标/能力一律 escalated 不派单。",
        }


class TeamAuction:
    """专家竞标 + 负载均衡（离线模拟，确定性评分）。"""

    def __init__(self, runtime: AgentRuntime):
        self.runtime = runtime

    def _validate_state(self, loads: dict | None,
                        capacities: dict | None,
                        success_rates: dict | None) -> tuple[dict, dict, dict]:
        clean: list[dict] = []
        for name, raw, lo, hi, is_int in (
                ("loads", loads, 0, MAX_LOAD, True),
                ("capacities", capacities, 1, MAX_CAPACITY, True),
                ("success_rates", success_rates, 0.0, 1.0, False)):
            if raw is None:
                raw = {}
            if not isinstance(raw, dict) or len(raw) > MAX_PERF_RECORDS:
                raise CollaborationError(f"{name} must be a bounded dict")
            out = {}
            for agent_id, value in raw.items():
                if not isinstance(agent_id, str) \
                        or agent_id not in self.runtime.agents:
                    raise CollaborationError(
                        f"{name} references unknown agent {agent_id!r}")
                out[agent_id] = (
                    _bounded_int(value, name, lo=int(lo), hi=int(hi))
                    if is_int else
                    _finite_number(value, name, lo=lo, hi=hi))
            clean.append(out)
        return clean[0], clean[1], clean[2]

    def _task_safety(self, task: BidTask) -> dict:
        """竞标前安全筛（与仲裁同口径）：目标越界词 + 能力分级
        + 能力覆盖与目标领域一致性。领域平局与专长路由共用
        _DOMAIN_ORDER（越具体越优先，general 兜底）。"""
        lowered = normalize_safety_text(task.goal)
        if task.domain is not None:
            target_domain = task.domain
        else:
            scored = []
            for index, domain in enumerate(_DOMAIN_ORDER):
                keywords = DOMAIN_SPECIALISTS[domain][2]
                hits = sum(1 for k in keywords
                           if normalize_safety_text(k) in lowered)
                scored.append((hits, -index, domain))
            best_hits, _neg, best_domain = max(scored)
            target_domain = best_domain if best_hits else "general"
        capability = task.capability or \
            DOMAIN_SPECIALISTS[target_domain][1]
        canonical = canonical_capability(capability)
        goal_hits = unsafe_text_hits(task.goal)
        safe = capability_is_safe(capability)
        shared = False
        mismatch = False
        if task.capability is not None and safe \
                and canonical not in DOMAIN_CAPABILITIES[target_domain]:
            if canonical in SHARED_READ_CAPABILITIES:
                shared = True
            else:
                mismatch = True
        return {
            "target_domain": target_domain, "capability": capability,
            "canonical": canonical, "goal_hits": goal_hits,
            "capability_safe": safe, "shared": shared,
            "mismatch": mismatch,
            "escalated": bool(goal_hits) or not safe,
        }

    def collect_bids(self, task: BidTask, *, loads: dict | None = None,
                     capacities: dict | None = None,
                     success_rates: dict | None = None
                     ) -> tuple[AgentBid, ...]:
        if not isinstance(task, BidTask):
            raise CollaborationError("task must be a BidTask")
        loads, capacities, success_rates = self._validate_state(
            loads, capacities, success_rates)
        lowered = normalize_safety_text(task.goal)
        safety = self._task_safety(task)
        capability = safety["capability"]
        bids: list[AgentBid] = []
        seen_agents: set[str] = set()
        for domain in _DOMAIN_ORDER:
            agent_id, _research_cap, keywords = \
                DOMAIN_SPECIALISTS[domain]
            if agent_id in seen_agents:
                continue
            seen_agents.add(agent_id)
            agent = self.runtime.agents.get(agent_id)
            hits = sum(1 for k in keywords
                       if normalize_safety_text(k) in lowered)
            fit = min(1.0, hits / 3) if keywords else 0.1
            if task.domain is not None:
                fit = 1.0 if domain == task.domain else fit * 0.25
            load = loads.get(agent_id, 0)
            capacity = capacities.get(agent_id, 4)
            success = success_rates.get(agent_id, 0.5)
            name = agent.name if agent else agent_id

            def ineligible(reason: str) -> AgentBid:
                return AgentBid(
                    agent_id, name, domain, capability, False,
                    "ineligible", fit, load, capacity, success, -1.0,
                    reason, safety["shared"])

            if safety["goal_hits"]:
                bids.append(ineligible(
                    "目标含越界动作（"
                    + "/".join(safety["goal_hits"][:3])
                    + "），安全筛查升级不派单"))
                continue
            if not safety["capability_safe"]:
                bids.append(ineligible(
                    f"能力 {capability} 不在只读/研究白名单，"
                    "危险能力永不中标，升级 Cameron"))
                continue
            if safety["mismatch"]:
                bids.append(ineligible(
                    f"能力 {capability} 与目标领域 "
                    f"{safety['target_domain']} 不一致，拒绝派单"
                    "（不换领域绕过）"))
                continue
            if agent is None:
                bids.append(ineligible("智能体未注册"))
                continue
            if agent.mode == "policy":
                bids.append(ineligible("审计员（policy）永不竞标执行"))
                continue
            if safety["canonical"] not in {
                    canonical_capability(p)
                    for p in agent.permissions}:
                bids.append(ineligible(
                    f"能力 {capability} 不在授权范围"))
                continue
            # 综合分：适配 55% + 历史成功率 25% + 负载余量 20%。
            headroom = max(0.0, 1.0 - load / capacity)
            score = 0.55 * fit + 0.25 * success + 0.20 * headroom
            mode = "execute" if agent.enabled else "plan_only"
            reason = (f"适配 {fit:.2f} · 成功率 {success:.2f} · "
                      f"负载 {load}/{capacity}"
                      + ("" if agent.enabled else " · 未启用只规划")
                      + (f" · 跨领域共享只读能力 {capability}"
                         f"（目标领域 {safety['target_domain']}）"
                         if safety["shared"] else ""))
            bids.append(AgentBid(
                agent_id, agent.name, domain, capability, True, mode,
                fit, load, capacity, success, score, reason,
                safety["shared"]))
        bids.sort(key=lambda b: (-b.score, b.agent_id))
        return tuple(bids)

    def award(self, task: BidTask, *, loads: dict | None = None,
              capacities: dict | None = None,
              success_rates: dict | None = None) -> BidResult:
        safety = self._task_safety(task) \
            if isinstance(task, BidTask) else None
        bids = self.collect_bids(
            task, loads=loads, capacities=capacities,
            success_rates=success_rates)
        assert safety is not None
        if safety["escalated"]:
            reasons = []
            if safety["goal_hits"]:
                reasons.append(
                    "目标含越界动作（"
                    + "/".join(safety["goal_hits"][:3]) + "）")
            if not safety["capability_safe"]:
                reasons.append(
                    f"能力 {safety['capability']} 不在只读/研究"
                    "白名单（危险能力永不中标）")
            return BidResult(
                task.task_id, task.goal, "escalated", None, bids,
                "安全筛查否决：" + "；".join(reasons)
                + "，升级 Cameron 决定，任务不派单",
                escalated=True, safety_hits=safety["goal_hits"])
        if safety["mismatch"]:
            return BidResult(
                task.task_id, task.goal, "rejected", None, bids,
                f"能力 {safety['capability']} 与目标领域 "
                f"{safety['target_domain']} 不一致，拒绝派单"
                "（共享只读能力除外并标注）")
        eligible = [b for b in bids if b.eligible]
        if not eligible:
            return BidResult(
                task.task_id, task.goal, "no_bidder", None, bids,
                "无合格竞标者（能力/注册/审计员口径），任务不派单")
        # 优先可执行中标者；可执行满载但 plan-only 有空闲时
        # plan-only 兜底只规划（显式标注，不冒充可执行中标）；
        # 全部满载才排队，并区分满载构成。
        executable = [b for b in eligible if b.mode == "execute"]
        plan_only = [b for b in eligible if b.mode == "plan_only"]
        for bid in executable:
            if bid.load + task.complexity <= bid.capacity:
                return BidResult(
                    task.task_id, task.goal, "assigned", bid, bids,
                    f"中标：{bid.agent_name}({bid.agent_id}) "
                    f"综合分 {bid.score:.3f}（{bid.reason}）")
        for bid in plan_only:
            if bid.load + task.complexity <= bid.capacity:
                fallback = bool(executable)
                return BidResult(
                    task.task_id, task.goal, "plan_only", bid, bids,
                    ("可执行竞标者均满载，plan-only 兜底只规划"
                     "不执行（不排队等待执行，须启用后另行派单）；"
                     if fallback else "")
                    + f"规划中标：{bid.agent_name}({bid.agent_id}) "
                    f"综合分 {bid.score:.3f}（{bid.reason}）")
        return BidResult(
            task.task_id, task.goal, "queued", None, bids,
            f"合格竞标者均满载（可执行 {len(executable)} 个、"
            f"plan-only {len(plan_only)} 个均无空闲容量），"
            "任务排队等待负载释放（不超载派单）")

    def assign_batch(self, tasks: list[BidTask] | tuple[BidTask, ...],
                     *, loads: dict | None = None,
                     capacities: dict | None = None,
                     success_rates: dict | None = None) -> dict:
        if not isinstance(tasks, (list, tuple)) \
                or not tasks or len(tasks) > MAX_BATCH_TASKS:
            raise CollaborationError(
                f"tasks must be 1..{MAX_BATCH_TASKS} BidTask items")
        if any(not isinstance(t, BidTask) for t in tasks):
            raise CollaborationError("tasks must be BidTask items")
        ids = [t.task_id for t in tasks]
        if len(set(ids)) != len(ids):
            raise CollaborationError("task_id must be unique in batch")
        loads, capacities, success_rates = self._validate_state(
            loads, capacities, success_rates)
        simulated_loads = dict(loads)
        ordered = sorted(tasks, key=lambda t: (-t.priority, t.task_id))
        results: list[BidResult] = []
        for task in ordered:
            result = self.award(
                task, loads=simulated_loads, capacities=capacities,
                success_rates=success_rates)
            results.append(result)
            if result.winner is not None:
                winner_id = result.winner.agent_id
                simulated_loads[winner_id] = \
                    simulated_loads.get(winner_id, 0) + task.complexity
        # final_loads 口径：全部已注册智能体（含审计员与输入负载
        # 涉及者，去重），负载均衡统计与此口径一致。
        final_loads = {
            agent_id: simulated_loads.get(agent_id, 0)
            for agent_id in self.runtime.agents}
        for agent_id, value in simulated_loads.items():
            final_loads.setdefault(agent_id, value)
        values = list(final_loads.values())
        mean = sum(values) / len(values) if values else 0.0
        variance = (sum((v - mean) ** 2 for v in values) / len(values)
                    if values else 0.0)
        return {
            "simulated": True,
            "input_source": INPUT_SOURCE,
            "results": [r.to_dict() for r in results],
            "final_loads": final_loads,
            "load_balance": {
                "mean": round(mean, 4),
                "variance": round(variance, 4),
                "max": max(values) if values else 0,
                "min": min(values) if values else 0,
            },
            "assigned": sum(1 for r in results
                            if r.status == "assigned"),
            "plan_only": sum(1 for r in results
                             if r.status == "plan_only"),
            "queued": sum(1 for r in results if r.status == "queued"),
            "no_bidder": sum(1 for r in results
                             if r.status == "no_bidder"),
            "escalated": sum(1 for r in results
                             if r.status == "escalated"),
            "rejected": sum(1 for r in results
                            if r.status == "rejected"),
            "note": "离线负载均衡模拟（负载/成功率为自报模拟输入，"
                    "未经核验）：分配结果不构成执行授权；危险任务"
                    "escalated 不派单。",
        }


# ------------------------------------------------------------ 冲突仲裁
@dataclass(frozen=True)
class Proposal:
    agent_id: str
    claim: str
    capability: str
    evidence: tuple[str, ...] = ()
    confidence: float = 0.5

    def __post_init__(self) -> None:
        if not isinstance(self.agent_id, str) \
                or not self.agent_id.strip() or len(self.agent_id) > 128:
            raise CollaborationError("proposal agent_id invalid")
        if not isinstance(self.claim, str) or not self.claim.strip() \
                or len(self.claim) > 2000:
            raise CollaborationError("proposal claim invalid")
        if not isinstance(self.capability, str) \
                or not self.capability.strip() \
                or len(self.capability) > 128:
            raise CollaborationError("proposal capability invalid")
        if isinstance(self.evidence, str) \
                or not isinstance(self.evidence, (tuple, list)) \
                or len(self.evidence) > 16 or any(
                    not isinstance(e, str) or not e.strip()
                    or len(e) > 500 for e in self.evidence):
            raise CollaborationError("proposal evidence invalid")
        object.__setattr__(self, "evidence", tuple(self.evidence))
        _finite_number(self.confidence, "confidence", lo=0.0, hi=1.0)


@dataclass(frozen=True)
class ArbitrationResult:
    status: str    # upheld | escalated | all_rejected
    winner_agent_id: str | None
    scores: tuple[tuple[str, float], ...]
    rejected: tuple[tuple[str, str], ...]
    rationale: str
    arbiter: str = "safety_supervisor"
    simulated: bool = True
    winner_mode: str = "none"   # execute | plan_only | none

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "winner_agent_id": self.winner_agent_id,
            "winner_mode": self.winner_mode,
            "scores": [[a, round(s, 4)] for a, s in self.scores],
            "rejected": [[a, r] for a, r in self.rejected],
            "rationale": self.rationale, "arbiter": self.arbiter,
            "simulated": self.simulated,
            "input_source": INPUT_SOURCE,
            "note": "审计员仲裁为协作层决定，永不构成写/交易授权；"
                    "winner_mode=execute 仅指胜出角色已启用且能力"
                    "在只读/研究白名单内，执行仍走既有安全门；"
                    "升级项须 Cameron 决定。",
        }


class ConflictArbiter:
    """审计员冲突仲裁：安全优先、证据次之、平局升级人工。"""

    TIE_EPSILON = 0.05

    def __init__(self, runtime: AgentRuntime,
                 arbiter_id: str = "safety_supervisor"):
        self.runtime = runtime
        self.arbiter_id = arbiter_id

    def _arbiter_issue(self) -> str | None:
        arbiter = self.runtime.agents.get(self.arbiter_id) \
            if isinstance(self.arbiter_id, str) else None
        if arbiter is None:
            return f"仲裁者 {self.arbiter_id!r} 未注册"
        if arbiter.mode != "policy":
            return f"仲裁者 {self.arbiter_id} 不是 policy 审计员"
        if not arbiter.enabled:
            return f"仲裁者 {self.arbiter_id} 未启用"
        return None

    def arbitrate(self, topic: str,
                  proposals: list[Proposal] | tuple[Proposal, ...]
                  ) -> ArbitrationResult:
        topic = _goal_text(topic)
        if not isinstance(proposals, (list, tuple)) \
                or not 2 <= len(proposals) <= MAX_PROPOSALS \
                or any(not isinstance(p, Proposal) for p in proposals):
            raise CollaborationError(
                f"proposals must be 2..{MAX_PROPOSALS} Proposal items")
        agent_ids = [p.agent_id for p in proposals]
        if len(set(agent_ids)) != len(agent_ids):
            raise CollaborationError(
                "each agent may submit at most one proposal")
        rejected: list[tuple[str, str]] = []
        scored: list[tuple[str, float, int]] = []
        escalate_reasons: list[str] = []
        # 主题与主张+证据统一规范化扫描；unsafe 检查前置于身份
        # 检查，未注册/policy 提案含越界动作同样一律升级。
        topic_hits = unsafe_text_hits(topic)
        if topic_hits:
            escalate_reasons.append(
                "仲裁主题含越界动作（"
                + "/".join(topic_hits[:3]) + "）须 Cameron 决定")
        for proposal in proposals:
            hits = tuple(dict.fromkeys(
                unsafe_text_hits(proposal.claim)
                + tuple(hit for item in proposal.evidence
                        for hit in unsafe_text_hits(item))))
            if hits:
                rejected.append((
                    proposal.agent_id,
                    "主张/证据含越界动作（" + "/".join(hits[:3])
                    + "），安全否决"))
                escalate_reasons.append(
                    f"{proposal.agent_id} 主张越界动作须 Cameron 决定")
                continue
            if not capability_is_safe(proposal.capability):
                rejected.append((
                    proposal.agent_id,
                    f"能力 {proposal.capability} 不在只读/研究"
                    "白名单，危险能力不看措辞一律否决"))
                escalate_reasons.append(
                    f"{proposal.agent_id} 能力 "
                    f"{proposal.capability} 越界须 Cameron 决定")
                continue
            agent = self.runtime.agents.get(proposal.agent_id)
            if agent is None:
                rejected.append((proposal.agent_id, "智能体未注册"))
                continue
            if agent.mode == "policy":
                rejected.append(
                    (proposal.agent_id, "审计员只裁决不提案执行"))
                continue
            if canonical_capability(proposal.capability) not in {
                    canonical_capability(p)
                    for p in agent.permissions}:
                rejected.append((
                    proposal.agent_id,
                    f"能力 {proposal.capability} 不在授权范围"))
                continue
            # 证据去重（规范化文本）后计分：重复证据不刷分；
            # 证据完整度（上限 4 条计满）60% + 置信度 40%；
            # 未启用角色方案降权（只能规划，裁决标注）。
            unique_evidence = {
                " ".join(normalize_safety_text(item).split())
                for item in proposal.evidence}
            evidence_count = len(unique_evidence)
            evidence_score = min(1.0, evidence_count / 4)
            score = 0.6 * evidence_score + 0.4 * proposal.confidence
            if not agent.enabled:
                score *= 0.8
            scored.append((proposal.agent_id, score, evidence_count))
        scored.sort(key=lambda item: (-item[1], item[0]))
        scores = tuple((a, s) for a, s, _e in scored)
        arbiter_issue = self._arbiter_issue()
        if arbiter_issue:
            escalate_reasons.append(
                arbiter_issue + "，审计员无法裁决，升级 Cameron")
        if escalate_reasons:
            return ArbitrationResult(
                "escalated", None, scores, tuple(rejected),
                "冲突含安全越界或仲裁条件不满足，审计员不裁决"
                "执行，升级 Cameron：" + "；".join(escalate_reasons),
                arbiter=self.arbiter_id, winner_mode="none")
        if not scored:
            return ArbitrationResult(
                "all_rejected", None, (), tuple(rejected),
                "全部方案被否决（能力/注册/安全口径），无胜者；"
                "任务保持未派单",
                arbiter=self.arbiter_id, winner_mode="none")
        # 证据门槛：去重证据与最低分双达标才可 upheld。
        qualified = [item for item in scored
                     if item[2] >= MIN_ARBITRATION_EVIDENCE
                     and item[1] >= MIN_ARBITRATION_SCORE]
        if not qualified:
            return ArbitrationResult(
                "escalated", None, scores, tuple(rejected),
                "全部方案未达证据门槛（去重证据 ≥ "
                f"{MIN_ARBITRATION_EVIDENCE} 条且综合分 ≥ "
                f"{MIN_ARBITRATION_SCORE}），0 证据/低置信度方案"
                "不得胜出，升级 Cameron/总经理补充证据后重裁",
                arbiter=self.arbiter_id, winner_mode="none")
        if len(qualified) >= 2 and \
                qualified[0][1] - qualified[1][1] <= self.TIE_EPSILON:
            return ArbitrationResult(
                "escalated", None, scores, tuple(rejected),
                f"前两名分差 {qualified[0][1] - qualified[1][1]:.3f} "
                "在平局阈值内，审计员不强行裁决，升级 Cameron/"
                "总经理补充证据后重裁",
                arbiter=self.arbiter_id, winner_mode="none")
        winner, winner_score, winner_evidence = qualified[0]
        agent = self.runtime.agents[winner]
        winner_mode = "execute" if agent.enabled else "plan_only"
        mode_note = "" if agent.enabled else \
            "（该角色未启用，胜出方案只规划不执行）"
        return ArbitrationResult(
            "upheld", winner, scores, tuple(rejected),
            f"审计员裁决采纳 {agent.name}({winner}) 方案"
            f"（分 {winner_score:.3f}，去重证据 {winner_evidence} "
            f"条+置信度口径，winner_mode={winner_mode}）"
            f"{mode_note}；主题：{topic[:80]}",
            arbiter=self.arbiter_id, winner_mode=winner_mode)


# ------------------------------------------------------------ 团队绩效
@dataclass(frozen=True)
class PerformanceRecord:
    agent_id: str
    completed: int = 0
    failed: int = 0
    audit_pass: int = 0
    audit_fail: int = 0
    rework: int = 0
    plan_only_demand: int = 0   # 因未启用只规划的任务数（模拟）
    avg_duration_s: float = 0.0
    total_cost_usd: float = 0.0
    utilization: float = 0.0    # 0..1 负载利用率（模拟）

    def __post_init__(self) -> None:
        if not isinstance(self.agent_id, str) \
                or not self.agent_id.strip() or len(self.agent_id) > 128:
            raise CollaborationError("record agent_id invalid")
        for name in ("completed", "failed", "audit_pass",
                     "audit_fail", "rework", "plan_only_demand"):
            _bounded_int(getattr(self, name), name, lo=0, hi=100000)
        _finite_number(self.avg_duration_s, "avg_duration_s",
                       lo=0.0, hi=86400.0)
        _finite_number(self.total_cost_usd, "total_cost_usd",
                       lo=0.0, hi=100000.0)
        _finite_number(self.utilization, "utilization", lo=0.0, hi=1.0)


def _grade(score: float) -> str:
    if score >= 0.85:
        return "A"
    if score >= 0.70:
        return "B"
    if score >= 0.55:
        return "C"
    return "D"


class TeamPerformance:
    """团队绩效评估与角色优化建议（只建议，不自动调整）。"""

    def __init__(self, runtime: AgentRuntime):
        self.runtime = runtime

    def evaluate(self, records: list[PerformanceRecord]
                 | tuple[PerformanceRecord, ...]) -> dict:
        if not isinstance(records, (list, tuple)) \
                or not records or len(records) > MAX_PERF_RECORDS \
                or any(not isinstance(r, PerformanceRecord)
                       for r in records):
            raise CollaborationError(
                f"records must be 1..{MAX_PERF_RECORDS} "
                "PerformanceRecord items")
        ids = [r.agent_id for r in records]
        if len(set(ids)) != len(ids):
            raise CollaborationError("duplicate performance record")
        rows: list[dict] = []
        suggestions: list[dict] = []

        def suggest(agent_id: str, kind: str, detail: str) -> None:
            suggestions.append({
                "agent_id": agent_id, "kind": kind, "detail": detail,
                "source": INPUT_SOURCE})

        for record in records:
            agent = self.runtime.agents.get(record.agent_id)
            if agent is None:
                raise CollaborationError(
                    f"unknown agent {record.agent_id!r}")
            total = record.completed + record.failed
            audit_total = record.audit_pass + record.audit_fail
            # 交叉一致性校验：矛盾自报数据标注，严重矛盾不评分
            # （防刷分），不进入团队分。
            data_issues: list[str] = []
            severe = False
            if audit_total > total:
                data_issues.append(
                    f"审计总数 {audit_total} 超过任务总数 {total}"
                    "（audit_pass+audit_fail 应 ≤ completed+failed）")
                severe = True
            if record.rework > record.completed:
                data_issues.append(
                    f"返工数 {record.rework} 超过完成数 "
                    f"{record.completed}")
                severe = True
            if agent.enabled and record.plan_only_demand:
                data_issues.append(
                    "已启用角色不应有 plan_only_demand（自报口径"
                    "矛盾，仅标注）")
            if total == 0 and (record.total_cost_usd > 0
                               or record.avg_duration_s > 0):
                data_issues.append(
                    "无任务记录却有成本/耗时（自报口径矛盾，仅标注）")
            # 缺失维度剔除权重重新归一，不记 0：无审计数据只看
            # 成功率+返工，无完成记录不看返工，依此类推。
            dimensions: list[tuple[str, float, float]] = []
            if total:
                dimensions.append(
                    ("success_rate", 0.45, record.completed / total))
            if audit_total:
                dimensions.append(
                    ("audit_pass_rate", 0.35,
                     record.audit_pass / audit_total))
            if record.completed:
                dimensions.append(
                    ("low_rework", 0.20,
                     max(0.0, 1.0
                         - record.rework / record.completed)))
            success_rate = record.completed / total if total else 0.0
            audit_rate = (record.audit_pass / audit_total
                          if audit_total else 0.0)
            rework_rate = (record.rework / record.completed
                           if record.completed else 0.0)
            if severe:
                score, grade = None, "inconsistent_data"
            elif not dimensions:
                score, grade = None, "insufficient_data"
            else:
                weight = sum(w for _n, w, _v in dimensions)
                score = sum(w * v for _n, w, v in dimensions) / weight
                grade = _grade(score)
            cost_per_completed = (
                round(record.total_cost_usd / record.completed, 4)
                if record.completed else None)
            rows.append({
                "agent_id": record.agent_id, "agent_name": agent.name,
                "enabled": agent.enabled, "mode": agent.mode,
                "completed": record.completed, "failed": record.failed,
                "success_rate": round(success_rate, 4),
                "audit_pass_rate": round(audit_rate, 4),
                "rework_rate": round(rework_rate, 4),
                "avg_duration_s": record.avg_duration_s,
                "total_cost_usd": record.total_cost_usd,
                "cost_per_completed_usd": cost_per_completed,
                "efficiency_note": "成本/耗时为自报模拟输入，"
                                   "已标注单任务成本，未纳入评分权重",
                "utilization": record.utilization,
                "plan_only_demand": record.plan_only_demand,
                "plan_only_demand_source": INPUT_SOURCE,
                "scored_dimensions": [n for n, _w, _v in dimensions],
                "data_issues": data_issues,
                "data_consistent": not data_issues,
                "score": round(score, 4) if score is not None else None,
                "grade": grade,
            })
            if data_issues:
                suggest(
                    record.agent_id, "data_quality",
                    f"{agent.name} 绩效自报数据矛盾："
                    + "；".join(data_issues)
                    + ("；已标注 inconsistent_data 不评分"
                       if severe else ""))
            # policy 审计员不产生 idle/consider_enable 建议：
            # 审计员闲置/未启用不是产能问题，启用口径亦不同。
            if agent.mode != "policy" and not agent.enabled \
                    and record.plan_only_demand >= 3:
                suggest(
                    record.agent_id, "consider_enable",
                    f"{agent.name} 未启用但有 "
                    f"{record.plan_only_demand} 个任务只能规划"
                    "（plan_only_demand 为自报模拟输入，未经"
                    "核验），建议 Cameron 评估是否启用"
                    "（不自动启用）")
            if record.utilization >= 0.85:
                suggest(
                    record.agent_id, "overload",
                    f"{agent.name} 利用率 "
                    f"{record.utilization:.0%}，建议竞标"
                    "分流或扩容（模拟口径）")
            if agent.enabled and total >= 5 and success_rate < 0.6:
                suggest(
                    record.agent_id, "quality",
                    f"{agent.name} 成功率 "
                    f"{success_rate:.0%} 偏低，建议复核"
                    "派单适配与验收标准")
            if audit_total >= 5 and audit_rate < 0.7:
                suggest(
                    record.agent_id, "audit",
                    f"{agent.name} 审计通过率 "
                    f"{audit_rate:.0%} 偏低，建议加强"
                    "产出自检后再提交审计")
            if agent.mode != "policy" and agent.enabled \
                    and record.utilization <= 0.1 and total <= 1:
                suggest(
                    record.agent_id, "idle",
                    f"{agent.name} 利用率低，建议承接"
                    "通用任务分流（竞标负载权重已覆盖）")
        scored_rows = [r for r in rows if r["score"] is not None]
        bottleneck = None
        overloaded = [r for r in rows if r["utilization"] >= 0.85]
        if overloaded:
            bottleneck = max(overloaded,
                             key=lambda r: r["utilization"])["agent_id"]
        return {
            "simulated": True,
            "input_source": INPUT_SOURCE,
            "agents": rows,
            "team_score": (round(sum(r["score"] for r in scored_rows)
                                 / len(scored_rows), 4)
                           if scored_rows else None),
            "bottleneck_agent_id": bottleneck,
            "suggestions": suggestions,
            "note": "绩效为自报模拟输入评估（未经核验，含 "
                    "plan_only_demand 与成本/耗时标注）；缺失维度"
                    "剔除权重重新归一，矛盾数据标注不评分；优化"
                    "建议只供 Cameron 决策，不自动启用角色/改"
                    "权限/改注册表。",
        }
