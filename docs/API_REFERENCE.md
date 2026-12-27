# 轩哥AI智能体平台 · API 参考（自动生成）

> 平台版本 1.1.0；由 `py tools\docs_check.py generate-api` 从源码 AST 生成，请勿手改。
> 只收录顶层公开模块/类/函数；私有实现（下划线开头）不构成稳定 API。签名默认值一律渲染 =…，docstring 已转义脱敏。模型/工具输出永不构成授权，安全口径见 [ARCHITECTURE.md](ARCHITECTURE.md) 与 [USER_MANUAL.md](USER_MANUAL.md)。

覆盖 127 个公开模块、441 个公开类、407 个公开函数。

## xg_platform.acceptance

全平台整合验收（v1.1 正式版）：模拟 Cameron 一天使用，逐项判定。

- `class SandboxBuildError` — 沙箱搭建拒绝（链接/特殊文件/超限），fail-closed。
- `check_docs(root: Path \| None=…)` — 文档一致性：手册命令真实存在、版本一致、CHANGELOG 当前基线。
- `paper_lab_probe()` — v0.9 paper_lab 真实行为校验（验收与 doctor 共用，只读模拟）。
- `multimodal_deepening_probe()` — v0.9 多模态深化真实行为校验（验收与 doctor 共用）。
- `integration_drill_checklist_probe(root: Path \| None=…)` — v1.0 上线清单草案只读校验（验收与 doctor 共用，不跑演练）。
- `integration_drill_probe(root: Path \| None=…)` — v1.0 全平台整合演练真实行为校验（验收用，隔离离线）。
- `documentation_probe(root: Path \| None=…)` — v1.0 文档完整性只读校验（验收与 doctor 共用）。
- `daily_utility_probe(root: Path \| None=…, data_dir: Path \| None=…)` — v1.1 日常实用化真实行为校验（验收与 doctor 共用）。
- `run_acceptance(root: Path \| None=…, data_dir: Path \| None=…, *, isolated: bool=…, deadline_seconds: float=…)` — 跑整合验收并返回报告 dict（逐项结果 + caveats 披露）。
- `format_acceptance(report: dict)`

## xg_platform.agent_autonomy

智能体自主性深化：自规划（子目标树）+ 自检 + 经验复用。

- `class AutonomyError`
- `class SubGoal`；公开方法：`to_dict`
- `class GoalPlan`；公开方法：`leaves`、`budget_feasible`、`execution_order`、`validate`、`to_dict`、`render_tree`
- `class HierarchicalGoalPlanner` — 确定性自规划器：目标描述 -&gt; 子目标树 + 依赖 + 预算分配。；公开方法：`plan`、`decompose`
- `class SelfCheckResult`；公开方法：`to_dict`
- `apply_strategy(task: str, strategy: str)`
- `class StepSelfChecker` — 步产出质量自评：完整性（产出/摘要/审计/验收标记）+；公开方法：`evaluate`
- `class PlanTemplate`；公开方法：`to_dict`
- `class ExperienceTemplateStore` — 成功路径模板库：完成+审计 PASS 的目标计划沉淀与语义复用。；公开方法：`record`、`list`、`seed_from_completed_goals`、`find_similar`、`plan_for_goal`

## xg_platform.agent_chat

智能体本地对话入口（规则理解 + 复合任务服务，全离线）。

- `class RoutedTask`
- `route_task(text: str)` — 确定性规则理解层：口语/错别字归一后领域路由+工具选择。
- `class AgentTaskStore` — 对话/定时任务历史（仪表盘最近任务与 /tasks 的数据源）。；公开方法：`record`、`recent`、`count`
- `pending_approvals(data_dir: Path)` — 只读查看审批队列（不创建 DB、不做决定）。
- `class ChatReply`；公开方法：`to_dict`、`render`
- `class AgentChatService` — 本地对话服务：命令 + 自然语言任务 + 定时巡检执行入口。；公开方法：`handle_text`、`run_scheduled_job`、`tick_scheduler`、`run_queued_task`、`tick_queue`、`tick_rules`、`tick_all`、`handle_command`
- `build_chat_service(*, root: Path \| None=…, data_dir: Path \| None=…, registry_path: Path \| None=…, enable_session_executor: bool=…, enable_web_fetch: bool=…, enable_code_sandbox: bool=…, enable_local_model: bool=…, loc`

## xg_platform.agent_core

智能体核心能力：多角色协作、任务 DAG 调度、长期记忆（全离线）。

- `validate_memory_namespace(namespace: str)`
- `class MemoryRecord`
- `effective_importance(importance: float, *, created_at: Any, last_accessed_at: Any=…, access_count: Any=…, now: datetime \| None=…, half_life_days: float=…)` — 有效重要性 = 原始重要性 × 时间衰减 × 访问加成（封顶 1）。
- `class AgentMemoryStore` — 长期记忆：重要性、过期、标签、关键词召回与角色命名空间隔离。；公开方法：`remember`、`recall`、`semantic_recall`、`purge_expired`、`count`、`namespace_counts`、`recent`、`decay_report`
- `class TaskEnvelope` — 角色间派单信封：目标/上下文/验收标准缺一不可。
- `class AuditVerdict`
- `class RolePermissionError`
- `class CoordinationAudit` — 协调审计：派单/复核全流程 append-only 落表。；公开方法：`record`、`events`
- `class MultiAgentCoordinator` — 总经理派单、审计员只读复核；角色权限隔离。；公开方法：`delegate`、`audit_review`
- `class NodeSpec`
- `class NodeOutcome`；公开方法：`transition`
- `class NodeExecutionError` — 节点执行失败；retryable=False 时不重试。
- `validate_dag(nodes: tuple[NodeSpec, ...])` — 校验唯一性/依赖存在/无环，返回拓扑序。
- `class DagScheduler` — 拓扑调度：重试、失败策略、进度状态机。executor 由调用方注入，；公开方法：`run`
- `class MockPlanner` — 确定性 Mock 规划器：复合任务 -&gt; 只读执行/汇总/审计三节点 DAG。；公开方法：`decompose`
- `class CompositeResult`
- `class CompositeAgentService` — 端到端：召回记忆 -&gt; 分解 DAG -&gt; 多角色执行 -&gt; 审计 -&gt; 沉淀。；公开方法：`run_composite`

## xg_platform.agent_goals

智能体自主任务循环：目标驱动多步推进（全离线、Mock 规划器）。

- `class GoalError`
- `class Goal`；公开方法：`to_dict`
- `class StepResult` — 单步执行结果（executor 返回）。cost 为模拟记账 USD。
- `class GoalRunResult`；公开方法：`to_dict`
- `default_lifetime_budget(max_steps: int, max_cost_usd: Any)` — 终身预算默认值：单次预算 × 倍数，不超过终身硬顶。
- `class GoalStore` — 目标/步骤/循环审计持久化（与 agent_tasks 同库）。；公开方法：`create`、`get`、`list`、`update`、`claim_run`、`cumulative_cost_usd`、`cumulative_steps`、`family_lifetime`、`lifetime_usage`、`begin_step`、`finish_step`、`record_step`、`steps`、`steps_by_ids`、`audit`、`audit_events`、`recover_interrupted`
- `class MockGoalPlanner` — 确定性 Mock 目标规划器：描述按连接词拆子任务。；公开方法：`decompose`
- `default_reviewer(goal: Goal, steps: list[dict], combined_output: str)` — 审计员验收（离线规则版）：步骤全成功 + 验收标记齐全。
- `class GoalRunner` — 自主循环：执行 -&gt; 评估 -&gt; 决定下一步，预算硬上限。；公开方法：`build_plan`、`run`

## xg_platform.agent_improvement

智能体自我改进循环：任务复盘、策略调整、能力评估（全离线）。

- `class ReviewRecord`；公开方法：`to_dict`
- `class PlannerAdjustment` — 规划器参考历史复盘的调整：只加验证/重试，不放宽边界。；公开方法：`to_dict`
- `build_review(*, task_id: str, kind: str, category: str, status: str, verdict: str \| None=…, summary: str=…, goal: str=…, recalled_memories: int=…, steps: int \| None=…)` — 规则版复盘生成（Mock 分析，确定性）。
- `class ImprovementStore` — 复盘持久化（与 agent_tasks/agent_goals 同库 agent_state）。；公开方法：`save`、`recent`、`category_stats`、`count`
- `class ImprovementEngine` — 复盘生成 + 高重要性记忆沉淀 + 规划调整建议。；公开方法：`review`、`planner_adjustment`
- `collect_evaluation(data_dir: str \| Path)` — 聚合能力评估；缺失/损坏数据源降级为 None/空，不崩溃。
- `format_evaluation(report: dict)`

## xg_platform.agent_runtime

受限专业智能体运行框架。当前只生成规划，不调用工具或执行副作用。

- `class AgentRequest`
- `class AgentResult`
- `class AgentHandler`；公开方法：`handle`
- `class SafePlanningAgent` — 通用规划处理器：只整理任务意图，不访问文件、网络或外部工具。；公开方法：`handle`
- `class AgentRuntime` — 权限最小化的 agent dispatcher；不允许模型或 agent 自行提升权限。；公开方法：`dispatch`

## xg_platform.agent_scheduler

本地定时任务调度（单步 tick、无常驻进程、只读巡检）。

- `next_daily_run(daily_time: str, *, after: datetime)` — 下一次每日时刻（严格晚于 after，使用 after 的时区）。
- `class ScheduledJob`
- `class ScheduledRun`
- `class TickOutcome`
- `class AgentScheduler` — SQLite 定时任务表 + 单步 tick。；公开方法：`add_job`、`get_job`、`list_jobs`、`set_enabled`、`remove_job`、`recent_runs`、`alerts`、`tick`

## xg_platform.asymmetric_signing

Ed25519 非对称签名骨架（v0.6，离线、纯标准库）。

- `class AsymmetricSigningError` — 非对称签名/钉住输入不合法（fail-closed）。
- `public_key_from_seed(seed: bytes)`
- `sign_message(seed: bytes, message: bytes)` — RFC 8032 确定性签名（同种子+消息恒同签名）。
- `verify_message(public_key: bytes, signature: bytes, message: bytes)` — 验签：畸形/小阶/非规范一律 False，不抛异常泄漏细节。
- `validate_public_key(public_key: Any)`
- `parse_public_key_hex(value: Any)`
- `key_id_for_public_key(public_key: bytes)`
- `fingerprint_for_public_key(public_key: bytes)`
- `class SigningKeypair` — 本机 Ed25519 密钥对。种子永不外发/入日志（repr 隐藏）。；公开方法：`public_key_hex`、`key_id`、`fingerprint`、`sign`、`sign_payload`、`public_dict`
- `create_signing_keypair(seed: bytes \| None=…, *, now: datetime \| None=…)`
- `validate_signature_block(block: Any)` — 签名块严 schema（格式/公钥点/key_id 绑定），不验签名本身。
- `verify_signature_block(payload: dict, block: Any, *, context: str)` — 数学验签（自报公钥）：只证明持有对应私钥，不证明身份。
- `save_signing_keypair(keypair: SigningKeypair, path: Path, *, overwrite: bool=…)`
- `load_signing_keypair(path: Path)`
- `class PinnedPublicKey`；公开方法：`public_key`、`key_id`、`fingerprint`、`not_before_dt`、`expires_dt`、`valid_at`、`to_dict`、`from_dict`
- `class PinStore` — 本地公钥钉住表：每实例至多一把 active，旧钥 retiring 过渡。；公开方法：`pins_for`、`active_pin`、`has_valid_pin`、`has_any_pin`、`has_revoked_pin`、`pin`、`revoke`、`verify_payload`、`rotate`、`to_dict`、`save`、`load`
- `build_rotation_proof(instance_id: str, old_keypair: SigningKeypair, new_keypair: SigningKeypair, *, now: datetime \| None=…, ttl_seconds: int=…)` — 生成轮换证明（旧钥授权 + 新钥持有证明，双签同一载荷）。
- `asymmetric_signing_status(pin_store: PinStore \| None=…)`

## xg_platform.automation_deepening

自动化深化（v0.8）：规则链分析、定时日历、效果评估。

- `analyze_rule_chains(rules: list[dict])` — 静态分析规则链图。rules 为规则 dict 列表。
- `collect_rule_chains(data_dir: str \| Path)` — 从库只读收集规则并分析链；有界查询、损坏行降级。
- `format_rule_chains(data: dict)`
- `build_schedule_calendar(data_dir: str \| Path, *, start: datetime \| None=…, days: int=…, now: datetime \| None=…)` — 定时任务+定时规则未来 days 天日历投影（只读、有界）。
- `format_schedule_calendar(data: dict)`
- `evaluate_automation_effectiveness(data_dir: str \| Path, *, days: int=…, now: datetime \| None=…, manual_minutes: dict \| None=…)` — 近 days 天自动化效果评估（只读，SQL 聚合有界）。
- `format_effectiveness(data: dict)`

## xg_platform.automation_rules

事件驱动自动化规则（IFTTT 式：当 &lt;事件&gt; 则 &lt;动作&gt;）。

- `class RuleError` — 规则定义/操作被拒绝（越权动作、参数非法等）。
- `validate_condition(event_type: str, condition: Any)`
- `validate_action(action_type: str, params: Any)`
- `class AutomationRule`；公开方法：`to_dict`
- `class RuleEngine` — 规则存储 + tick 评估。action_runner 可注入（测试/扩展），；公开方法：`add_rule`、`list_rules`、`get_rule`、`set_enabled`、`remove_rule`、`audit_log`、`executions`、`tick`
- `collect_rules(data_dir: str \| Path)` — 仪表盘/状态聚合：只读查询，缺失/损坏降级，不崩溃不建表。
- `format_rules(data: dict)`

## xg_platform.benchmark

平台性能基准：各模块耗时测量（离线、零成本、隔离数据）。

- `run_benchmarks(*, root: Path \| None=…, memory_items: int=…, knowledge_items: int=…, recall_iterations: int=…, search_iterations: int=…, task_iterations: int=…, include_task: bool=…)` — 隔离环境跑基准；返回可 JSON 序列化的结果字典。
- `save_benchmark(data_dir: Path, result: dict)` — 原子保存基准结果到 data/benchmark.json（仪表盘读取）。
- `collect_benchmark(data_dir: Path)` — 仪表盘只读读取最近基准；缺失/损坏优雅降级，不创建文件。
- `format_benchmark(result: dict)`

## xg_platform.candle_data

Public historical candle import \(OKX public market data, no key\).

- `class CandleDataError`
- `build_candles_url(inst_id: str, bar: str, *, limit: int=…, after: int \| None=…)`
- `parse_candle_rows(payload: Any)` — Parse an OKX candles payload into ascending, confirmed candles.
- `fetch_candles(inst_id: str=…, bar: str=…, *, pages: int=…, transport: Transport \| None=…, sleep: Callable[[float], None]=…, rate_limit_seconds: float=…, timeout: float=…)` — Fetch up to ''pages'' * 300 candles, newest page first, paginating
- `candle_file(inst_id: str, bar: str, directory: str \| Path \| None=…)`
- `save_candles(candles: list[Candle], inst_id: str, bar: str, *, directory: str \| Path \| None=…, fetched_at: str \| None=…)`
- `load_candles(path: str \| Path)` — Load a local candle file behind the fenced read.

## xg_platform.cli

本地管理命令行：提供查询、规划预览和安全的任务登记，不执行实际动作。

- `build_parser()`
- `main(argv: list[str] \| None=…)`

## xg_platform.code_sandbox

代码执行沙箱工具（code.run / test.run，强隔离、默认禁用）。

- `class SandboxRejectedError` — 静态校验拒绝（危险代码/越界路径），执行前 fail-closed。
- `class CodeSandboxConfig`；公开方法：`from_file`
- `validate_code(code: str)` — AST 静态校验；危险构造抛 SandboxRejectedError。
- `validate_test_path(path: str)` — 仅 tests/test_*.py 相对路径；越界/不存在拒绝。
- `run_code_sandbox(code: str, *, timeout_seconds: int \| None=…, config: CodeSandboxConfig \| None=…)` — 校验后在隔离子进程执行代码片段，返回结构化结果。
- `run_project_test(path: str, *, timeout_seconds: int \| None=…, config: CodeSandboxConfig \| None=…)` — 跑 tests/ 白名单内单个测试文件，返回结果摘要。
- `code_run(arguments: dict[str, Any])` — 工具 handler（能力 ''code.run''）：默认禁用，fail-closed。
- `test_run(arguments: dict[str, Any])` — 工具 handler（能力 ''tests.run''）：默认禁用，fail-closed。

## xg_platform.collaboration

只规划的多智能体协作：规则拆解、权限校验、分派预览与结果汇总。

- `class SubtaskSpec`
- `class CollaborationResult`
- `class RuleBasedTaskDecomposer` — 基于关键词的可预测拆解器；只选择角色，不授予或提升权限。；公开方法：`decompose`
- `class CollaborationService` — 不会启动工具或副作用，只调用 AgentRuntime 的安全规划处理器。；公开方法：`coordinate`

## xg_platform.commander_service

总指挥服务：安全策略、记忆检索、协作规划与模型辅助；绝不执行任务。

- `class CommanderService`；公开方法：`submit`

## xg_platform.conversation

对话上下文与意图理解增强（规则/Mock 驱动，全离线）。

- `class ConversationContext`；公开方法：`to_state`、`from_state`
- `class Clarification`
- `class ConversationStore` — 会话状态与轮次持久化（agent_state.sqlite3 内两张表）。；公开方法：`validate_session_id`、`load`、`save`、`record_turn`、`recent_turns`、`reset`
- `resolve_references(text: str, ctx: ConversationContext)` — 把指代替换成上下文实体；缺上下文时返回澄清问题。
- `is_repeat_request(text: str)`
- `is_task_recall(text: str)`
- `class Negation`
- `detect_negation(text: str)`
- `class CompoundSegment` — 复合子指令：文本 + 与上一步的依赖关系（顺序永不重排）。
- `split_compound_detailed(text: str)` — 拆复合指令为有序子指令（含连接词与依赖标记）。
- `split_compound(text: str)` — 拆复合指令为有序子指令文本；非复合返回单元素列表。
- `detect_clarification(text: str)` — 缺关键参数时反问，而不是猜一个默认落点执行。
- `build_from_clarification_answer(pending: dict, answer: str)` — 把用户对澄清问题的回答拼回完整指令；拼不出返回 None。
- `suggest_next_steps(*, status: str, action: str, tool_id: str \| None, pending_approvals: int=…, unack_alerts: int=…, last_path: str \| None=…)` — 基于任务结果与平台状态的下一步建议（仅提示，不自动执行）。

## xg_platform.cost_guard

Offline cost reservation and accounting gate; no network or credential access.

- `class PriceSnapshot`；公开方法：`fingerprint`
- `class CostPolicy`
- `class CostBudgetExceeded`
- `class DuplicateRequestError` — An idempotency key has already been reserved or processed.
- `class CostLedger` — SQLite persistent ledger; reservations count against daily/monthly caps.；公开方法：`consume_request_slot`、`request_usage`、`reserve`、`settle`、`release`、`pending`、`summary`

## xg_platform.credential_store

Credential-store contract and fail-closed default.

- `class CredentialStoreDisabledError` — Raised when secret access is not explicitly enabled.
- `class CredentialStore` — Minimal secret-store contract.；公开方法：`get`、`set`、`delete`
- `validate_credential_name(name: str)` — Validate a stable logical key name without echoing caller input.
- `validate_secret_value(secret: str)` — Validate secret shape; never include secret material in exceptions.
- `class DisabledCredentialStore` — Fail-closed placeholder used until explicit implementation approval.；公开方法：`get`、`set`、`delete`

## xg_platform.daily_utility

日常实用化：快捷任务模板库 + 晨间简报（v1.1，离线零成本）。

- `class DailyUtilityError` — 模板/简报参数或存储不合法（fail-closed）。
- `class TemplateParam` — 模板参数规格：kind=text\|path\|keyword\|int\|choice。；公开方法：`to_dict`
- `class TaskTemplate` — 快捷任务模板：参数化任务文本 + 风险口径（只渲染不派发）。；公开方法：`to_dict`
- `load_custom_templates(data_dir: str \| Path)` — 读自定义模板；文件不存在返回空，损坏/链接 fail-closed。
- `add_custom_template(data_dir: str \| Path, template: TaskTemplate)` — 显式添加自定义模板（不覆盖内置/已有，fail-closed）。
- `remove_custom_template(data_dir: str \| Path, template_id: str)` — 删除自定义模板；内置模板不可删，不存在返回 False。
- `list_templates(data_dir: str \| Path \| None=…, *, category: str \| None=…)` — 模板库列表：内置 + 自定义（自定义损坏如实报错不静默）。
- `get_template(template_id: str, data_dir: str \| Path \| None=…)`
- `render_template(template_id: str, params: dict \| None=…, *, data_dir: str \| Path \| None=…)` — 一键参数化渲染：只生成任务文本+路由预览，永不派发。
- `ro_rows_state(db_path: Path, query: str, params: tuple=…)` — 只读查询三态：ok / uninitialized（缺库缺表）/ unavailable。
- `build_morning_briefing(root: Path \| None=…, data_dir: Path \| None=…, *, now: datetime \| None=…, precollected: dict \| None=…)` — 晨间简报聚合（只读）：健康/告警/审批/队列/目标/任务/调度。
- `render_briefing_markdown(briefing: dict)` — 简报 Markdown 渲染（所有插值转义，空/不可读状态诚实）。
- `daily_utility_status(data_dir: str \| Path \| None=…)` — 日常实用化状态口径（doctor/验收只读复核用）。

## xg_platform.data_backup

平台数据备份 / 恢复演练 / 数据清理（零成本、离线）。

- `class BackupError` — 备份/恢复/清理的 fail-closed 错误。
- `is_secret_name(name: str)`
- `signing_key_path(root: Path)`
- `backup_signing_status(root: Path)` — 只报密钥是否存在与指纹，永不回显密钥值。
- `is_encrypted_backup(path: Path)` — 按魔数判定加密容器（不信扩展名）。
- `collect_backup_sources(root: Path)` — \(源路径, 包内 arcname, kind\)；密钥/隐藏/链接文件/侧车
- `list_backups(backup_dir: Path)` — 按文件名（时间戳）升序的备份 zip 列表。
- `create_backup(root: Path, backup_dir: Path \| None=…, *, keep: int=…, now: datetime \| None=…, encrypt: bool=…, passphrase: str \| None=…, exclude_from_rotation: Path \| None=…)` — 一键备份（HMAC 签名；可选口令加密）并轮转。
- `verify_backup(zip_path: Path, *, root: Path \| None=…, passphrase: str \| None=…, allow_unsigned_legacy: bool=…)` — 校验清单哈希/大小/密钥排除；不解压到现网。
- `restore_drill(zip_path: Path, target_dir: Path \| None=…, *, root: Path \| None=…, passphrase: str \| None=…, allow_unsigned_legacy: bool=…)` — 恢复演练：解压到全新目录并全量校验，绝不触碰现网。
- `plan_restore(zip_path: Path, root: Path, *, passphrase: str \| None=…, allow_unsigned_legacy: bool=…)` — Preview a restore: classify overwrite/new/unchanged and
- `restore_backup(zip_path: Path, root: Path, *, force: bool=…, confirm_digest: str \| None=…, backup_dir: Path \| None=…, keep: int=…, passphrase: str \| None=…, allow_unsigned_legacy: bool=…)` — 真实恢复：须 force=True，强制验签（旧无签名包须显式
- `plan_cleanup(root: Path, *, now: datetime \| None=…, audit_retention_days: int=…, alert_retention_days: int=…, temp_retention_days: int=…)` — 清理计划（只读统计）：过期记忆/旧审计/旧告警/临时文件。
- `apply_cleanup(root: Path, *, dry_run: bool=…, now: datetime \| None=…, audit_retention_days: int=…, alert_retention_days: int=…, temp_retention_days: int=…)` — 执行清理；dry_run=True（默认）只出计划、零改动。
- `collect_backups(data_dir: Path)` — 仪表盘用：备份清单摘要，缺失/损坏降级。

## xg_platform.data_pipeline

本地数据管道与 ETL：CSV/JSON 校验→清洗→转换→质量门→入库/报告。

- `class PipelineError` — 管道输入/配置不合法（fail-closed，不产生任何写入）。
- `parse_dataset_text(name: str, text: str)` — 解析 CSV/JSON 文本为 {columns, records, ragged_rows}。
- `validate_schema(schema: Any, columns: list[str])`
- `clean_dataset(columns: list[str], records: list[dict], *, schema: dict \| None=…, dedupe_keys: list[str] \| None=…, ragged_rows: int=…)` — 清洗 + 质量评分。纯计算，不写任何文件。
- `transform_dataset(columns: list[str], records: list[dict], *, select: list[str] \| None=…, rename: dict \| None=…, sort_by: str \| None=…, descending: bool=…, limit: int \| None=…)`
- `build_dataset_report(*, title: str, source: str, columns: list[str], records: list[dict], column_types: dict, stats: dict, quality: dict, min_quality: float)`
- `run_pipeline(*, input_path: str, root: str \| Path=…, data_dir: str \| Path \| None=…, schema: dict \| None=…, dedupe_keys: list[str] \| None=…, select: list[str] \| None=…, rename: dict \| None=…, sort_by: str \| None=…` — 跑完整管道。质量门未过返回 rejected_quality 且零写入。
- `data_pipeline_templates(input_path: str=…, *, daily_at: str=…)` — 定时数据任务模板：规则→队列只读检查（不自动加载/写文件）。
- `install_data_pipeline_templates(engine, *, input_path: str=…, daily_at: str=…, now: datetime \| None=…)` — 显式安装定时模板；幂等，同名已存在跳过绝不覆盖。

## xg_platform.doctor

一键自检（doctor）：环境/配置/数据/安全门全检 + 修复建议。

- `collect_doctor(root: Path \| None=…, data_dir: Path \| None=…)` — 全检聚合。只读、离线、零成本；单项失败不拖垮整体。
- `format_doctor(report: dict)`

## xg_platform.document_tools

文档解析 / 数据分析 / 报告生成（只读解析 + 审批门写入，零成本）。

- `parse_document_text(name: str, text: str)` — Pure structured parse by suffix \(md/csv/json/log/txt\).
- `doc_parse(arguments: dict)` — Tool handler: structured read-only document parse.
- `analyze_csv_text(text: str, column: str=…)` — Pure CSV numeric analysis: stats, trend, anomalies per column.
- `data_analyze(arguments: dict)` — Tool handler: CSV numeric analysis \(read-only, bounded\).
- `build_platform_report(*, data_dir: str \| Path, title: str=…, generated_at: str \| None=…, include_backtests: bool=…)` — 汇总任务/评估/目标/回测为 Markdown（纯本地只读聚合）。
- `submit_report(*, root: str \| Path=…, data_dir: str \| Path \| None=…, output_path: str=…, agent_id: str=…, title: str=…)` — 生成报告并经写审批门落盘（始终允许范围内自动执行）。

## xg_platform.documentation

文档完整性校验与 API 参考生成（v1.0 准备，离线只读）。

- `extract_manual_examples(manual: str)` — 提取手册全部示例（py/python、两种斜杠、多空格）。
- `validate_manual_examples(root: Path, manual: str, _budget: _Budget \| None=…, *, check_coverage: bool=…)` — 手册命令/示例全验证：覆盖、存在、长/短选项、子命令、
- `validate_catalog_commands(root: Path, _budget: _Budget \| None=…)` — quickstart catalog 参数层校验（R9 C-M2）。
- `generate_api_reference(root: Path \| None=…)` — 由源码 AST 确定性生成 API 参考（公开模块/类/函数）。
- `write_api_reference(root: Path \| None=…)` — 原子生成 docs/API_REFERENCE.md（拒绝符号链接目标）。
- `check_documentation(root: Path \| None=…)` — 文档全量校验：手册示例/链接/架构/API 新鲜度/迁移口径。

## xg_platform.extended_readonly_handlers

Extended bounded read-only handlers: search, grep, git status, system info.

- `search_files(arguments: dict)`
- `grep_files(arguments: dict)`
- `git_status(arguments: dict)`
- `system_info(arguments: dict)`

## xg_platform.federation

协作网络准备（v0.3 多实例/联邦骨架，离线、零成本、默认不信任）。

- `class FederationError` — 联邦骨架输入不合法（清单/信封/回执/策略校验失败）。
- `class InstanceIdentity` — 本机实例身份。secret 只存本机，永不进广告清单。；公开方法：`key_fingerprint`、`sign`、`verify`
- `create_identity(display_name: str=…, *, secret: bytes \| None=…, now: datetime \| None=…)`
- `save_identity(identity: InstanceIdentity, path: Path, *, overwrite: bool=…)` — 安全落盘本机身份（F08）。
- `load_identity(path: Path)` — 加载本机身份：拒链接、限大小、严 schema、查权限（F08）。
- `build_capability_advertisement(identity: InstanceIdentity, capabilities: Any=…, *, now: datetime \| None=…, ttl_seconds: int=…)` — 生成本地签名能力广告清单（不联网，离线可校验）。
- `verify_advertisement(manifest: Any, *, identity: InstanceIdentity \| None=…, now: datetime \| None=…)` — 校验广告清单：严 schema/五门全验/时间窗/摘要/自验签名。
- `class TrustRegistry` — 本地信任分级表：默认 untrusted，显式登记才升级。；公开方法：`level_of`、`set_level`、`allowed_capabilities`、`to_dict`
- `build_delegation_envelope(identity: InstanceIdentity, *, to_instance: str, task: str, acceptance_criteria: Any, capability: str, budget_usd: float=…, ttl_seconds: int=…, now: datetime \| None=…, nonce: str \| None=…, sig` — 构造委托信封（本地签名，不发送）。
- `evaluate_delegation(envelope: Any, *, local_instance_id: str, trust: TrustRegistry, now: datetime \| None=…, seen_delegations: set \| None=…, pin_store: PinStore \| None=…)` — 受理判定：永不 acceptable（传输未批准，fail-closed）。
- `build_acceptance_receipt(identity: InstanceIdentity, envelope: dict, *, status: str, result_summary: str=…, audit_verdict: str=…, now: datetime \| None=…, ttl_seconds: int=…, signing_keypair: SigningKeypair \| None=…)` — 验收回执：绑定委托 ID/信封摘要/收发双方，本地签名，带过期。
- `verify_receipt(receipt: Any, envelope: dict, *, identity: InstanceIdentity \| None=…, now: datetime \| None=…, seen_receipts: set \| None=…, pin_store: PinStore \| None=…)` — 回执全验：绑定/status/audit/from-to/schema/时间窗/签名。
- `class MemorySharePolicy` — 跨实例记忆共享策略：默认不共享，显式白名单才放行。；公开方法：`allow`、`evaluate`、`export_package`
- `verify_share_package(package: Any, *, identity: InstanceIdentity \| None=…, local_instance_id: str \| None=…, expected_namespace: str \| None=…, now: datetime \| None=…, seen_packages: set \| None=…)` — 共享包全验（F10）：严 schema/过期/条目复扫/自验签名。
- `federation_status(identity: InstanceIdentity \| None=…, trust: TrustRegistry \| None=…, policy: MemorySharePolicy \| None=…, pin_store: PinStore \| None=…)`
- `class FederationAuditLog` — 联邦决策审计哈希链（data/federation_audit.sqlite3）。；公开方法：`for_data_dir`、`record`、`record_delegation_evaluation`、`record_share_evaluation`、`list`、`has_event`、`verify`

## xg_platform.gateway_service_host

Offline Gateway Service Host / Guardian orchestration contract.

- `class GatewayHostError`
- `class WorkerLifecycle`
- `class WorkerBootstrap`；公开方法：`environment`
- `class SuspendedWorker`
- `class GuardianRecord`
- `class WorkerLaunchResult` — Safe public launch receipt; never transfers Guardian resource ownership.
- `class GuardianSnapshot` — Immutable, handle-free view of a Worker retained by the Guardian.
- `class GatewayHostApi` — All methods are narrow adapter calls; no generic command execution.；公开方法：`current_process_id`、`resolve_service_sid`、`process_has_sid`、`create_worker_suspended`、`verify_worker_suspended`、`create_kill_on_close_job`、`assign_process_to_job`、`create_session_pipe`、`prepare_pipe_connection`、`resume_worker`、`connect_session_pipe`、`authenticate_pipe_peers`、`terminate_worker`、`query_job_active_processes`、`disconnect_pipe`、`close_pipe`、`close_job`、`close_worker_handles`、`wait_worker_result`
- `class GatewayServiceHost` — Owns Job handles and refuses to resume a Worker before containment.；公开方法：`establish_service_identity`、`launch_worker`、`complete_worker`、`retry_quarantined_cleanup`、`shutdown`、`snapshot`

## xg_platform.guarded_mock

Test-only cost-gated Mock flow. This module cannot send network requests.

- `class MockUsage`
- `class GuardedMockFlow` — Reserves worst-case cost before invoking an actual MockProvider instance.；公开方法：`generate`

## xg_platform.guardian_accepted_connection

Offline Guardian accepted-connection composition contract.

- `class AcceptedConnectionState`
- `class GuardianOfflineAcceptedConnection` — One worker-thread-bound lifecycle around a single Guardian Pipe owner.；公开方法：`state`、`binding_id`、`transport`、`offline_connection`、`accept_and_authenticate`、`close`

## xg_platform.guardian_authenticated_session

Guardian-private authenticated session context \(offline adapter only\).

- `class GuardianSessionError` — A connection/session is not trusted for dispatch.
- `class PeerIdentity`
- `class AuthenticatedPeerContext` — Opaque connection capability; instances are minted by an authority.
- `class EstablishedSessionContext` — Opaque established-session capability bound to one live connection.
- `class GuardianSessionAuthority` — Serializes session revocation against authorization + queue admission.；公开方法：`open_offline_connection`、`establish_offline_session`、`close_connection`、`dispatch_binding`

## xg_platform.guardian_authorization

Offline Guardian authorization-ticket and durable replay contracts.

- `class AuthorizationError`
- `class TicketReplayError`
- `class TicketConsumeResult`
- `class DispatchPrepareResult`
- `class KeyStatus`
- `class AuthorizationKeyProvider` — HSM/TPM/DPAPI-backed provider; private key bytes are never exported.；公开方法：`active_signing_key_id`、`key_status`、`rotate_signing_key`、`revoke_signing_key`、`sign`、`verify`
- `class AuthorizationTicketClaims`
- `class SignedAuthorizationTicket`
- `class AuthorizationBinding`
- `canonical_ticket_claims(claims: AuthorizationTicketClaims)`
- `ticket_claims_sha256(claims: AuthorizationTicketClaims)`
- `class GuardianAuthorizationLedger` — SQLite single-use ticket/nonce ledger and P0-D handshake replay registry.；公开方法：`close`、`consume_once`、`register_issued_ticket`、`revoke_ticket`、`revoke_key`、`prepare_dispatch`、`consume_ticket`、`get_dispatch_intent`、`start_dispatch_intent`、`complete_dispatch_intent`、`verify_integrity`、`dispatch_recovery_candidates`、`unresolved_unknown_dispatch_intents`、`resolve_unknown_dispatch_intent_after_audit`、`dispatch_events`、`reconcile_dispatch_intents_after_restart`、`claim_dispatch_intent`
- `class GuardianTicketIssuer` — Approval-authority-side signer; deploy separately from Gateway and Workers.；公开方法：`issue`、`rotate_signing_key`、`revoke_signing_key`
- `class GuardianTicketVerifier` — Guardian-side signature verifier plus durable one-time authorization consumer.；公开方法：`verify_and_consume`

## xg_platform.guardian_composition_root

Offline-only Guardian Composition Root with dual durable recovery gates.

- `class GuardianCompositionError`
- `class CompositionReadiness`
- `class FakeRecoveryFenceProofProvider` — Deterministic offline test proof; SHA-256 is not a TPM/Mutex attestation.；公开方法：`create`
- `class GuardianCompositionRoot` — The only offline composition entry point allowed to publish Listener READY.；公开方法：`state`、`readiness`、`dispatcher`、`one_shot_consumed`、`report`、`start`、`retry_recovery`、`dispatch`、`resolve_unknown_dispatch_after_audit`、`owner_fence_lost`、`stop`

## xg_platform.guardian_connection_orchestrator

Offline-only Guardian connection lifecycle orchestration.

- `class GuardianConnectionError` — The offline connection lifecycle failed closed.
- `class OfflineConnectionResult`
- `class GuardianOfflineConnection` — One offline connection pinned to one pipe handle and generation.；公开方法：`state`、`session`、`server_hello`、`verify_gateway_proof_and_make_server_proof`、`verify_gateway_finished_and_establish`、`close`
- `class GuardianOfflineConnectionOrchestrator` — Offline-only adapter; production Win32 listener remains a separate task.；公开方法：`begin_offline_connection`

## xg_platform.guardian_dispatcher

Offline Guardian dispatcher; no production IPC or OS adapter is enabled.

- `class GuardianDispatcherState`
- `class DispatchSubmission`
- `class GuardianDispatcher` — Only NEW_PREPARED intents can enter the Owner Thread queue.；公开方法：`owner_thread`、`state`、`stop_accepting`、`dispatch`

## xg_platform.guardian_handshake_contract

Offline transcript-bound Guardian/Gateway handshake state machine.

- `class HandshakeError`
- `class HandshakeRole`
- `class HandshakeState`
- `class ProofStage`
- `class HandshakeIdentity`
- `class HandshakeMessage`
- `class HandshakeProof`
- `class ReviewedHandshakeCrypto` — Production adapter for a reviewed mutual-authentication proof construction.；公开方法：`create_proof`、`verify_proof`
- `class DurableHandshakeReplayRegistry` — Guardian-side atomic durable consume; True only for first successful consumption.；公开方法：`consume_once`
- `build_handshake_transcript(client: HandshakeMessage, server: HandshakeMessage, selected_version: tuple[int, int])`
- `class GuardianGatewayHandshake` — Gateway initiates; Guardian responds. One object is one pipe connection.；公开方法：`begin_gateway`、`accept_gateway_hello`、`accept_guardian_hello`、`make_client_proof`、`verify_client_proof`、`make_server_proof`、`verify_server_proof`、`make_client_finished`、`verify_client_finished`、`close`

## xg_platform.guardian_impersonation_contract

Offline fail-closed contracts for pipe-client token capture and identity binding.

- `class ImpersonationError`
- `class ImpersonationFatalError` — Fatal control-flow failure: the Guardian process and IPC thread must not resume.
- `class PipeImpersonationApi`；公开方法：`impersonate_named_pipe_client`、`get_thread_token_sid_claims`、`is_thread_token_restricted`、`revert_to_self`
- `class ImpersonationThreadFence`；公开方法：`fence_current_thread`
- `class GuardianProcessFence`；公开方法：`fence_guardian_process`
- `class ImpersonatedTokenSnapshot`
- `class AuthenticatedPipePeer`
- `class PipeClientImpersonationGuard` — Short-lived impersonation on one IPC thread; no token escapes this contract.；公开方法：`capture_client_token_snapshot`、`capture_client_claims`、`authenticate_bound_gateway_peer`

## xg_platform.guardian_ipc_contract

Strict data-only Guardian IPC DTOs. No transport, Win32 API or key custody lives here.

- `class GuardianIpcContractError` — Invalid or unsafe Guardian IPC data.
- `class GuardianOperation`
- `class GuardianResultCode`
- `class GuardianRequestStatus`
- `canonical_payload(payload: dict[str, Any])`
- `negotiate_protocol(local: Iterable[tuple[int, int]], peer: Iterable[tuple[int, int]])`
- `class GuardianRpcRequest`；公开方法：`create`、`to_json`、`from_json`
- `class GuardianRpcResponse`；公开方法：`to_json`、`from_json`

## xg_platform.guardian_ledger

Offline persistent Guardian ledger with evidence-gated resource reconciliation.

- `class GuardianLedgerError`
- `class DuplicateGuardianRequest`
- `class CapacityExceeded`
- `class InvalidOSErrorEvidence`
- `class GuardianRequestState`
- `class OSAdapterEvidence`；公开方法：`sign`
- `class GuardianRequest`
- `class GuardianLedger` — SQLite ledger with atomic capacity reservations and generation-bound OS evidence.；公开方法：`get`、`prepare`、`transition`、`record_worker_identity`、`confirm_resource_closed`、`close_if_resources_confirmed`、`recover_after_restart`、`non_closed_requests`、`active_count`、`current_recovery_generation`、`events`、`verify_integrity`、`quarantine_fence_active`、`latch_quarantine_fence`、`record_quarantine_recovery_audit`、`clear_quarantine_fence_after_audit`、`quarantine_fence_events`

## xg_platform.guardian_owner_fence

Offline composition adapter: GuardianOwnerThread -&gt; GuardianOwnerFence.

- `class GuardianOwnerFenceError` — The owner fence cannot safely issue, validate, or release a lease.
- `class GuardianOwnerFenceState`
- `class GuardianOwnerThreadFence` — Adapt the dedicated owner-thread queue to GuardianServiceHost's fence.；公开方法：`state`、`owner_thread_state`、`owner_thread_alive`、`owner_thread`、`dispatch_capable`、`acquire`

## xg_platform.guardian_owner_store

SQLite persistence boundary for Guardian owner/TPM anchor metadata.

- `class GuardianOwnerStoreError` — Persistence failure; callers must not issue an owner lease.
- `class GuardianOwnerCommitUncertain` — SQLite COMMIT failed or its outcome cannot be proven to the caller.
- `class AnchorBinding`；公开方法：`validate`
- `class OwnerRecord`
- `class GuardianOwnerStore` — Transactional owner metadata store; TPM operations remain external.；公开方法：`get_binding`、`get_owner_record`、`record_provisioned_binding`、`commit_new_owner`、`mark_release_intent`、`mark_quarantined`

## xg_platform.guardian_owner_thread

Offline Guardian owner-thread queue with fail-closed thread lifetime semantics.

- `class OwnerThreadError`
- `class OwnerThreadState`
- `class GuardianOwnerThread` — Public data-only command facade; sensitive worker objects stay in closures.；公开方法：`start`、`submit`、`stop`、`state`、`owner_thread_ident`、`worker_alive`、`dispatch_only`

## xg_platform.guardian_recovery_supervisor

Offline recovery classifier for durable Guardian dispatch intents.

- `class RecoveryFenceProof`
- `class DispatchRecoveryReport`
- `class RecoverySupervisorState`
- `class GuardianRecoverySupervisor` — Classifies durable intents after a new owner fence has been established.；公开方法：`state`、`inspect`、`resolve_unknown_after_audit`、`reconcile_after_restart`

## xg_platform.guardian_runtime

Offline Guardian recovery supervisor; no SCM or concrete Win32 operations.

- `class GuardianRuntimeError`
- `class GuardianRuntimeState`
- `class TrustedGuardianOSAdapter` — Trusted adapter contract; production custody/Win32 implementation is separate.；公开方法：`reconcile_closed_resources`
- `class GuardianRecoveryReport`；公开方法：`accepting_requests`
- `class GuardianRecoverySupervisor` — Keeps the Guardian unavailable until durable recovery is fully reconciled.；公开方法：`set_fence_callback`、`state`、`accepting_requests`、`dispatch_admission`、`quarantine_fenced`、`latch_quarantine_failure`、`record_quarantine_recovery_audit`、`clear_quarantine_fence_after_audit`、`start`、`retry_reconciliation`、`stop_accepting`

## xg_platform.guardian_security_contract

Pure offline contracts for Guardian service and pipe peer identity.

- `class GuardianSecurityError`
- `class PipePeerRole`
- `validate_service_sid(value: str)`
- `class ServiceIdentitySpec`
- `build_guardian_pipe_sddl(guardian_sid: str, gateway_sid: str)`
- `class TokenSidClaim`
- `validate_live_service_token(claims: Iterable[TokenSidClaim], expected_sid: str)`
- `class PeerProcessIdentity`
- `class PipePeerIdentityApi`；公开方法：`is_pipe_connected`、`get_pipe_connection_generation`、`get_peer_pid`、`open_process`、`get_process_id`、`get_creation_filetime`、`get_token_sid_claims`、`is_token_restricted`、`get_image_identity_sha256`、`is_process_alive`、`close_process`
- `class BoundPeerProcess`；公开方法：`assert_live_for_pipe`、`close`
- `capture_pipe_peer(pipe_handle: int, role: PipePeerRole, expected_sid: str, expected_image_sha256: str, api: PipePeerIdentityApi)`
- `assert_peer_identity_matches(actual: PeerProcessIdentity, expected: PeerProcessIdentity)`

## xg_platform.guardian_service_host

Offline Guardian Service Host composition and lifecycle gate.

- `class GuardianServiceHostError` — The Guardian host cannot safely advance its lifecycle.
- `class GuardianServiceHostState`
- `class GuardianOwnerLease` — Lease backed by a durable cross-process exclusive owner fence.；公开方法：`guardian_instance_id`、`owner_generation`、`owner_instance_id`、`assert_current`、`release`
- `class GuardianOwnerFence`；公开方法：`acquire`
- `class GuardianAdditionalReadinessGate` — Additional durable gate that must be READY before IPC can start.；公开方法：`start`、`retry`、`stop_accepting`、`owner_fence_lost`
- `class GuardianListenerState`
- `class GuardianIpcListener` — Production listener contract \(G-01\).；公开方法：`state`、`accepting`、`in_flight_connections`、`start`、`stop`
- `class GuardianServiceHostReport`；公开方法：`accepting_requests`、`fence_fully_confirmed`
- `class GuardianServiceHost` — Enforce owner-fence -&gt; recovery -&gt; READY -&gt; IPC listener startup ordering.；公开方法：`state`、`accepting_requests`、`report`、`start`、`clear_quarantine_fence_after_audit`、`reconcile_fenced_lease_after_audit`、`retry_recovery`、`owner_fence_lost`、`stop`

## xg_platform.guardian_tpm_anchor

Fail-closed orchestration for a provisioned TPM NV owner epoch anchor.

- `class AnchorCoordinatorError` — The owner generation cannot be safely acquired.
- `class AnchorQuarantined` — An anchor integrity or monotonicity check failed.
- `class AnchorQuarantinePersistenceFailure` — Quarantine could not be durably committed; the whole Guardian must fence.
- `class PriorOwnerStillAlive` — The durable prior owner is still the same live process instance.
- `class PriorOwnerIdentityUnknown` — The prior process identity could not be established.
- `class AnchorCommitUncertain` — SQLite outcome is uncertain; caller MUST NOT issue an owner lease.
- `class ObserverDisposition`
- `class TpmNvCounterBackend` — Injected TPM backend; increment returns command acknowledgement only.；公开方法：`read_binding`、`read_counter`、`increment`
- `class MutexOwnershipGuard` — Injected proof boundary for a real same-thread Global Mutex owner.；公开方法：`assert_owned_by_current_thread`
- `class ProcessInstanceObserver` — Queries the durable prior process identity; callers supply no exit flag.；公开方法：`query`
- `class OwnerGenerationResult`
- `class TpmOwnerGenerationCoordinator` — Coordinates TPM NV monotonicity with the SQLite owner metadata store.；公开方法：`acquire_generation`

## xg_platform.guardian_tpm_owner_fence

Bind the TPM/SQLite owner-generation coordinator to the owner thread.

- `build_tpm_guardian_owner_fence(*, acquire_guard: Callable[[], Any], coordinator_factory: Callable[[Any], Any], identity_provider: Callable[[], Mapping[str, Any]], owner_store: Any, command_timeout: float=…, shutdown_time` — Compose TpmOwnerGenerationCoordinator with GuardianOwnerThreadFence.

## xg_platform.integration_drill

v1.0 准备：全平台整合演练（端到端 + 故障恢复 + 上线清单草案）。

- `run_end_to_end_drill(source_root: Path \| None=…, *, deadline_seconds: float=…)` — 对话→目标→协作→报告→备份→健康/控制台全链路离线演练。
- `run_fault_recovery_drill(source_root: Path \| None=…, *, deadline_seconds: float=…)` — 崩溃回收/损坏检出/回滚恢复演练（隔离沙箱，绝不自动重放）。
- `build_v1_launch_checklist()` — v1.0 上线清单草案（纯数据，不执行任何一项）。
- `validate_v1_launch_checklist(checklist: object)` — 清单结构校验：批准门在 launch 前、回滚齐全、永不自动执行。
- `render_v1_launch_checklist_markdown(checklist: dict \| None=…)` — 渲染清单草案 Markdown（与 docs/V1_LAUNCH_CHECKLIST.md 同口径）。
- `check_v1_checklist_doc(root: Path \| None=…)` — docs/V1_LAUNCH_CHECKLIST.md 与清单数据对照校验（只读）。
- `run_integration_drill(source_root: Path \| None=…, *, deadline_seconds: float=…)` — 端到端 + 故障恢复 + 清单校验聚合（隔离离线）。
- `format_drill(report: dict)`

## xg_platform.isolated_worker

Windows Job Object-backed isolated execution for trusted read-only handlers.

- `class WorkerError`
- `class WorkerUnavailableError`
- `class WorkerTimeoutError`
- `class WorkerProtocolError`
- `unresolved_worker_count()`
- `retry_unresolved_worker_cleanup()` — Retry quarantined cleanup records; return \(recovered, remaining\).
- `class HandlerRef`
- `class WorkerResult`
- `class IsolatedWorkerExecutor` — Executes only constructor-allowlisted importable functions in child processes.；公开方法：`execute`

## xg_platform.knowledge_base

知识库：抓取/文档内容入库 + 全文检索 + 来源标注（全本地）。

- `class KnowledgeHit`；公开方法：`ref_id`、`citation`、`to_dict`
- `class KnowledgeBase` — 本地知识库（SQLite + FTS5/LIKE 降级）。；公开方法：`add`、`add_fetch_result`、`add_document`、`search`、`semantic_search`、`related`、`get`、`history`、`count`、`current_count`、`recent`
- `knowledge_stats(data_dir: Path)` — 仪表盘只读统计；DB 缺失/损坏优雅降级，不创建文件。

## xg_platform.legacy_test_worker_registry

Test-only registry for the legacy IsolatedWorkerExecutor harness.

（无顶层公开定义。）

## xg_platform.local_assistant

本地模型助手层（v0.4 第一轮，零成本）：对话/总结/审查。

- `redact_secrets(text: str)` — 疑似密钥脱敏：整块私钥 -&gt; 形态令牌 -&gt; 赋值形态。
- `class AssistantReply` — 一次助手回复：文本 + 来源标注，降级与截断不静默。；公开方法：`source_label`、`to_dict`
- `class LocalAssistant` — 对话/总结/审查助手：显式启用才用本地模型，否则 Mock。；公开方法：`transport_enabled`、`model`、`status`、`chat`、`summarize`、`review`
- `build_local_assistant(*, transport_enabled: bool=…, model: str=…, transport: Transport \| None=…)` — 构造本地助手；默认禁用 = 纯 Mock 降级，不连接回环。
- `local_model_status(*, transport_enabled: bool=…, model: str=…)`

## xg_platform.local_console

本地 Web 控制台：只读展示 + 受控操作（127.0.0.1 only，零成本）。

- `class ConsoleError` — 控制台配置/请求错误（fail-closed）。
- `class ConsoleAudit` — 控制台接口审计（data/console_audit.sqlite3，哈希链）。；公开方法：`record`、`recent`
- `collect_overview(root: Path \| None=…, data_dir: Path \| None=…, *, enable_local_model: bool=…, local_model: str=…)` — 控制台总览：复用现有聚合函数，逐项降级不崩溃。
- `class LocalConsoleServer` — 127.0.0.1 本地控制台服务（手动运行，默认不自启）。；公开方法：`url`、`start`、`serve_forever`、`shutdown`

## xg_platform.local_model_utility

本地模型实用化（v1.1 第二轮，Ollama 零成本）。

- `class LocalModelUtilityError` — 参数/存储非法：fail-closed，不静默降级掩盖调用方错误。
- `ollama_health_check(*, enable_local: bool=…, model: str=…, transport: Transport \| None=…, which: Callable[[str], str \| None] \| None=…)` — Ollama 体检：安装/端点/连通/模型四项 + 手动指引。
- `class TemplateReply`；公开方法：`source_label`、`to_dict`
- `template_catalog()`
- `run_model_template(template: str, text: str, *, labels: Any=…, tone: str=…, enable_local: bool=…, model: str=…, transport: Transport \| None=…, store: 'ModelUsageStore \| None'=…)` — 跑一个任务模板；默认 Mock，显式启用才连回环，失败回退。
- `class ModelUsageStore` — 本地用量与质量反馈库（SQLite，只记元数据不记原文）。；公开方法：`record`、`feedback`、`stats`
- `local_model_utility_probe()` — 验收/doctor 探针：体检默认不连、四模板各一例 Mock

## xg_platform.marketplace

插件与技能市场深化（本地、离线、只建议不自动变更）。

- `class MarketplaceError` — 离线清单/约束不合法（fail-closed，不降级猜测）。
- `parse_version(version: Any)` — 解析 MAJOR.MINOR.PATCH；前导零规范化（01.0.0 == 1.0.0）。
- `compare_versions(left: str, right: str)`
- `update_kind(installed: str, available: str)` — 更新级别：none/downgrade/patch/minor/major（major=破坏性）。
- `class VersionConstraint` — 版本区间：&gt;= min_version 且 &lt; max_version_exclusive（均可选）。；公开方法：`satisfied_by`、`describe`、`to_dict`
- `class DependencyRequirement` — 依赖需求；kind 默认 plugin（插件依赖口径）。；公开方法：`to_dict`
- `parse_requirement(text: Any)` — 解析 ''\[skill:\|plugin:\]name&gt;=1.0.0,&lt;2.0.0'' 依赖需求。
- `class ManifestPackage`；公开方法：`to_dict`
- `parse_manifest_document(data: Any)` — 校验离线更新清单，返回 \(包清单, generated_at\)。
- `parse_manifest(data: Any)` — 校验离线更新清单；任何越界/未知字段整体拒绝。
- `load_manifest_document(path: Path)` — 限长读离线清单文件（拒绝符号链接/FIFO/超大/坏 JSON）。
- `load_manifest(path: Path)` — 限长读离线清单文件（拒绝符号链接/FIFO/超大/坏 JSON）。
- `collect_inventory(*, skills_dir: Path \| None=…, plugins_dir: Path \| None=…, data_dir: Path)` — 已装技能/插件统一清单（版本/启用/分类/评分/依赖）。
- `class Candidate` — 求解候选：\(kind, name, version\) + 依赖 + 平台约束。；公开方法：`key`
- `resolve_dependencies(requirements: list[DependencyRequirement] \| tuple, available: dict, *, platform_version: str=…, node_budget: int=…, installed: Any=…, inventory_errors: Any=…, usage_errors: Any=…)` — 回溯求解版本区间约束：选最高可行版本，确定性、有界。
- `available_from_manifest(packages: tuple[ManifestPackage, ...], inventory: list[dict])` — 求解候选池：离线清单版本 + 已装版本，按 \(kind, name\) 分池。
- `check_updates(inventory: list[dict], packages: tuple[ManifestPackage, ...], *, platform_version: str=…, inventory_errors: Any=…, usage_errors: Any=…)` — 已装 vs 离线清单：逐包判定更新状态（只报告，不安装）。
- `compatibility_matrix(inventory: list[dict], packages: tuple[ManifestPackage, ...]=…, *, platform_version: str=…, inventory_errors: Any=…, usage_errors: Any=…)` — 兼容性矩阵：已装依赖逐格判定 + 清单版本平台兼容。
- `collect_usage(*, data_dir: Path)` — 本地使用统计：插件用量聚合 + 技能运行（只读，降级标注）。
- `recommend(inventory: list[dict], usage: dict, *, updates: dict \| None=…, query: str=…, limit: int=…, inventory_errors: Any=…)` — 本地推荐（确定性打分，只推荐不启用/不安装）。
- `sample_manifest(inventory: list[dict])` — 由已装清单生成离线清单样本（同版本，演示/模板用）。

## xg_platform.memory_store

项目共享记忆 SQLite 存储；只保存明确提供的项目级非敏感信息。

- `class ProjectMemory`；公开方法：`add`、`search`、`list_recent`

## xg_platform.metrics_history

历史指标快照 + 智能体拓扑聚合（仪表盘/控制台趋势与拓扑数据源）。

- `record_metric_snapshot(data_dir: str \| Path, *, source: str=…, health: dict \| None=…, evaluation: dict \| None=…, root: str \| Path \| None=…, min_interval_seconds: float=…, now: datetime \| None=…)` — 落一条指标快照；节流期内跳过。返回 {recorded, reason, snapshot}。
- `safe_record_metric_snapshot(data_dir: str \| Path, **kwargs)` — 钩子版：采集失败只返回 recorded=False，绝不拖垮主流程。
- `collect_trends(data_dir: str \| Path, limit: int=…)` — 只读趋势点（时间升序）；缺失/损坏降级为空，不建表不写库。
- `collect_topology(root: str \| Path \| None=…, registry_path: str \| Path \| None=…)` — 智能体角色拓扑（节点+关系边）；注册表损坏降级为空。

## xg_platform.model_provider

可插拔模型接口的本地安全骨架；当前仅提供 Mock，不发起网络请求。

- `class ProviderConfig`
- `class ModelResponse`
- `class ModelProvider`；公开方法：`generate`
- `class MockProvider` — Deterministic offline provider for wiring and tests; never calls a network.；公开方法：`generate`
- `class ProviderManager` — 本地请求预算闸门；不持有 API 密钥，也不执行真实模型调用。；公开方法：`generate`、`budget_status`

## xg_platform.model_routing

模型路由与成本预估（真实模型接入准备，零成本、离线）。

- `class ModelConfigError` — 模型配置不合法；fail-closed，拒绝加载。
- `class NoRouteError` — 没有可用 provider 满足任务类型/能力要求。
- `class UnknownPriceError` — 付费 provider 价格未配置，成本未知，拒绝调用。
- `validate_provider_base_url(kind: str, value)`
- `class ProviderProfile`；公开方法：`is_local`、`price_known`、`key_env_present`、`to_status`
- `class ModelBudgets`
- `class ModelRoutingConfig`；公开方法：`provider`
- `parse_model_config(data)`
- `default_config_path(root: str \| Path \| None=…)`
- `load_model_config(path: str \| Path \| None=…)` — 加载模型路由配置；缺失/损坏/越权一律 fail-closed 报错。
- `estimate_tokens(text: str)` — 保守 token 估算（无分词器依赖）：CJK 约 1/字，其余约 3 字符/token。
- `class CostEstimate`；公开方法：`to_dict`
- `estimate_cost(profile: ProviderProfile, *, input_tokens: int, max_output_tokens: int)`
- `check_budget(estimate: CostEstimate, budgets: ModelBudgets, *, spent_today_usd: Decimal=…, spent_month_usd: Decimal=…)` — 调用前预算检查：单次/日/月任一超限即拒绝（不发请求）。
- `class RouteAttempt`
- `class RoutedResult`
- `class ModelRouter` — 按任务类型选 provider，失败自动切换下一个（熔断冷却）。；公开方法：`route`、`call`、`status`

## xg_platform.multimodal

语音与多模态准备层（v0.3，本地、零成本、默认不接真实服务）。

- `class MultimodalError` — 多模态输入不合法（空/超限/格式损坏等）。
- `sanitize_echo_text(text: str)` — 回显卫生：去 ANSI/控制/零宽/bidi 字符，保留换行/制表。
- `class VoiceCommand`；公开方法：`to_dict`
- `parse_voice_command(transcript: str)` — 语音转写 → 任务路由。只解析不执行；执行走既有安全门。
- `class SpeechSegment`；公开方法：`to_dict`
- `class SpeechScript`；公开方法：`to_dict`
- `build_speech_script(source: Any, *, greeting: str=…, max_chars: int=…)` — 结果/状态 → 播报稿。只生成文本，不合成语音、不联网。
- `class ImageMetadata`；公开方法：`to_dict`
- `parse_image_metadata(data: bytes)` — 按魔数解析图片元数据；不解码像素、不回显 EXIF/文本块值。
- `read_image_file(root: Path, relative: str)` — 项目内图片单次围栏读取：元数据与字节来自同一份数据。
- `parse_image_file(root: Path, relative: str)` — 项目内图片元数据：路径围栏+符号链接拒绝+扩展名与魔数一致。
- `class OcrConfig` — 本地 OCR 配置。默认禁用；启用也只允许注入的本地引擎。
- `class OcrResult`；公开方法：`is_mock`、`to_dict`
- `extract_image_text(data: bytes, config: OcrConfig \| None=…, *, engine: OcrEngine \| None=…)` — OCR 提取（骨架）：默认禁用直接返回 disabled，零执行。
- `mock_ocr_engine(canned_text: str)` — 测试/演示用 Mock 引擎：返回固定文本，不看图片内容。
- `class MultimodalRoute`；公开方法：`to_dict`
- `route_multimodal(modality: str, *, text: str=…, image_data: bytes \| None=…, ocr_config: OcrConfig \| None=…, ocr_engine: OcrEngine \| None=…, with_speech: bool=…)` — 统一多模态入口：同一安全口径，输入永不构成授权。
- `class SpeechQueueItem`；公开方法：`priority_label`、`to_dict`
- `class SpeechQueue` — 播报稿优先级队列（离线模拟，不合成语音、不起线程）。；公开方法：`current`、`enqueue`、`expire`、`peek`、`start_next`、`finish_current`、`interrupt_current`、`cancel`、`clear`、`snapshot`
- `class VoiceSessionTurn`；公开方法：`to_dict`
- `class VoiceSession` — 语音会话状态机（离线模拟：只吃转写文本，不录音/不执行）。；公开方法：`pending`、`start`、`end`、`tick`、`enqueue_speech`、`finish_speech`、`interrupt_speech`、`feed`、`snapshot`
- `class ScreenshotStage`；公开方法：`to_dict`
- `class ScreenshotPipelineResult`；公开方法：`to_dict`
- `run_screenshot_pipeline(image_data: bytes, *, question: str=…, ocr_config: OcrConfig \| None=…, ocr_engine: OcrEngine \| None=…, with_speech: bool=…, ocr_requested: bool=…)` — 截图任务理解流水线：元数据→OCR 骨架→路由→确认门。
- `run_screenshot_file_pipeline(root: Path, relative: str, *, question: str=…, ocr_config: OcrConfig \| None=…, ocr_engine: OcrEngine \| None=…, with_speech: bool=…, ocr_requested: bool=…)` — 项目内截图流水线：围栏单次读取，元数据/OCR 同一份字节。
- `multimodal_status()` — 多模态能力状态（默认口径，如实报告不夸大）。

## xg_platform.nlu

自然语言理解深化（规则层，全离线、零成本）。

- `normalize_colloquial(text: str)` — 口语/同义词归一，返回 \(归一文本, 命中的口语词列表\)。
- `edit_distance(a: str, b: str, *, limit: int=…)` — 有界 Levenshtein 距离；超过 limit 提前返回 limit+1。
- `correct_typos(text: str)` — 错别字纠正：显式映射 + 意图关键词编辑距离模糊匹配。
- `normalize_text(text: str)` — 理解层归一流水线：错别字纠正 → 口语同义词归一。
- `parse_number(raw: str)` — 阿拉伯/中文数字（十以内复合如十二、二十三）→ int。
- `class Entities` — 从自然语言抽取的结构化实体（全部可空，缺省不编造）。；公开方法：`describe`
- `extract_entities(text: str, *, now: datetime \| None=…)` — 抽取时间/数量/优先级实体；now 可注入便于测试。

## xg_platform.observability

智能体可观测性：健康检查、审计哈希链、统一告警中心。

- `readonly_uri(path: str \| Path)` — 只读 SQLite URI：Path.as_uri 正确转义特殊字符（\# ? 空格等）。
- `ensure_chain_columns(db: sqlite3.Connection, table: str, hash_fields: tuple[str, ...])` — 加链列；仅链列新建时一次性回填历史行（幂等）。
- `chain_values(db: sqlite3.Connection, table: str, payload: dict)` — 为新行计算 \(chain_seq, prev_hash, row_hash\)。须在写事务内调用。
- `verify_chain(db: sqlite3.Connection, table: str, hash_fields: tuple[str, ...])` — 校验哈希链：序号连续、prev 链接、row_hash 重算一致。
- `checkpoint_paths(db_path: str \| Path)`
- `write_audit_checkpoint(db_path: str \| Path, *, table: str, rows: int, head_seq: int, head_hash: str)` — 原子写检查点（临时文件 0600 + replace）；密钥按需生成。
- `checkpoint_issues(db_path: str \| Path, *, table: str, rows: int, head_seq: int, head_hash: str)` — 只读比对检查点锚点；不创建任何文件。
- `verify_audit_chains(data_dir: Path)` — 只读校验全部审计链；federation 同步检查点锚点口径。
- `class AlertStore` — 统一告警表（data/agent_state.sqlite3 / platform_alerts）。；公开方法：`raise_alert`、`list_alerts`、`acknowledge`、`unacknowledged_count`
- `collect_alerts(data_dir: Path, limit: int=…)` — 合并统一告警 + 调度器告警（只读，三态诚实 R9 A-M1）。
- `collect_health(root: Path \| None=…, data_dir: Path \| None=…, *, raise_alerts: bool=…)` — 各组件自检 → 健康分（100 起扣）+ 问题清单。只读，不联网。
- `format_health(health: dict)`

## xg_platform.offline_model_gateway

Offline-only model gateway that composes MockProvider and the cost ledger.

- `class GatewayPolicy`
- `class GatewayUsage`
- `class GatewayTestFixture` — Explicit token bounds and simulated usage; never inferred from text.
- `class GatewayResult`
- `class GatewayBusyError`
- `class GatewayBudgetError`
- `class GatewayExecutionError` — Provider failure without echoing provider exception text or secrets.
- `class GatewayAccountingError` — Settlement failed; its reservation is intentionally left pending.
- `class OfflineModelGateway` — Cost-gated gateway for a local MockProvider only.；公开方法：`requests_started`、`budget_status`、`generate`

## xg_platform.okx_readonly

OKX read-only connector skeleton \(offline, fail-closed, zero-cost\).

- `class OkxNotEnabledError` — Transport disabled or credentials absent; fail-closed, nothing sent.
- `class OkxEndpointDeniedError` — Non-allowlisted / write endpoint refused before signing or transport.
- `class OkxCallError` — Sanitized OKX failure; carries status/code only, never secrets/body.
- `class OkxEndpoint`
- `okx_timestamp(now: datetime \| None=…)`
- `okx_sign(secret: str, timestamp: str, method: str, request_path: str, body: str=…)` — OKX official signature: base64\(HMAC-SHA256\(secret, prehash\)\).
- `class OkxReadOnlyConfig`
- `class PreparedOkxRequest` — Request plan without credentials; safe to log or audit.
- `class OkxReadOnlyClient`；公开方法：`prepare`、`prepare_raw`、`call`
- `okx_readonly_query(arguments: dict[str, Any])` — Tool handler for the read-only loop \(capability ''okx.readonly''\).

## xg_platform.ollama_local

Ollama 本地大模型接入（v0.3，零成本路线，默认禁用）。

- `sanitize_untrusted_text(text: str, *, allow_newlines: bool=…)` — 剥除不可信文本中的控制/bidi/零宽字符。
- `validate_ollama_base_url(value: str)` — 硬校验回环端点：只允许 http://127.0.0.1:11434/v1。
- `class OllamaConfig`；公开方法：`from_profile`
- `class OllamaProbe` — 能力探测结果；未启用时 reachable=None（根本没连）。；公开方法：`to_dict`
- `class OllamaLocalProvider`；公开方法：`transport_enabled`、`last_truncated`、`last_finish_reason`、`prepare`、`generate`、`probe`、`status`
- `ollama_status_report(*, transport_enabled: bool=…, model: str=…, transport: Transport \| None=…, probe_timeout_seconds: float=…)` — 状态报告：默认只报禁用/降级，显式启用才探测回环。
- `validate_goal(goal: Any)` — goal 前置校验 + 净化：类型/长度上限/控制字符一律先过门。
- `class LocalModelPlanner` — 规划器可选接入本地模型；失败/未启用优雅降级 MockPlanner。；公开方法：`decompose`
- `build_local_planner(*, transport_enabled: bool=…, model: str=…, transport: Transport \| None=…)` — 构造本地模型规划器；默认禁用 = 纯 Mock 降级，不连接回环。

## xg_platform.openai_adapter

离线 OpenAI Responses API 请求规划器。

- `validate_official_base_url(value: str)` — 只接受 OpenAI 官方 HTTPS API 根地址；拒绝代理和地址混淆。
- `class OpenAIAdapterConfig`
- `class OpenAIRequestPlan` — 无凭据请求计划；headers 中绝不包含 Authorization。
- `class OpenAIResponsesAdapter` — 仅生成 Responses API 请求计划；网络传输被硬性禁用。；公开方法：`prepare`、`send`

## xg_platform.openai_compatible_provider

OpenAI-compatible Responses API provider, prepared but disabled by default.

- `class ProviderNotEnabledError` — Transport disabled or API key absent; fail-closed, nothing was sent.
- `class ProviderCallError` — Sanitized provider failure; never carries key or response body text.
- `validate_base_url(value: str)`
- `class OpenAICompatibleConfig`
- `class PreparedRequest` — Request plan without credentials; safe to log or audit.
- `class OpenAICompatibleProvider`；公开方法：`prepare`、`generate`

## xg_platform.orchestrator

规则式总指挥路由原型；不调用模型、不启动工具。

- `class Orchestrator`；公开方法：`plan`

## xg_platform.paper_lab

Paper-trading lab deepening: replay dashboard, robustness, drills.

- `class PaperLabError` — Invalid paper-lab input \(subclass so existing CLI handling works\).
- `class ReplayDashboardSession` — Deterministic offline playback over one paper replay.；公开方法：`index`、`total`、`done`、`play`、`pause`、`set_speed`、`step_once`、`advance`、`tick`、`seek`、`reset`、`finish`、`snapshot`
- `build_replay_dashboard(spec: StrategySpec, candles: Sequence[Candle], *, initial_cash: float=…, limits: RiskLimits \| None=…, warmup_candles: Sequence[Candle]=…, periods_per_year: float=…, frame_every: int=…, max_frames:` — Full offline playback: bounded frame snapshots + final summary.
- `run_robustness_scan(spec: StrategySpec, candles: Sequence[Candle], *, perturbations: Sequence[float]=…, cost_multipliers: Sequence[float]=…, initial_cash: float=…, limits: RiskLimits \| None=…, warmup_candles: Sequence[C` — One-at-a-time parameter neighbourhood + cost-stress robustness.
- `run_circuit_breaker_drill(*, initial_cash: float=…, max_daily_loss: float=…, entry_price: float=…, qty: float=…, leverage: float=…, symbol: str=…)` — Exercise paper risk controls on synthetic adverse price paths.

## xg_platform.paper_trading

Paper trading layer \(fully offline simulation, zero real funds\).

- `is_valid_symbol(symbol: Any)` — Whitelist check shared by strategies/lab/drill \(pre-validation,
- `class PaperTradingError`
- `class RiskRejectedError` — Order refused by the risk layer; always audited.
- `class RiskLimits`
- `class Position`；公开方法：`notional`、`unrealized`、`liquidation_price`
- `class PendingOrder`
- `class Fill`
- `class PaperAccount` — Virtual perpetual-swap account with risk controls and audit trail.；公开方法：`equity`、`used_margin`、`total_notional`、`engage_kill_switch`、`release_kill_switch`、`kill_active`、`daily_loss`、`circuit_open`、`new_day`、`place_order`、`close_position`、`cancel_pending`、`on_price`、`status`、`to_dict`、`from_dict`
- `class Candle`
- `class Signal`
- `class Strategy`；公开方法：`on_candle`
- `class MovingAverageCross` — Long when fast MA crosses above slow MA; close on cross down.；公开方法：`on_candle`
- `check_candle(candle: Any)` — Type/magnitude fence for one candle \(shared by lab/backtest\).
- `generate_sample_candles(*, count: int=…, seed: int=…, start_price: float=…)` — Deterministic synthetic candles \(sine trend + seeded noise\).
- `run_backtest(strategy: Strategy, candles: list[Candle], *, symbol: str=…, initial_cash: float=…, limits: RiskLimits \| None=…)`
- `paper_trade(arguments: dict[str, Any])` — Tool handler \(capability ''paper.trade'', risk ''simulated''\).

## xg_platform.plugin_format_tools

内置受信插件处理器：数据格式转换（纯计算、只读、零文件/网络）。

- `parse_yaml_subset(text: str)`
- `dump_yaml_subset(value: Any, indent: int=…)`
- `parse_csv_text(text: str)`
- `dump_csv_text(value: Any)`
- `convert_format(arguments: dict[str, Any])` — JSON/YAML/CSV 互转（纯计算）；同格式转换做规范化重排。

## xg_platform.plugin_math_tools

内置受信插件处理器：数学计算（纯计算、只读、零文件/网络）。

- `evaluate(arguments: dict[str, Any])` — 表达式安全求值：AST 白名单（纯计算，绝不 eval）。
- `statistics_tool(arguments: dict[str, Any])` — 数值统计：逗号/空格/分号分隔数字串的描述统计（纯计算）。

## xg_platform.plugin_text_analysis

内置受信插件处理器：文本分析增强（纯计算、只读、零文件/网络）。

- `sentiment(arguments: dict[str, Any])` — 情感分析：词典命中计数 + 否定翻转，分数 -1..1（纯计算）。
- `summarize(arguments: dict[str, Any])` — 抽取式摘要：词频打分选句、保持原文顺序（纯计算）。

## xg_platform.plugin_text_tools

内置受信插件处理器：文本处理（纯计算、只读、零网络/文件访问）。

- `word_count(arguments: dict[str, Any])` — 字数统计：字符/汉字/英文词/行/句计数（纯计算）。
- `keywords(arguments: dict[str, Any])` — 关键词提取：英文词频 + 中文 bigram 词频（纯计算）。

## xg_platform.plugins

插件与扩展机制：本地 JSON 清单声明只读工具（全离线，fail-closed）。

- `class PluginError` — 插件清单/状态不合法（fail-closed，不降级执行）。
- `class BuiltinHandler` — 内置受信处理器登记：引用 + 固定 schema + 固定能力。
- `class PluginTool`；公开方法：`to_spec`、`handler_ref`、`to_dict`
- `class PluginDependency` — 插件依赖声明：依赖插件名 + 可选最低版本。；公开方法：`to_dict`
- `class Plugin`；公开方法：`to_dict`
- `parse_plugin(data: Any, *, source: str=…)` — 校验并构造插件；任何越界声明直接拒绝（不降级执行）。
- `load_plugins(plugins_dir: Path \| None=…)` — 加载目录下全部 *.json 清单；坏清单整体拒绝，不静默跳过。
- `load_enabled(data_dir: Path)` — 读启用集合；状态文件缺失=全部禁用，损坏=fail-closed 报错。
- `set_plugin_enabled(name: str, enabled: bool, *, plugins_dir: Path \| None=…, data_dir: Path)` — 显式启用/禁用插件并持久化；未知插件拒绝。
- `enabled_plugins(plugins_dir: Path \| None=…, *, data_dir: Path)` — 已启用插件（清单校验通过且状态显式启用）；其余不可用。
- `plugin_tool_registrations(plugins: tuple[Plugin, ...])` — 启用插件的工具注册表（规格+受信处理器），供网关/闭环注入。
- `collect_plugins(plugins_dir: Path \| None=…, *, data_dir: Path)` — 仪表盘/CLI 用聚合；清单或状态损坏降级为 error，不崩溃。
- `plugin_tool_owners(plugins: tuple[Plugin, ...])` — 工具 ID → 所属插件名（配额统计/拦截用）。
- `load_catalog(plugins_dir: Path \| None=…, *, plugins: dict[str, Plugin] \| None=…)` — 加载 plugins/catalog.json 并与清单严格交叉校验（防漂移）。
- `search_catalog(query: str, plugins_dir: Path \| None=…, *, data_dir: Path \| None=…)` — 按名称/标题/分类/描述/工具检索插件目录（本地，零成本）。
- `class PluginQuota` — 单插件每日资源配额：调用次数 + 输出字符（有界校验）。；公开方法：`to_dict`
- `class PluginUsageStore` — 插件用量统计与配额拦截：data/plugin_usage.json（原子写）。；公开方法：`today_usage`、`check`、`record`

## xg_platform.policy

保守的本地安全策略；只做判定，不执行动作。

- `evaluate_action(action: str, *, explicit_approval: bool=…)`

## xg_platform.policy_fingerprint

Canonical, secret-free fingerprints for offline gateway policy configuration.

- `build_policy_fingerprint(cost_policy: CostPolicy, gateway_policy: GatewayPolicy, price: PriceSnapshot, ledger_database: str \| Path, *, ledger_schema_version: int=…, utc_window: str=…)` — Return a stable digest; raw database path is included only in hashed payload.
- `class PolicyConfigurationMismatch` — The ledger is already bound to a different budget configuration.
- `bind_policy_fingerprint(ledger_database: str \| Path, fingerprint: str, *, now: datetime \| None=…)` — Bind one ledger to one policy; changed limits fail closed until reviewed.

## xg_platform.production_readiness

生产就绪准备（v0.6）：上线清单 + 演练脚本生成 + UNKNOWN 处置 + 就绪聚合。

- `build_launch_checklist()` — 生产 Listener/SCM 上线清单（纯数据，不执行任何一项）。
- `validate_checklist(checklist: dict)` — 清单结构校验：批准门在安装前、回滚齐全、永不自动执行。
- `render_rehearsal_script(root: str \| Path \| None=…)` — 演练脚本（只读）：查服务状态 + doctor，不改任何系统状态。
- `render_install_script(root: str \| Path \| None=…)` — 安装脚本模板：默认 dry-run；执行须 -Execute + 输入确认短语。
- `render_rollback_script(root: str \| Path \| None=…)` — 回滚脚本模板：默认 dry-run；执行须 -Execute + 输入确认短语。
- `write_production_scripts(root: str \| Path \| None=…, data_dir: str \| Path \| None=…)` — 把演练/安装/回滚脚本写入 data/，返回路径与全量 sha256。
- `verify_production_scripts(root: str \| Path \| None=…, data_dir: str \| Path \| None=…)` — 比对脚本与 manifest 哈希（R5 M8 scripts --verify）。
- `validate_unknown_evidence(bundle: Any, *, now: datetime \| None=…)` — 校验 UNKNOWN 处置证据包（纯结构校验，不写 ledger、不清除隔离）。
- `load_unknown_bundle(path: str \| Path)` — fd 限长读取证据包 JSON（≤256KB）。
- `scan_unknown_requests(data_dir: str \| Path \| None=…)` — 只读扫描 data/ 下 Guardian ledger 的 UNKNOWN 存量（不建库）。
- `production_readiness_summary(root: str \| Path \| None=…, data_dir: str \| Path \| None=…)` — 轻量只读摘要（供 doctor 安全门）：清单校验 + UNKNOWN 存量。
- `collect_production_readiness(root: str \| Path \| None=…, data_dir: str \| Path \| None=…)` — 上线前检查聚合（只读）：doctor + 清单 + 脚本 + UNKNOWN + blockers。
- `format_production_readiness(report: dict)`

## xg_platform.production_tool_executor

Bridge ToolGateway execution to the authenticated Windows Gateway Service Host.

- `class GatewayServiceHostExecutor` — Use the production Guardian/Worker Pipe lifecycle, never the test worker.；公开方法：`establish_service_identity`、`execute`

## xg_platform.project_readonly_gateway

Trusted factory for the three bounded project read-only tools.

- `create_project_readonly_gateway(*, host, audit_database: str \| Path, agents: Mapping[str, Agent])` — Compose ToolGateway with the production Guardian host; process launch remains per-call.

## xg_platform.project_readonly_gateway_service

Explicit composition root for the bounded project read-only Gateway service.

- `class ProjectReadonlyGatewayService` — Owned composition; shutdown drains Guardian-owned Worker resources.；公开方法：`shutdown`
- `create_project_readonly_gateway_service(*, audit_database: str \| Path, agents: Mapping[str, Agent], project_root: str \| Path \| None=…)` — Build the three-tool composition under its pinned Windows service identity.

## xg_platform.project_readonly_handlers

Bounded, project-root-only read handlers for the isolated Tool Worker.

- `project_root_from_env()`
- `class ReadOnlyHandlerError` — Safe, non-sensitive failure for an invalid read request.
- `list_directory(arguments: dict)`
- `read_text(arguments: dict)`
- `read_test_result(arguments: dict)`

## xg_platform.prompt_engineering

Prompt 工程：角色模板、上下文组装、结构化输出校验（离线）。

- `system_prompt(role: str)`
- `class AssembledPrompt`；公开方法：`to_dict`
- `assemble_context(*, role: str, task: str, memories: Sequence[Any]=…, knowledge: Sequence[Any]=…, acceptance_criteria: Sequence[str]=…, max_chars: int=…)` — 组装 system+user 提示；总长受 max_chars 约束，超限截断参考数据。
- `class OutputValidationError` — 模型输出不符合结构化 schema（附全部错误清单）。
- `parse_structured_output(text: str, schema: Mapping)` — 解析并校验模型结构化输出；修复失败抛 OutputValidationError。
- `class StructuredResult`
- `call_with_repair(caller: Callable[[str], str], prompt: str, schema: Mapping, *, max_retries: int=…)` — 结构化输出修复重试（Mock 验证）：校验失败把错误回喂 caller 重答。

## xg_platform.provider_resilience

离线 Provider 故障分类；默认不重试，避免不确定请求造成重复计费。

- `class FailureKind`
- `class FailureAssessment`
- `classify_provider_failure(*, status_code: int \| None=…, exception_type: str \| None=…)`

## xg_platform.quant_research

Quant research deepening \(local simulation only, zero real funds\).

- `class QuantResearchError` — Invalid quant-research input.
- `resample_candles(candles: Sequence[Candle], source_bar: str, target_bar: str, *, drop_incomplete: bool=…)` — Aggregate candles into a coarser timeframe \(e.g. 1H -&gt; 4H/1D\).
- `multi_timeframe(candles: Sequence[Candle], source_bar: str, targets: Sequence[str])` — Resample one series into several timeframes at once.
- `align_candles(series: Mapping[str, Sequence[Candle]])` — Inner-join several series on common timestamps.
- `log_returns(closes: Sequence[float])`
- `realized_volatility(closes: Sequence[float], *, periods_per_year: float=…)` — Annualized stdev of log returns over the supplied window.
- `volatility_target_weight(target_vol: float, realized_vol: float, *, max_weight: float=…)` — Exposure weight so portfolio vol tracks ''target_vol''.
- `kelly_fraction(win_rate: float, avg_win: float, avg_loss: float, *, fraction: float=…, cap: float=…)` — Capped fractional Kelly: f = p - \(1-p\)/b, b = avg_win/avg_loss.
- `equal_weights(symbols: Sequence[str])`
- `risk_parity_weights(volatilities: Mapping[str, float])` — Inverse-volatility weights \(equal risk contribution approx.\).
- `monthly_returns(points: Sequence[Mapping[str, Any]])` — Calendar-month returns from equity points \(ts + equity\).
- `rolling_sharpe(equities: Sequence[float], *, window: int=…, periods_per_year: float=…)` — Annualized Sharpe over each trailing ''window'' of returns.
- `correlation_matrix(series: Mapping[str, Sequence[float]])` — Pearson correlation of log returns between aligned close series.
- `run_portfolio_backtest(series: Mapping[str, Sequence[Candle]], *, weighting: str=…, rebalance_every: int=…, vol_lookback: int=…, target_vol: float \| None=…, kelly_cap: float \| None=…, drawdown_breaker_pct: float \| Non` — Long-only multi-asset weight portfolio, simulated locally.
- `run_strategy_combo_backtest(candles: Sequence[Candle], *, source_bar: str=…, trend_bar: str=…, trend_weight: float=…, mean_reversion_weight: float=…, trend_fast: int=…, trend_slow: int=…, mean_reversion_window: int=…, me` — Trend + mean-reversion sleeve combination, simulated locally.
- `risk_budget_report(equity: float, allocations: Sequence[Mapping[str, Any]], *, target_vol: float \| None=…, max_gross: float=…, max_single_weight: float=…, daily_loss_limit_pct: float=…, drawdown_limit_pct: float=…, allo` — Risk-budget and position-sizing advice \(simulation only\).
- `detect_strategy_decay(equities: Sequence[float], *, window: int=…, baseline_window: int \| None=…, min_sharpe: float=…, max_drawdown_pct: float=…, decay_ratio: float=…, periods_per_year: float=…)` — Rolling-performance decay detection over an equity curve.

## xg_platform.readonly_agent_loop

AgentRuntime minimal read-only integration loop \(offline, fail-closed\).

- `class SubprocessReadOnlyExecutor` — Runs static-registry handlers in a bounded child process \(offline\).；公开方法：`execute`
- `create_offline_readonly_tool_gateway(*, audit_database: str \| Path, agents: dict[str, Agent], project_root: str \| Path \| None=…, enable_okx_readonly: bool=…, enable_paper_trading: bool=…, enable_write_approval: bool=…` — OKX/paper/write/web/sandbox tools register only when enabled.
- `class ReadOnlyLoopResult`
- `class ReadOnlyAgentLoop` — Composes AgentRuntime + OfflineModelGateway + ToolGateway, read-only.；公开方法：`run`

## xg_platform.registry

静态智能体注册表：只描述角色和权限，不执行工具。

- `class Agent`
- `load_registry(path: str \| Path)`

## xg_platform.release_package

可移植发布包导出：核心代码 zip + 校验清单（不执行安装）。

- `class ReleasePackageError` — 打包/校验的 fail-closed 错误。
- `package_name(version: str \| None=…)`
- `export_package(root: Path \| None=…, output_dir: Path \| None=…, *, version: str \| None=…)` — 导出可移植 zip 到 data/releases/（原子写），返回清单摘要。
- `verify_package(zip_path: Path)` — 校验发布包：清单哈希逐文件核对 + 排除口径复查。只读。

## xg_platform.report_export

仪表盘报告导出（HTML/PDF 骨架，离线、零成本、只读聚合）。

- `build_dashboard_report(data_dir: Path \| None=…, days: int=…, now: datetime \| None=…)` — 聚合报告数据（只读，逐源降级口径同 visualization）。
- `render_report_html(report: dict)`
- `render_report_pdf(report: dict)` — 最小 PDF 1.4 骨架：ASCII 指标摘要（中文明细见 HTML 报告）。
- `export_dashboard_report(data_dir: Path \| None=…, fmt: str=…, days: int=…, now: datetime \| None=…)` — 导出到 data/reports/（原子落盘），返回路径与异常计数。

## xg_platform.retrieval_eval

混合检索质量评估：标注集召回率基准（全本地、零成本）。

- `class EvalCase`；公开方法：`relevant_map`
- `make_case(query: Any, relevant: Any)` — 校验并构造一条标注用例；relevant 为 {ref_id: grade} 或
- `make_cases(raw: Any)`
- `recall_at_k(ranking: Sequence[str], relevant: dict, k: int)`
- `precision_at_k(ranking: Sequence[str], relevant: dict, k: int)`
- `reciprocal_rank(ranking: Sequence[str], relevant: dict)`
- `ndcg_at_k(ranking: Sequence[str], relevant: dict, k: int)`
- `evaluate_rankings(cases: Sequence[EvalCase], rankings: Sequence[Sequence[str]], ks: Sequence[int]=…)` — 给定每条查询的排序结果（ref_id 列表）算平均指标。
- `evaluate_retrieval(cases: Any, *, knowledge_base: Any=…, memory_store: Any=…, ks: Sequence[int]=…, namespace: str \| None=…)` — 关键词/语义/混合三模式对比（同一标注集、同一 K）。
- `evaluate_sample_benchmark(ks: Sequence[int]=…)` — 合成语料基准：临时目录构建知识库+记忆，标注查询评估。

## xg_platform.runtime_backup

Component-consistent backup/restore for runtime SQLite and TaskStore state.

- `create_runtime_backup(memory_db_path: str \| Path, task_store: Any, destination: str \| Path)` — Create a new backup directory; never overwrite an existing destination.
- `restore_runtime_backup(backup_dir: str \| Path, target_dir: str \| Path)` — Verify a backup and restore it into a brand-new directory only.

## xg_platform.scheduler_setup

调度器真自动化准备：计划任务脚本生成 + tick 心跳 + 默认规则包。

- `render_install_script(root: str \| Path \| None=…, *, interval_minutes: int=…)` — 生成挂载脚本内容（纯文本，不执行）。
- `render_uninstall_script()` — 生成卸载脚本内容（纯文本，不执行）。
- `write_scheduler_scripts(root: str \| Path \| None=…, data_dir: str \| Path \| None=…, *, interval_minutes: int=…)` — 把安装/卸载脚本原子写入 data/，返回路径与 sha256。
- `record_tick_heartbeat(db_path: str \| Path, *, source: str=…, status: str=…, detail: str=…, now: datetime \| None=…)` — 落一条 tick 心跳（保留最近 HEARTBEAT_KEEP 条）。
- `safe_record_tick_heartbeat(db_path: str \| Path, **kwargs)` — 心跳落表失败不拖垮 tick 主流程。
- `collect_scheduler_health(data_dir: str \| Path, *, now: datetime \| None=…, stale_after_seconds: int=…, expected_interval_seconds: int=…)` — 调度健康只读聚合：上次 tick/下次预计/是否停滞。
- `check_scheduler_stale(data_dir: str \| Path, *, now: datetime \| None=…, stale_after_seconds: int=…)` — 长时间未 tick 则进告警中心；同一次停滞只报一次。
- `format_scheduler_health(health: dict)`
- `install_default_rule_pack(engine, *, now: datetime \| None=…)` — 显式添加默认巡检规则包；幂等，同名已存在跳过不覆盖。

## xg_platform.semantic_search

本地语义检索：TF-IDF + 字符 n-gram 向量（纯标准库，零成本）。

- `class TfidfIndex` — 有界 TF-IDF 索引：build 一次，cosine 查询多次。；公开方法：`query`、`similar_to`
- `extract_keywords(text: str, *, limit: int=…)` — 规则关键词：英文词频 + 中文双字组频次，去停用词。
- `summarize_text(text: str, *, max_chars: int=…)` — 抽取式规则摘要：句子按关键词覆盖+位置打分，原序拼回。
- `class HybridHit`；公开方法：`citation`、`to_dict`
- `hybrid_search(query: str, *, knowledge_base: Any=…, memory_store: Any=…, limit: int=…, namespace: str \| None=…, include_history: bool=…)` — 知识库 + 长期记忆语义混合召回，统一按相似度排序。

## xg_platform.shared_memory

带角色权限校验的共享项目记忆访问层。

- `class SharedMemoryService` — 记忆读写必须由注册表显式授权；不自动采集对话或密钥。；公开方法：`search`、`list_recent`、`add`

## xg_platform.skills

智能体技能系统：可复用技能包（本地 JSON 定义，全离线）。

- `class SkillError` — 技能定义或执行参数不合法（fail-closed）。
- `class SkillStep`
- `class Skill`；公开方法：`risk_level`、`default_enabled`、`to_dict`
- `skill_content_hash(skill: Skill)` — 技能内容哈希（启用绑定用）：全部语义字段+派生风险。
- `parse_skill(data: Any, *, source: str=…)` — 校验并构造技能；任何越界声明直接拒绝（不降级执行）。
- `load_skills(skills_dir: Path \| None=…)` — 加载目录下全部 *.json 技能；坏文件整体拒绝，不静默跳过。
- `match_skill_with_hits(text: str, skills: dict[str, Skill])` — 意图匹配并返回命中数（供被禁 elevated 优先拦截判定）。
- `match_skill(text: str, skills: dict[str, Skill])` — 意图匹配：触发词命中数最高者胜；平局按名称确定性排序。
- `render_arguments(skill: Skill, params: dict[str, str])` — 合并默认参数并渲染每步参数模板；未知参数拒绝。
- `class SkillRunResult`
- `class SkillRunner` — 技能执行：逐步走复合任务服务（分解/审计/记忆），失败即停。；公开方法：`run`
- `class CatalogEntry`；公开方法：`to_dict`
- `load_catalog(skills_dir: Path \| None=…, *, data_dir: Path \| None=…)` — 读 skills/catalog.json 索引并与已装技能严格交叉校验。
- `search_catalog(query: str, entries: tuple[CatalogEntry, ...])` — 目录检索：名称/标题/分类/描述/触发词子串命中，命中多者靠前。
- `load_skill_state(data_dir: Path)` — 读启用状态；缺失=空状态（内置默认启用），损坏=fail-closed 报错。
- `skill_enabled(name: str, state: dict[str, Any], skill: Skill \| None=…)` — 启用判定：显式禁用 &gt; 显式启用（哈希须匹配）&gt; 新装默认
- `enabled_skills(skills_dir: Path \| None=…, *, data_dir: Path)` — 已启用技能（校验通过且启用门放行）；其余不可匹配/执行。
- `collect_skill_rows(skills_dir: Path \| None=…, *, data_dir: Path)` — 仪表盘/控制台聚合：技能行+启用状态，坏包/坏状态降级报错。
- `set_skill_enabled(name: str, enabled: bool, *, skills_dir: Path \| None=…, data_dir: Path)` — 显式启用/禁用技能并持久化；未知技能拒绝。
- `install_local_skill(source: Path, *, skills_dir: Path \| None=…, data_dir: Path)` — 本地技能包校验后入库：默认禁用，须显式 enable 才可用。

## xg_platform.specialist_collaboration

多智能体真协作：角色专长路由 + 研究→执行→审计流水线（全离线）。

- `class CollaborationError` — 路由/流水线参数或模板不合法（fail-closed）。
- `class SpecialistAssignment`；公开方法：`executable`、`to_dict`
- `class SpecialistRouter` — 按领域把任务派给专长角色；能力/启用校验与注册表一致。；公开方法：`route`、`roster`
- `class PipelineStageSpec`
- `class PipelineTemplate`；公开方法：`to_dict`
- `parse_pipeline_template(data: Any)` — 校验流水线模板：三段顺序固定、审计段必须审计员角色。
- `load_pipeline_template(path: str \| Path \| None=…)`
- `class StageResult`；公开方法：`to_dict`
- `class PipelineResult`；公开方法：`to_dict`、`render`
- `class CollaborationPipeline` — 研究→执行→审计三段流水线；执行走既有只读闭环安全门。；公开方法：`run`

## xg_platform.strategies

Backtest strategies and comparison \(offline simulation only\).

- `class RsiMeanReversion` — Buy when RSI falls to/below oversold; close when it recovers to；公开方法：`on_candle`
- `class Breakout` — Donchian breakout: buy on a close above the prior ''lookback''；公开方法：`on_candle`
- `default_strategies(symbol: str=…, qty: float=…, leverage: float=…)`
- `compare_strategies(candles: list[Candle], *, symbol: str=…, qty: float=…, leverage: float=…, initial_cash: float=…, limits: RiskLimits \| None=…)` — Run every default strategy on the same dataset, same account
- `parameter_sensitivity(candles: list[Candle], *, symbol: str=…, qty: float=…, leverage: float=…, initial_cash: float=…, limits: RiskLimits \| None=…)` — Small deterministic parameter grids per strategy family.

## xg_platform.strategy_lab

Strategy laboratory and paper replay analytics \(simulation only\).

- `class StrategyLabError` — Invalid lab input or unavailable persisted replay data.
- `class StrategySpec` — Serializable description of one built-in simulated strategy.；公开方法：`normalized_params`、`name`、`create`、`to_dict`
- `class PaperReplaySession` — Advance a paper account exactly one supplied candle at a time.；公开方法：`done`、`final_close_applied`、`step`、`run_all`、`result`
- `replay_strategy(spec: StrategySpec, candles: Sequence[Candle], *, initial_cash: float=…, limits: RiskLimits \| None=…, warmup_candles: Sequence[Candle]=…, periods_per_year: float=…)`
- `build_scorecard(points: Sequence[Mapping[str, Any]], *, initial_cash: float, closed_trade_pnls: Sequence[float]=…, fees_paid: float=…, turnover_notional: float=…, risk_rejections: int=…, exposure_candles: int \| None=…, ` — Transparent simulated scorecard; score is comparative, not advice.
- `build_risk_report(points: Sequence[Mapping[str, Any]], *, scorecard: Mapping[str, Any], closed_trade_pnls: Sequence[float]=…, current_qty: float=…, leverage: float=…, last_close: float \| None=…, target_max_drawdown_pct:` — Drawdown attribution and conservative simulated sizing guidance.
- `default_parameter_grid(family: str)`
- `run_grid_search(candles: Sequence[Candle], *, family: str=…, grid: Mapping[str, Sequence[Any]] \| None=…, direction: str=…, train_ratio: float=…, symbol: str=…, qty: float=…, leverage: float=…, initial_cash: float=…, lim` — Chronological grid search with out-of-sample validation.
- `save_replay_result(result: Mapping[str, Any], *, data_dir: str \| Path \| None=…, run_id: str \| None=…, created_at: str \| None=…)` — Persist one replay run and every position/equity point.
- `collect_replay(data_dir: str \| Path \| None=…, *, limit_runs: int=…, max_points: int=…)` — Read-only dashboard aggregation; missing/corrupt data degrades.

## xg_platform.task_intake

Authenticated, idempotent intake for external task proposals.

- `class IntakeRejected` — A signed proposal failed schema or policy validation.
- `class TaskIntakeService` — HMAC-authenticated proposal inbox with persistent nonce/idempotency checks.；公开方法：`signature`、`submit`

## xg_platform.task_intake_http

Fail-closed WSGI transport adapter for task proposals.

- `class SlidingWindowRateLimiter` — Small bounded in-process sliding-window limiter; use an edge limiter for multi-worker deployments.；公开方法：`allow`
- `class TaskIntakeWSGIApp` — Expose TaskIntakeService through a bounded, loopback-only WSGI callable.
- `load_keyring_from_environment(environ: Mapping[str, str] \| None=…)` — Load explicitly injected HMAC keys without logging or persisting their values.

## xg_platform.task_queue

任务队列与异步执行（单步 tick worker、无常驻进程）。

- `class QueuedTask`；公开方法：`to_dict`
- `class QueueOutcome`
- `class TaskQueue` — SQLite 任务队列。''alert_store'' 可注入；默认同库 AlertStore。；公开方法：`alert_store`、`submit`、`get`、`list_tasks`、`counts`、`cancel`、`claim_next`、`tick`、`recover_stale`
- `collect_queue(data_dir: str \| Path)` — 仪表盘/状态聚合：只读查询，缺失/损坏降级，不崩溃不建表。

## xg_platform.task_service

总指挥任务入口：策略检查、路由、任务登记；不执行实际动作。

- `class TaskService`；公开方法：`submit`、`approve`、`reject`

## xg_platform.task_store

原子写入的本地任务存储；不执行 shell 或外部动作。

- `utc_now()`
- `class TaskStore`；公开方法：`snapshot_bytes`、`create`、`get`、`list_tasks`、`audit_events`、`transition`

## xg_platform.team_orchestration

智能体协作深化：任务竞标/负载均衡 + 冲突仲裁 + 团队绩效（离线模拟）。

- `normalize_safety_text(text: str)` — 统一规范化：NFKC（全半角/兼容字符）+ 去零宽 + casefold。
- `unsafe_text_hits(text: Any)` — 规范化后扫描越界词；否定语境命中豁免，返回越界词元组。
- `canonical_capability(capability: Any)` — 能力名规范化：NFKC/去零宽/去空白/casefold，防全角绕过。
- `capability_is_safe(capability: Any)` — 只读/研究白名单判定；危险词元优先，未知能力 fail-closed。
- `class BidTask`
- `class AgentBid`；公开方法：`to_dict`
- `class BidResult`；公开方法：`to_dict`
- `class TeamAuction` — 专家竞标 + 负载均衡（离线模拟，确定性评分）。；公开方法：`collect_bids`、`award`、`assign_batch`
- `class Proposal`
- `class ArbitrationResult`；公开方法：`to_dict`
- `class ConflictArbiter` — 审计员冲突仲裁：安全优先、证据次之、平局升级人工。；公开方法：`arbitrate`
- `class PerformanceRecord`
- `class TeamPerformance` — 团队绩效评估与角色优化建议（只建议，不自动调整）。；公开方法：`evaluate`

## xg_platform.tool_gateway

Fail-closed tool gateway with Windows isolated Worker execution.

- `class ToolDeniedError`
- `class ToolValidationError`
- `class ToolAuditError`
- `class ToolSpec`
- `class ToolApproval`
- `class ToolResult`
- `class ToolGateway` — Trusted registry + one-use approval + audit-first isolated execution.；公开方法：`agents`、`specs`、`handlers`、`issue_approval`、`invoke`、`reconcile_started`

## xg_platform.visualization

数据可视化聚合：任务/工具/活动/记忆的只读统计（零成本、离线）。

- `detect_trend_anomalies(series: list[dict], metric: str, value_key: str=…, z_threshold: float=…)` — 趋势异常标注：中位数/MAD 稳健 z 分数检出尖峰与骤降。
- `collect_visualization(data_dir: Path \| None=…, days: int=…, now: datetime \| None=…)` — 全部图表聚合；逐源降级，缺失源对应字段为 None/空。

## xg_platform.web_fetch

网页只读抓取工具 ''web.fetch''（默认禁用，SSRF 防护，零成本）。

- `class WebFetchDeniedError` — URL 不在 allowlist 或命中 SSRF 防护，请求前拒绝。
- `class WebFetchNotEnabledError` — transport 未显式开启，fail-closed，未发请求。
- `class WebFetchError` — 脱敏后的抓取失败（只带状态/类型，不带响应体）。
- `class WebFetchConfig`；公开方法：`from_file`
- `class WebResponse`
- `class FetchResult`；公开方法：`to_dict`
- `html_to_text(html: str)` — HTML -&gt; \(title, 纯文本\)；脚本/样式内容一律丢弃。
- `class WebFetcher` — allowlist + SSRF 防护的只读抓取器；transport 默认禁用。；公开方法：`validate_url`、`fetch`
- `web_fetch(arguments: dict[str, Any])` — 工具 handler（能力 ''web.read''）：默认禁用，fail-closed。

## xg_platform.windows_gateway_host_adapter

Concrete, opt-in Win32 GatewayHostApi adapter.

- `class Win32GatewayHostAdapter` — Maps GatewayHostApi calls to existing narrow Win32 primitives.；公开方法：`current_process_id`、`resolve_service_sid`、`process_has_sid`、`create_worker_suspended`、`verify_worker_suspended`、`create_kill_on_close_job`、`unresolved_resource_count`、`retry_unresolved_resource_cleanup`、`assign_process_to_job`、`create_session_pipe`、`prepare_pipe_connection`、`resume_worker`、`connect_session_pipe`、`authenticate_pipe_peers`、`wait_worker_result`、`terminate_worker`、`query_job_active_processes`、`disconnect_pipe`、`close_pipe`、`close_job`、`close_worker_handles`

## xg_platform.windows_guardian_fence

Narrow Win32 adapters for Guardian mutex ownership and process identity.

- `class WindowsGuardianFenceError`
- `class MutexAcquireTimeout`
- `class MutexOwnershipLost`
- `class MutexApi`；公开方法：`create_mutex`、`wait`、`release`、`close`、`current_thread_id`
- `class WindowsGlobalMutexGuard` — Thread-affine owner for one named Global mutex handle.；公开方法：`acquire`、`was_abandoned`、`released`、`poisoned`、`assert_mutex_held_by_current_thread`、`reconcile_with_observer`、`assert_owned_by_current_thread`、`release`、`retry_close_after_release`
- `class ProcessIdentityResult`
- `class ProcessApi`；公开方法：`open_process`、`wait`、`creation_filetime`、`last_error`、`close`
- `class WindowsProcessInstanceObserver` — Observes PID liveness and creation FILETIME; it never trusts caller exit flags.；公开方法：`pending_close_count`、`retry_pending_closes`、`query`、`query_detailed`

## xg_platform.windows_mutex_security

Fail-closed security descriptor policy for the Guardian Global mutex.

- `class MutexSecurityPolicyError` — The service SID or generated mutex DACL is not an accepted policy.
- `class GuardianMutexSecurityPolicy`
- `build_guardian_mutex_security_policy(service_sid: str)`
- `validate_guardian_mutex_security_policy(policy: GuardianMutexSecurityPolicy)`

## xg_platform.windows_named_pipe

Fail-closed Named Pipe primitives for the ToolGateway service boundary.

- `class NamedPipeError` — Named Pipe setup or peer authentication failed.
- `build_session_pipe_name(session_id: str)`
- `validate_session_pipe_name(pipe_name: str)`
- `server_pipe_open_mode()`
- `client_pipe_flags()`
- `server_pipe_mode()`
- `class NamedPipeApi`；公开方法：`get_client_pid`、`get_server_pid`
- `authenticate_worker_client(pipe_handle: int, expected_worker_pid: int, api: NamedPipeApi)`
- `authenticate_gateway_server(pipe_handle: int, expected_gateway_pid: int, service_sid: str, pipe_api: NamedPipeApi, identity_api=…)`
- `class HandshakeChallenge`
- `class HandshakeRegistry` — Single-use, PID-bound, short-lived anti-replay challenge registry.；公开方法：`issue`、`consume`
- `class PipeTransportApi` — Bounded transport operations; implementations must honor timeout/cancel.；公开方法：`read_some`、`write_some`
- `class PipeChannel` — Length-prefixed strict-JSON channel with bounded I/O and cancellation.；公开方法：`send`、`receive`
- `validate_worker_request(message: dict, expected_worker_pid: int)`
- `validate_gateway_response(message: dict, expected_request_id: str)`

## xg_platform.windows_overlapped_pipe

LEGACY standalone overlapped Named Pipe prototype; not used by production Gateway composition.

- `class Win32OverlappedApi` — Thin ctypes wrapper; construction is Windows-only and performs no I/O.；公开方法：`begin_connect`、`begin_read`、`begin_write`、`wait`、`cancel`、`result`、`quarantined_operations`、`quarantine_overflow`、`drain_after_cancel`、`close_operation`
- `class Win32OverlappedPipeTransport` — Legacy standalone prototype. Production uses windows_pipe_transport.Win32OverlappedTransport.；公开方法：`read_some`、`write_some`
- `class Win32OverlappedPipeAcceptor` — Legacy standalone prototype. Production uses windows_pipe_connection.Win32PipeConnection.；公开方法：`accept`

## xg_platform.windows_pipe_connection

Bounded ConnectNamedPipe lifecycle for the Gateway server side.

- `class PipeConnectionApi`；公开方法：`create_event`、`new_overlapped`、`start_connect`、`wait_event`、`get_result`、`cancel`、`disconnect_pipe`、`close_handle`
- `class Win32PipeConnection` — Single-instance server pipe lifecycle with bounded connect/cancel.；公开方法：`state`、`resource_bundle`、`connect_server`、`disconnect_server`、`close_server_handle`

## xg_platform.windows_pipe_handle_owner

Single owner for a Windows Named Pipe handle and its in-flight I/O.

- `class Win32PipeHandleApi`；公开方法：`disconnect`、`close`
- `class PipeHandleState`
- `class PipeHandleOwner` — Single native handle owner; close drains all operation leases first.；公开方法：`bind_resource_bundle`、`quarantine_reason`、`handle`、`state`、`active_operations`、`cancellation_event`、`acquire_io`、`operation`、`close`、`shutdown`、`maintenance_retry_close`
- `class OwnedPipeTransport` — Binds each transport operation to the owner's handle and cancellation fence.；公开方法：`read_some`、`write_some`
- `class OwnedPipeConnection` — Connect-only view: connection completion is leased; teardown stays with owner.；公开方法：`state`、`connect_server`

## xg_platform.windows_pipe_security

Native live security verification for Windows Named Pipe file objects.

- `class PipeSecurityVerificationError`
- `validate_pipe_acl_entries(entries, expected_service_sid)`
- `validate_pipe_owner_sid(owner_sid, expected_service_sid)`
- `class Win32PipeSecurityVerifier`；公开方法：`verify_live_security`

## xg_platform.windows_pipe_server_factory

Fail-closed security policy and factory for Windows Named Pipe servers.

- `class PipeServerSecurityError`
- `class PipeServerSecurityPolicy`
- `build_pipe_server_security_policy(service_sid: str)`
- `class PipeServerApi`；公开方法：`create_named_pipe`、`verify_live_security`、`disconnect`、`close`
- `class Win32PipeServerApi` — Native CreateNamedPipeW adapter with built-in live security verification.；公开方法：`create_named_pipe`、`verify_live_security`、`verify_process_service_identity`、`disconnect`、`close`
- `class PipeServerFactory`；公开方法：`for_native_windows_service`、`quarantined_count`、`retry_quarantined_close`、`create`

## xg_platform.windows_pipe_session

Correlated, PID-bound Gateway/Worker Named Pipe handshake orchestration.

- `gateway_worker_handshake(*, pipe_handle: int, expected_worker_pid: int, gateway_pid: int, service_sid: str, pipe_api, identity_api, registry: HandshakeRegistry, channel: PipeChannel, timeout_seconds: float=…)` — Authenticate the connected Worker client and consume a one-use challenge.
- `worker_gateway_handshake(*, pipe_handle: int, worker_pid: int, expected_gateway_pid: int, service_sid: str, pipe_api, identity_api, channel: PipeChannel, timeout_seconds: float=…)` — Authenticate the Gateway server identity and complete its challenge.

## xg_platform.windows_pipe_transport

Cancelable Win32 OVERLAPPED Named Pipe transport.

- `class OverlappedApi`；公开方法：`create_event`、`start_read`、`start_write`、`wait_event`、`get_result`、`cancel`、`close_handle`
- `class Win32OverlappedTransport` — PipeChannel transport; all blocking is bounded and cancellation drains I/O.；公开方法：`read_some`、`write_some`

## xg_platform.windows_resource_acquisition

- `class ResourceAcquisitionError` — Base error for explicit native-resource ownership failures.
- `class ResourceAcquisition` — Single-owner token for a stable resource bundle.；公开方法：`resource`、`owner`、`released`、`transfer`、`release`
- `class PipeResourceBundle` — Stable strong-reference root for one Pipe handle lifecycle.；公开方法：`register_operation`、`release_operation`、`register_unresolved`、`remove_unresolved`、`request_close`、`is_quiescent`、`begin_native_close`、`finish_native_close`、`mark_native_close_unknown`、`mark_closed`
- `class OverlappedOperationBundle` — Kernel-referenced OVERLAPPED + Event + buffer retained as one unit.；公开方法：`mark_terminal`、`mark_event_closed`、`quarantine`
- `class PartialPipeAcquisitionError`
- `class PartialOperationRetention` — Preallocated strong-reference root for resources acquired before bundle construction.
- `class ResourceQuarantineRegistry` — Adapter-owned strong-reference registry with bounded maintenance retries.；公开方法：`register`、`register_partial`、`discard_partial`、`partial_snapshot`、`retry_partial_pending`、`snapshot`、`for_pipe`、`retry_pending`、`discard_confirmed`

## xg_platform.windows_service_identity

Offline-first Windows service identity primitives for ToolGateway.

- `class ServiceIdentityError` — The Windows service identity could not be established safely.
- `derive_service_sid_candidate(service_name: str)` — Derive a candidate NT SERVICE SID without querying or changing Windows.
- `validate_service_sid(service_sid: str)`
- `build_pipe_sddl(service_sid: str)` — Protected DACL: only the service SID and LocalSystem receive full access.
- `build_guardian_mutex_sddl(service_sid: str)` — Protected DACL for the Guardian mutex; no inherited or broad principals.
- `validate_guardian_mutex_acl_entries(entries: Iterable[tuple[str, int, str, int]], expected_service_sid: str)` — Fail-closed validation of a parsed mutex DACL snapshot.
- `validate_guardian_mutex_owner_sid(owner_sid: str, expected_service_sid: str)` — Only SYSTEM or the pinned service SID may own and rewrite the mutex DACL.
- `assert_expected_peer_pid(actual_pid: int, expected_pid: int)`
- `class ServiceAclApi`；公开方法：`get_write_principals`
- `validate_service_binary_write_acl(write_principals: Iterable[str])` — Validate an ACL snapshot: only SYSTEM and Administrators may write the image.
- `assert_service_binary_acl(path: str, api: ServiceAclApi)`
- `class IdentityApi`；公开方法：`resolve_account_sid`、`process_has_sid`
- `class GuardianServiceIdentity` — Pinned identity of the OS-resource-owning Guardian Windows service.；公开方法：`derive_sid_candidate`、`resolve_sid`、`assert_process_is_service`
- `class ServiceIdentity`；公开方法：`derive_sid_candidate`、`resolve_sid`、`assert_process_is_service`、`assert_gateway_pipe_peer`、`assert_worker_pipe_peer`

## xg_platform.windows_suspended_process

Narrow Windows CREATE_SUSPENDED process primitive with explicit handle inheritance.

- `class SuspendedProcessError`
- `class ResourceAcquisition` — A single-owner token; ownership state is read-only to callers.；公开方法：`resource`、`owner`、`released`、`transfer`、`release`
- `class SuspendedProcessAcquisitionError`
- `class NativeSuspendedProcess`
- `class SuspendedProcessApi`；公开方法：`create_suspended`、`resume_thread`、`terminate_process`、`wait_process`、`close_handle`、`get_exit_code`
- `class WindowsSuspendedProcessLauncher` — Creates a child suspended, inheriting exactly stdin/stdout/stderr handles.；公开方法：`create`、`resume`、`terminate_and_close`、`cleanup_partial_result`
- `class SuspendedWorkerProcess` — Popen-compatible narrow wrapper around a suspended native Worker and two pipes.；公开方法：`poll`、`wait`、`kill`、`close_thread_handle`
- `create_suspended_worker_process(command: Sequence[str], *, cwd: str, environment: Mapping[str, str], launcher: WindowsSuspendedProcessLauncher \| None=…)` — Create a Worker suspended with only its three standard handles inherited.

## xg_platform.windows_worker_pipe_client

Worker-side Named Pipe session bootstrap.

- `class WorkerPipeSession` — Authenticated Worker session; caller owns its lifetime after connect.；公开方法：`close`
- `connect_worker_pipe_session(*, pipe_name: str, worker_pid: int, expected_gateway_pid: int, service_sid: str, pipe_api: Any \| None=…, identity_api: Any \| None=…, transport: Any \| None=…, timeout_seconds: float=…)` — Open, authenticate, and return a Worker session using injected adapters.
- `class GatewayPipeSession` — Connected server endpoint with independently retryable resource states.；公开方法：`disconnected`、`handle_closed`、`close`
- `authenticate_gateway_worker_on_pipe(*, pipe_handle: int, connection: Any, pipe_name: str, expected_worker_pid: int, gateway_pid: int, service_sid: str, registry: HandshakeRegistry \| None=…, pipe_api: Any, identity_api: ` — Authenticate on a server Pipe handle and connection owned by the caller.
- `accept_gateway_worker_session(*, pipe_name: str, expected_worker_pid: int, gateway_pid: int, service_sid: str, registry: HandshakeRegistry \| None=…, pipe_api: Any \| None=…, identity_api: Any \| None=…, connection_api: ` — Standalone opt-in convenience wrapper; Host should use the on-pipe seam.

## xg_platform.worker_handler_registry

Closed child-process Handler ID registry. Entries are trusted static code only.

（无顶层公开定义。）

## xg_platform.worker_termination

Bounded, fail-closed Windows Job termination confirmation policy.

- `class TerminationReport`
- `class JobTerminationController`；公开方法：`terminate_and_confirm`

## xg_platform.write_approval

Human approval gate for file writes \(default disabled, fail-closed\).

- `class AutoApprovePolicy` — Scoped always-allow for agent file writes. Default: OFF.；公开方法：`scope_reason`、`to_dict`
- `load_write_policy(config_path: str \| Path)` — Load policy from JSON config; missing file = OFF \(fail-closed\).
- `save_write_policy(config_path: str \| Path, policy: AutoApprovePolicy)` — Persist policy \(one-click on/off via approvals CLI\).
- `class WriteApprovalError` — Safe refusal: disabled, unapproved, expired, stale or replayed.
- `validate_write_target(relative_path: str, *, root: Path)` — Resolve a write target inside root; parent must already exist.
- `class WriteApprovalGate`；公开方法：`from_config`、`policy_status`、`set_auto_approve`、`audit_trail`、`submit`、`list_requests`、`get`、`decide`、`execute`
- `execute_approved_write(arguments: dict)` — Tool handler: executes only a human-approved queue request.
