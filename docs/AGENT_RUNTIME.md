# 专业智能体运行框架（安全预览阶段）

## 当前实现
- AgentRuntime 从静态注册表加载智能体和权限。
- AgentRequest/AgentResult 统一任务输入与结果结构。
- SafePlanningAgent 只生成文字规划，不访问文件、网络、shell 或外部工具。
- 派发前检查智能体存在、启用状态、角色模式和能力权限。
- 未注册、未启用、权限越界、缺少处理器、策略角色被当作执行器时均拒绝。
- 处理器若返回 execution_started=true 或身份不匹配，结果直接丢弃。
- 当前六个专业智能体保持禁用；安全监督角色不是普通任务执行器。

## 安全边界
本阶段“运行”只代表调用一个本地、无副作用的规划处理器，不代表真实工具执行。智能体不能自我授权，不能提升权限，也不能因模型输出而启动命令、交易、付款、删除或部署。

## 后续阶段
先完善可审计的能力目录和任务上下文，再为单一低风险能力开发隔离执行器；每次执行均需显式 allowlist、目录边界、超时、输出脱敏、备份和审计。高风险动作仍由用户明确批准。

## 只读集成闭环（2026-12-25）
- `readonly_agent_loop.ReadOnlyAgentLoop` 串联 AgentRuntime 权限/规划、成本门控 Mock 模型网关、ToolGateway 一次性 ticket 与审计、隔离子进程只读 handler（project.list_directory/read_text/read_test_result）。
- 模型输出仅为规划辅助，永不构成授权；写操作与非 allowlist 工具在发 ticket 前拒绝。
- 生产执行仍走 Guardian-host executor；离线子进程 executor 仅限静态注册表只读 handler。
- `openai_compatible_provider` 为真实模型接入点：默认 https://api.meta.ai/v1 + muse-spark-1.3，Key 只从环境变量 MODEL_API_KEY 读取，transport 默认禁用；开启需显式 transport_enabled=True 且环境变量已设置。

## OKX 只读骨架与状态 CLI（2026-12-25，零成本）
- `okx_readonly.OkXReadOnlyClient`：按 OKX 官方规范 HMAC-SHA256 签名（OK-ACCESS-* 头），GET-only 端点白名单（账户余额/持仓/订单查询/行情/产品信息共 8 个）；下单/撤单/改单/划转/提现等写端点在代码层硬拒绝，无构造非 GET 请求的代码路径。
- 凭据只从环境变量 OKX_API_KEY / OKX_API_SECRET / OKX_PASSPHRASE 读取，不落盘、不进日志/错误；transport 默认禁用，未发真实请求。后续开启顺序：只读 Key（永不开提现）→ 模拟盘 → 小额实盘（单独批准+风控+kill switch）。
- 闭环接入：工具 `okx.query`、能力 `okx.readonly`（quant_research 已授予但 agent 默认禁用）；网关注册与 loop 均需显式 enable_okx_readonly=True，handler 本身 transport 禁用、fail-closed 返回 not_enabled。
- `tools/platform_status.py`：一条命令自查测试基线、Guardian/闭环/provider/OKX 启用状态与最近审计摘要（--json / --audit-db），只读、不联网、不打印凭据值。

## 模拟交易层 paper trading（2026-12-25，零成本、全离线）
- `paper_trading.PaperAccount`：本地虚拟永续合约账户（初始资金可配），市价/限价/止损/止盈模拟撮合，taker/maker 手续费与滑点模型，持仓/已实现与未实现盈亏、保证金占用、简化强平价估算与强制平仓。模块无网络代码、不导入 OKX 连接器，代码层无真实下单路径。
- 风控 `RiskLimits`：单笔/总名义仓位上限、最大杠杆上限（默认 20x）、保证金充足校验、单日亏损熔断（熔断后只许减仓/平仓，跨日重置）、kill switch（API engage/release 或文件标志，停所有新开仓单，挂单触发时亦拦截）；所有风控拒绝留审计（audit 事件 risk_rejected）。
- 策略接口 `Strategy` 协议 + 示例 `MovingAverageCross`（快慢均线金叉开多、死叉平仓）；`generate_sample_candles` 本地确定性合成 K 线（种子固定，不联网）；`run_backtest` 输出收益/最大回撤/胜率/手续费/风控拒绝数报告，同输入结果确定。
- 闭环接入：工具 `paper.trade`、能力 `paper.trade`（quant_research 已授予但 agent 默认禁用）、风险级 `simulated`（网关硬限制：仅 paper.* 工具 + paper.trade 能力可用，真实写工具仍拒绝注册）；网关注册与 loop 均需显式 enable_paper_trading=True，模拟下单走一次性 ticket + 审计；虚拟账户状态存本地 data/paper_trading/<account>.json（账户名白名单校验防路径穿越）。
- 后续顺序不变：模拟交易验证策略与风控 → OKX 只读 Key → 模拟盘 → 小额实盘（单独批准+风控+kill switch，永不开提现）。

## 真实 K 线导入与多策略回测（2026-12-25，零成本）
- `candle_data` + `tools/fetch_candles.py`：从 OKX 公开端点 `GET /api/v5/market/candles` 拉 BTC/ETH 永续历史 K 线（免 Key、不碰账户），`after` 游标分页、页间限速、未确认 K 线丢弃防重绘；落 `data/candles/<INST>_<BAR>.json` 并标注来源/抓取时间。instrument/bar 白名单校验，transport 可注入做离线 Mock 测试。
- `strategies`：均线交叉（paper_trading）、RSI 均值回归（Wilder RSI，超卖买入/恢复退出）、Donchian 突破（通道突破买入/跌破退出），均支持 `direction="long"`（默认只做多）与 `direction="both"` 多空双向（趋势向下开空、反转一单反手，RSI 超买做空、突破下破通道做空），走同一模拟账户与风控（熔断/kill switch/仓位上限对做空同样生效）；`compare_strategies` 同数据集对比只做多与双向共 6 策略（含 buy-and-hold 参考行），仪表盘自动展示；回测反手拆平+开两单各过风控，日亏损熔断按 K 线日期跨日重置，`parameter_sensitivity` 输出 11 组参数敏感性小表。
- `tools/backtest_report.py --file data/candles/BTC-USDT-SWAP_1H.json`（或 `--sample` 合成数据）输出对比表，`--json` 机读。历史模拟不代表未来收益；真实数据回测在 Cameron 电脑运行。

## 本地仪表盘（2026-12-25，零成本）
- `tools/dashboard.py`：生成自包含静态 HTML 到 `data/dashboard.html`（内联 CSS/SVG，无 CDN/字体/脚本，不启动服务器，离线双击可开）。内容：平台状态（复用 `platform_status.collect_status`）、模拟账户（`data/paper_trading/*.json` 的权益/持仓/盈亏）、三策略回测对比表 + 纯 SVG 价格曲线（`data/candles/*.json`，单笔名义约 5,000）、最近审计摘要；中文深色界面，标注生成时间与“模拟非实盘”。
- 缺数据/文件损坏时优雅降级为“未启用/暂无数据/已跳过”提示，不崩溃；凭据只报环境变量存在性，不显示值。`--data-dir/--output/--audit-db` 可调。

## 智能体核心三件套（2026-12-25，零成本、拉回主线）
- 现状盘点：已有规则路由（orchestrator）、规划-only AgentRuntime、规则拆解协作预览（collaboration）、SQLite 共享记忆基础（memory_store/shared_memory）、只读执行闭环（readonly_agent_loop）；缺口为多角色真实派单/复核、DAG 调度、长期记忆召回。
- `agent_core.MultiAgentCoordinator`：总经理(commander)以任务信封（目标/上下文/验收标准）派单，审计员(safety_supervisor，policy 模式天然只读)独立复核给 PASS/FAIL；审计员不能派发执行任务、只接受 task.review/memory.read，违规拒绝并留协调审计（coordination_audit 表）。
- `agent_core.DagScheduler` + `MockPlanner`：子任务 DAG 依赖校验/环检测、拓扑调度、失败重试（max_retries）、跳过策略（skip_dependents/fail_fast/continue）、进度状态机（pending/running/succeeded/failed/skipped + history）。
- `agent_core.AgentMemoryStore`：SQLite 长期记忆（重要性 0-1、TTL 过期自动清理、标签），关键词（中英文分词）+标签+重要性评分召回，召回计数。
- `agent_core.CompositeAgentService`：端到端 召回记忆→Mock 分解（执行/汇总/审计三节点）→只读闭环执行（ticket/审计/成本门控不变）→审计 PASS 后自动沉淀经验记忆，下次任务召回注入。写工具仍 fail-closed 且不沉淀记忆。真实模型接入后仅替换规划器分解来源，调度与安全门不变。

## 工具扩展 + 写审批门（2026-12-25，零成本、智能体主线）
- 只读扩展 `extended_readonly_handlers`：`project.search_files`（glob）、`project.grep_files`（字面量 grep，防 ReDoS）、`project.git_status`（固定 argv、禁 hooks/fsmonitor，无 git/仓库时报 unavailable）、`project.system_info`；全部限定项目根、跳过隐藏/forbidden、符号链接拒绝、结果与扫描有界，接入闭环 allowlist+ticket+审计（能力 `project.read`）。
- 写审批门 `write_approval.WriteApprovalGate`：默认禁用（enabled=False 时提交/审批/执行全拒绝）。智能体提交写请求（目标/内容/摘要）→ SQLite 审批队列（`data/approvals.sqlite3`）生成 diff 预览与内容/基线哈希 → 人工用 `tools/approvals.py list/show/approve/reject` 决定 → 仅 approved 且未过期（默认 TTL 1 小时）且目标文件自提交后未被改动（base-hash 校验）时可一次性原子执行；pending/rejected/expired/已执行一律不写，全部状态变化留 `write_audit` 审计。写目标限项目内文本后缀，隐藏/forbidden/符号链接/越界拒绝，上限 256KB。
- 闭环接入：工具 `project.write_text`、能力 `project.write`（engineering 已授予但 agent 默认禁用）、新风险级 `write_approved`（网关硬限制仅该工具+能力可用）；网关注册与 loop 均需显式 `enable_write_approval=True`，handler 执行前再查审批队列状态，未批准在子进程内拒绝并留工具审计。
- 限定范围始终允许（Cameron 2026-12-25 决定）：`AutoApprovePolicy` 代码默认关，经 `config/write_policy.json` 开启（仓库配置已开）。范围内自动批准：项目内文本文件 ≤64KB、非隐藏/forbidden/.env/secrets/符号链接、非 `config/`；范围外或速率超限（20 次/小时）转人工审批，forbidden 路径仍直接拒绝。自动批准全程审计（`auto_approved` 事件含 content/diff 哈希，`tools/approvals.py audit <id>` 可查）；`tools/approvals.py policy off` 一键回人工模式。

## 对话入口 + 定时巡检 + 仪表盘智能体区（2026-12-25，零成本、智能体主线）
- `agent_chat.route_task` 规则理解层（Mock）：自然语言按领域关键词路由到角色智能体并选择只读工具（读文件/目录/Git/系统/搜索/grep/巡检）；写意图拒绝自动执行（走人工审批门）、量化/电脑/商业/情报等未启用专业智能体只规划不执行、审计意图路由审计员复核。真实模型接入后只替换理解层，执行与安全门不变。
- `tools/agent_chat.py` 本地对话 CLI：交互 REPL 与一次性任务（`--json`），命令 `/status /memory [关键词] /approvals /tasks /schedule /help /exit`；任务经 CompositeAgentService 分解→只读执行（ticket/审计）→审计员复核→记忆沉淀，历史落 `data/agent_state.sqlite3`（agent_tasks）。本地显式调用时 engineering 以会话级最小权限启用（仅 project.read、内存覆盖、不改 config/agents.json 持久配置），`--no-session-executor` 可关闭为只规划；/approvals 只读查看，决定仍用 tools/approvals.py。
- `agent_scheduler.AgentScheduler` + `tools/agent_scheduler.py`：cron 式定时只读巡检（间隔秒数/每日 HH:MM，定义/执行记录/失败告警落同一 agent_state.sqlite3 的 scheduled_jobs/scheduled_runs/scheduler_alerts）；单步 `tick --once` 不常驻（挂 Windows 计划任务/cron 周期运行），原子认领防并发重复、错过周期不补跑爆发、失败生成未确认告警并留协调审计。工具限只读 allowlist，写/OKX/模拟交易在定义阶段拒绝。`init-default` 创建每日 09:00 项目巡检 + 每小时系统信息。
- 仪表盘新增智能体指挥区：角色状态（总经理/研发工程/审计员及专业智能体、配置与会话启用说明）、记忆条数与最近记忆、待审批写请求、定时巡检与未确认告警、最近任务表；KPI 增加记忆/待审批卡。数据源只读打开，缺失/损坏优雅降级。
- 附带修复：`project.list_directory` 对 path="." 的根目录列举（此前拼接 "./entry" 被自身校验拒绝）。

## 智能体技能系统（2026-12-25）

- 技能包：`skills/*.json`（名称/描述/触发条件/步骤模板/所需能力/验收标准），`src/xg_platform/skills.py` 加载校验——能力白名单仅 project.read/memory.read/task.summarize/task.review，步骤工具仅只读 allowlist，写/交易能力与写工具在加载时硬拒绝，坏包整体报错不静默跳过。
- 内置技能：项目巡检报告（结构/Git/系统三步）、代码审查只读（文件清单+标记搜索）、文档摘要（读文档汇总）。
- 执行走 CompositeAgentService（分解/审计/记忆沉淀），逐步 ticket+审计；对话入口按触发词匹配技能（写/交易意图仍先拦截），`/skills` 查看列表。
- 管理 CLI：`py tools\skills.py list|show <name>|run <name> --param k=v`。
- 仪表盘新增「智能体技能 SKILLS」区（技能/描述/触发词/步骤/能力，坏包降级提示）。

## 自主任务循环（2026-12-25，零成本、智能体主线）
- `agent_goals.GoalStore/GoalRunner`：目标 = 描述 + 验收标准 + 预算上限（步数 ≤50 硬顶、模拟成本 ≤5 USD 硬顶），状态机 pending→running→completed/failed/budget_exceeded/acceptance_failed，落 `data/agent_state.sqlite3`（agent_goals/goal_steps/goal_audit）。
- 自主循环：Mock 规划器按连接词分解子任务 → 逐个经对话/复合服务执行（ticket/审计/成本门控不变，写意图仍拦截）→ 每步评估决定 continue/adjust（换表述重试）/complete/fail；步数与成本预算执行前硬检查，超限自动停并上报，绝不无界循环；每步最低模拟记账保证预算收敛。
- 完成判定：审计员规则复核（步骤成功 + 审计记录 + 验收标记须出现在产出中），验收失败不标记完成、不沉淀记忆；完成才沉淀经验记忆。已完成目标不可重跑，失败/超限/验收失败可调预算重跑。
- CLI：`py tools\goals.py create --title .. --description .. --accept 标记 --max-steps 10 --max-cost 0.10` / `list` / `run <id>` / `status <id>`；仪表盘新增「自主目标 GOALS」区与 KPI 卡。

## 网页只读工具 + 知识库（2026-12-25，零成本、智能体主线）
- `web_fetch.WebFetcher` + 工具 `web.fetch`（能力 `web.read`，已授予 global_intelligence/engineering 但 agent 默认禁用）：仅 HTTPS GET、域名 allowlist（`config/web_fetch.json`，默认 docs.python.org/www.okx.com/developer.mozilla.org）、禁止 userinfo/非 443 端口/IP 字面量/localhost 与内网后缀、DNS 解析逐 IP 拒绝私网/环回/链路本地/保留/组播（SSRF 防护）、重定向逐跳重新校验、响应大小（默认 512KB）/超时（10s）上限、仅文本类 Content-Type、HTML 转文本摘要（脚本/样式丢弃）。transport 与 resolver 可注入，测试全离线 Mock；DNS 校验与连接间 TOCTOU 为残余风险，allowlist 收窄暴露面。
- 三层门控默认全关：闭环 `enable_web_fetch` + 网关注册显式开启 + handler transport 需 `XG_ENABLE_WEB_FETCH=1` 或 `config/web_fetch.json` 中 `enabled: true`；未开启时静态校验后 fail-closed 返回 `not_enabled`，不发请求。对话入口 `py tools\agent_chat.py --enable-web-fetch 抓取 <URL>` 显式开启会话级 web.read，抓取成功自动沉淀知识库。
- `knowledge_base.KnowledgeBase`：SQLite `data/knowledge.sqlite3`，抓取/文档内容入库（标题/来源 URL 或文档标签/来源类型/摘要/抓取时间/内容哈希去重），FTS5 全文检索（不可用自动降级 LIKE），结果带来源标注。对话入口 `/knowledge [关键词]` 检索、「根据知识库…」自然语言引用来源回答（本地检索不联网）；管理 CLI `py tools\knowledge.py list|search|add-file|fetch --enable`（add-file 仅仓库内文本，fetch 无 --enable 拒绝）。
- 仪表盘新增「知识库 KNOWLEDGE」区与 KPI 卡（条目数/FTS 状态/最近条目来源），缺失/损坏优雅降级。

## 代码执行沙箱（2026-12-25，零成本、智能体主线）
- `code_sandbox` + 工具 `code.run`（能力 `code.run`，engineering 已授予但 agent 默认禁用）/`test.run`（能力 `tests.run`）：新风险级 `sandboxed`（网关硬限制仅该两工具+对应能力可用，伪装 shell/写工具拒绝注册）。三层门控默认全关：闭环 `enable_code_sandbox` + 网关注册显式开启 + handler 需 `XG_ENABLE_CODE_SANDBOX=1` 或 `config/code_sandbox.json` 中 `enabled: true`（仓库配置默认关）；未开启先静态校验再 fail-closed 返回 `not_enabled`，不执行。
- `code.run` 静态 AST 检查：导入仅纯计算 allowlist（math/json/re/collections 等），os/subprocess/socket/pathlib 等危险导入、open/eval/exec/__import__/getattr 等危险名称、一切下划线属性与 str.format 逃逸一律拒绝；代码上限 4000 字符。
- 执行隔离：独立子进程（`-I -B`）、临时沙箱工作目录、最小环境无凭据透传、超时硬上限 10s（默认 5s）超时杀进程、输出上限 8000 字符截断、受限 builtins（无 open/eval/exec/input）、audit hook 拦截 socket/subprocess/os.system/写文件，Unix 另加 CPU/内存/文件大小资源限制。进程级隔离非虚拟机级，残余风险靠 allowlist+默认禁用收窄。
- `test.run`：仅 `tests/test_*.py` 白名单相对路径（越界/不存在拒绝），固定 argv 跑 unittest，超时有界（默认/上限 25s），返回 Ran/OK/FAILED 摘要与失败列表，走一次性 ticket + 审计。
- 对话入口：「运行代码：<代码>」路由 code.run、「跑测试 tests/test_x.py」路由 test.run；`py tools\agent_chat.py --enable-code-sandbox` 显式开启会话级 code.run/tests.run（handler 仍需 env/config 开启）。仪表盘平台状态新增代码沙箱卡（默认未启用）。

## 自我改进循环（2026-12-25，零成本、智能体主线）
- `agent_improvement.ImprovementEngine/ImprovementStore`：复合任务/目标/技能每次运行结束自动生成复盘（成功因素/失败原因/改进建议，规则版 Mock 分析：预算/验收/审计/安全门拦截/超时等失败模式映射建议），落 `data/agent_state.sqlite3` 的 `task_reviews` 表，并以高重要性（成功 0.85/失败 0.9，标签 review）沉淀长期记忆。接线：CompositeAgentService、GoalRunner、SkillRunner 均可选注入 improvement，对话服务与 goals CLI 默认开启；结果对象带 `review_id`。
- 策略调整：规划前按工具分类查历史复盘失败率，同类任务 ≥2 次且失败率 ≥50% 时 MockPlanner 增加审计员验证节点（verify，产出非空+审计记录齐全）并允许 execute 重试（失败率 ≥75% 且 ≥4 次时 2 次，否则 1 次）。调整只收紧（加验证/重试），绝不放宽审批或能力边界；复盘建议永不构成授权。
- 技能成功率统计：评估聚合 agent_tasks 中 `skill:*` 运行，运行 ≥2 次且成功率 <60% 标记「待优化」。
- 评估报告：`agent_improvement.collect_evaluation` 聚合任务成功率、审计通过率（任务+目标 verdict）、目标平均步数、技能表现、记忆利用率（被召回条数/总条数与总召回次数）、复盘数与最近复盘；缺失/损坏数据源降级不崩溃。CLI `py tools\evaluate.py [--json|--reviews]`（UTF-8 stdio）；对话命令 `/evaluate`、`/reviews`；仪表盘新增「自我改进评估 EVALUATION」区与任务成功率 KPI 卡。

## 多模态与文档处理（2026-12-25，零成本、智能体主线）
- `document_tools` + 工具 `doc.parse`/`data.analyze`（能力 `project.read`，只读 allowlist）：doc.parse 结构化解析 Markdown（标题大纲/代码块/链接/表格数/首段）、CSV（行列/类型/唯一值/数值统计）、JSON（根类型/深度/节点与类型计数/形状摘要）、日志（级别计数/错误聚合/时间范围），限定项目目录、512KB 上限、隐藏/forbidden/符号链接/越界拒绝；data.analyze 对 CSV 数值列做均值/中位数/标准差/极值、线性趋势（方向/斜率/涨跌幅）与异常检测（zscore>3 或 IQR 离群，映射回数据行），纯标准库。走一次性 ticket + 审计，静态注册表与离线 worker 入口各加一行；技能/调度只读 allowlist 自动包含。
- 报告生成 `document_tools.build_platform_report/submit_report`：汇总能力评估、最近任务、自主目标与策略回测（模拟）为 Markdown（60KB 截断），写入一律走写审批门——始终允许范围内（项目内文本 ≤64KB、非 config/）自动批准执行，范围外保持 pending 等人工审批，绝不绕过。CLI `py tools\documents.py parse <path>|analyze <csv> [--column 列]|report [--output data/reports/platform_report.md]`（UTF-8 stdio）。
- 对话路由：「解析 <path>」→ doc.parse、「分析 <csv> 的 <列> 列」→ data.analyze、「生成报告」→ 审批门报告生成（显式意图优先于写意图拦截，但落盘仍经审批门）。仪表盘新增「文档与报告 DOCUMENTS」区（data/reports/ 报告清单，缺失降级）。

## 可观测性与健康监控（2026-12-25，零成本、智能体主线）
- `observability.collect_health` + CLI `py tools\health.py [--json]`：各组件自检（磁盘空间、配置有效性 agents/write_policy/web_fetch/code_sandbox、data/*.sqlite3 integrity_check、三条审计哈希链校验、记忆/知识库条数、未确认告警）输出健康分（100 起扣 warn -5/fail -20，healthy/degraded/critical）与问题清单；问题自动入告警中心（去重合并计数）。对话命令 `/health` 同口径。
- 审计哈希链：`tool_audit`/`coordination_audit`/`write_audit` 每行带 `chain_seq`/`prev_hash`/`row_hash`（sha256(prev+seq+不可变字段规范 JSON)；tool_audit 完成时更新的 status/finished_at/output_chars 不纳入哈希），写入点在各自写事务内计算；历史行首次打开时按 rowid 回填建链（回填前篡改不可追溯，此后可验）。校验发现篡改/删除/插入/重排：`py tools\health.py verify-chains`。
- 告警中心 `observability.AlertStore`（`data/agent_state.sqlite3` 的 `platform_alerts`，与 scheduler_alerts 合并展示）：来源 health/goals/chat/scheduler，级别 info/warning/critical，同 dedupe_key 未确认合并计数；目标失败/预算超限/验收失败、对话任务失败、健康问题自动生成。查看/确认：`py tools\health.py alerts|ack <id>`、对话 `/alerts [ack <id>]`；仪表盘新增「健康与告警 HEALTH & ALERTS」区与健康分 KPI 卡。

## 备份恢复与数据管理（2026-12-25，零成本、智能体主线）
- `data_backup.create_backup` + CLI `py tools\backup.py create [--keep 7]`：一键把 data/ 关键库（`*.sqlite3` 经 SQLite backup API 一致性快照并 integrity_check、`tasks.json`、`paper_trading/*.json`）+ `config/*.json` + `skills/*.json` 打包 zip 到 `data/backups/xg-backup-<时间戳>-<随机>.zip`，包内 `manifest.json` 逐文件记 sha256/大小/类型，保留最近 N 份自动轮转。密钥类硬排除：`.env*`、`*secret*`、`*token*`、`*credential*`、`*.key/*.pem`、隐藏文件、符号链接、锁与 WAL/SHM/journal 侧车绝不入包。各组件分别一致、非跨库原子事务（与 runtime_backup 同口径）。
- 校验与恢复演练：`py tools\backup.py verify <zip>` 校验清单哈希/大小/清单外文件/密钥路径；`drill <zip> [--to 目录]` 解压到全新空目录，逐库 integrity_check + 三条审计哈希链校验 + config/skills JSON 解析，绝不触碰现网。真实恢复 `restore <zip> --force` 须显式 --force（无则拒绝退出码 2），恢复前先自动备份当前数据（pre-restore 备份可回滚），校验全过才逐文件原子覆盖（覆盖式，备份外现网文件不删，SQLite 侧车先清）；恢复前应停平台进程避免运行中换库。对话命令 `/backup [create]` 查看/一键备份；仪表盘新增「备份与恢复 BACKUP」区与备份 KPI 卡。
- 数据清理 `py tools\backup.py cleanup [--apply]`（dry-run 默认，只出计划零改动）：过期长期记忆删除（expires_at 已过）、已确认旧告警删除（默认 90 天）、`data/` 下过期临时文件（*.tmp/*.temp/*.bak/*~ 默认 7 天）与孤儿 SQLite 侧车清理；旧审计（默认 180 天）只导出归档 JSONL 到 `data/archive/audit-archive-<时间>.jsonl`（带 sha256）不删行——删除会断审计哈希链、毁防篡改证据。保留天数可调 `--audit-days/--alert-days/--temp-days`。

## 智能体人格与对话体验（2026-12-25，零成本、智能体主线）
- `conversation.ConversationStore/Context`：多轮对话上下文（上一个文件/目录/关键词/任务/状态、待澄清问题、轮次）持久化到 `data/agent_state.sqlite3` 的 `chat_sessions/chat_turns`（每会话保留最近 500 轮），同 `session_id` 跨进程恢复；CLI `py tools\agent_chat.py --session <id>`（默认 default，一次性调用之间也能接上下文），对话命令 `/context` 查看上下文、`/new` 清空开启新会话（任务历史与长期记忆保留）。指代消解：「读取刚才那个文件」「解析它」「查看那个目录」「上一个任务结果怎么样」「再来一次」（复合指令整条重跑）；无上下文时反问澄清，不乱猜。顺带修复中文紧贴路径（读取docs/…）时路径正则截断的问题。
- 意图理解增强（规则/Mock，只改理解层）：缺参数澄清——「读取文件」「搜索」「跑测试」「分析数据」「抓取网页」「帮我看看」等先反问具体文件/关键词/测试/链接，回答后拼回完整指令执行，未补充前零执行；复合指令拆分——「先…再…」「…然后…」「…；…」拆为有序子指令逐个经复合服务执行（上限 5 步，澄清/失败即停，澄清回答后自动续跑剩余步骤）；否定/取消——「算了/不用了」取消待澄清、「不要生成报告」不执行被否定动作、「不要生成报告，查看 git 状态」只执行正向部分。非 chat 来源（目标步进）绕过理解层直达执行保持确定性；写意图拦截、审批门、ticket/审计等安全门不变。
- 主动建议：任务完成后 `conversation.suggest_next_steps` 基于结果与平台状态生成最多 3 条下一步建议（待审批写请求→/approvals、未确认告警→/alerts、巡检后→读 README/巡检、读文件后→解析大纲、失败→/health 与 /reviews 等），`ChatReply.suggestions/clarification` 字段与 `--json` 输出同步，渲染区「下一步建议：」。建议仅提示、永不构成授权、不自动执行。

## 集成测试与压力测试（2026-12-25，零成本、智能体主线）
- `tests/test_integration_stress.py`（13 例，隔离临时数据，约 2-3 秒）：端到端用户旅程串联验证——对话只读任务→技能巡检→自主目标（审计验收）→报告经审批门落盘→备份创建/校验/恢复演练→健康检查+三条审计链+评估聚合；并发压力——协调审计链 8 线程×25 写无分叉无丢失（chain_seq 连续）、长期记忆 8×20 并发写入+召回、知识库同文档并发入库去重为一条、告警 dedupe 并发 occurrences 精确计数、6 个独立对话服务并发执行只读任务审计链完整；故障注入——数据库文件头损坏被健康检查检出且备份恢复演练数据完好、磁盘满（ENOSPC mock）备份不留残缺 zip/暂存目录且仪表盘原文件不被破坏、子进程目标运行中被杀后状态一致回收。
- 并发加固（压力测试发现的真实竞态）：`tool_gateway` 工具审计链插入改为 `BEGIN IMMEDIATE` 写事务串行化链尾读取+插入（此前仅实例内锁，跨实例/跨进程并发会产生重复 chain_seq/prev_hash 分叉），建表/加链列同样事务化，审计连接 timeout 30s；`knowledge_base.add` 去重检查+插入事务化（并发同文档不再撞 UNIQUE）；协调审计/告警写入连接 timeout 30s。
- 进程中断回收：`GoalStore.recover_interrupted(stale_after_seconds=3600)` + CLI `py tools\goals.py recover [--stale-seconds N]`——仅回收 updated_at 超阈值未更新的 running 目标（新鲜 running 一律不动，防误伤活跃 runner），标记 failed + `goal_interrupted_recovered` 审计事件 + 告警，结果未知绝不自动重放（与 Guardian UNKNOWN 口径一致），回收后可人工重跑。
- 性能基准 `benchmark.run_benchmarks` + CLI `py tools\benchmark.py [--quick|--json|--save|--no-task]`（UTF-8 stdio）：临时目录种子合成记忆/知识（不污染现网 data/），测量长期记忆召回、知识库检索、协调审计链写入、审计哈希链校验、健康检查聚合、对话任务执行（只读，含子进程启动开销）的 p50/p95/max/ops-per-sec，迭代数有硬上限；`--save` 原子保存 `data/benchmark.json`，仪表盘新增「性能基准 BENCHMARK」区（缺失/损坏降级）。

## 插件与扩展机制（2026-12-25，零成本、智能体主线）
- `plugins` + 清单 `plugins/*.json`（名称/标题/版本 MAJOR.MINOR.PATCH/描述/能力需求/工具定义）：加载严格校验、坏清单整体拒绝不静默跳过（64KB 上限、隐藏/符号链接拒绝、未知字段拒绝、插件名/工具 ID 跨插件查重）。能力白名单仅 `project.read`/`memory.read`/`task.summarize`/`text.process`，插件声明 write/trading/电脑操作/外部能力（project.write、paper.trade、okx.*、computer.*、web.read、code.run 等）一律拒绝；工具风险等级只能 `read_only`，simulated/write_approved/sandboxed 拒绝；工具 ID 禁止占用内置命名空间（project./okx./paper./web./code./test./doc./data./report.）防伪装。
- 处理器必须是平台内置受信注册表 `plugins.BUILTIN_PLUGIN_HANDLERS` 中的键，且清单的 input_schema/capability 必须与登记完全一致——清单不能声明任意模块/函数路径，插件扩展工具定义、不扩代码执行面；新增处理器须经代码审查进仓库并登记静态注册表与离线 worker 入口。网关/闭环注册前二次校验（只读+白名单+非内置命名空间+静态注册表），伪造注册直接拒绝构造。
- 默认禁用：启用状态持久化 `data/plugin_state.json`（原子写；缺失=全部禁用，损坏 fail-closed 全部不启用），`py tools\plugins.py list|show <名称>|enable <名称>|disable <名称>`（UTF-8 stdio，未知插件退出码 2）。只有启用插件的工具才注册进 ToolGateway/只读闭环 allowlist，禁用时调用直接 blocked 不发票据；启用后执行仍走同一一次性票据+审计哈希链+隔离子进程，会话级权限仅授予已启用插件声明的白名单能力（engineering 配置登记 `text.process`，agent 仍默认禁用）。对话命令 `/plugins` 查看，`tools/platform_status.py` 显示插件启用情况，仪表盘新增「插件扩展 PLUGINS」区与插件 KPI 卡（清单损坏降级）。备份范围新增 `plugins/*.json` 与 `data/plugin_state.json`。
- 示例插件 `plugins/text_tools.json`（文本处理 v1.0.0，能力 `text.process`）：工具 `text.word_count`（字符/汉字/英文词/行/句计数）与 `text.keywords`（英文词频+中文 bigram 关键词，limit 1..20），处理器 `plugin_text_tools` 纯计算只读、不访问文件与网络。启用后对话可用：「字数统计：<文本>」「提取关键词：<文本>」。

## 本地 Web 控制台（2026-12-25，零成本、智能体主线）
- `local_console.LocalConsoleServer` + CLI `py tools\console.py [--port N]`（UTF-8 stdio）：独立本地控制台，**不是**生产 Guardian Listener，默认不自启、手动运行、Ctrl+C 即停，不安装 SCM。仅绑定 `127.0.0.1`（构造硬校验，拒绝 0.0.0.0/局域网），随机端口（默认）或指定端口；启动随机生成 token 并打印带 token 地址一次，API 请求须带 `X-XG-Token` 头（或 Bearer），无/错 token 一律 401 且不返回平台数据；Host 头限 127.0.0.1/localhost 防 DNS rebinding。
- 页面科技感指挥舱风格（与仪表盘同色系，内联 CSS/JS 无外部资源，CSP/no-store/nosniff 头）：KPI（健康分/未确认告警/待审批/任务成功率/记忆/目标/技能/插件）+ 健康检查、告警、待审批、最近任务、自主目标、长期记忆、技能、插件区，数据来自现有聚合函数（`collect_health/collect_alerts/collect_evaluation/pending_approvals/load_skills/collect_plugins`，逐项降级），30 秒自动刷新；token 存 sessionStorage 并从地址栏抹除。
- 受控操作不绕安全门：对话 `POST /api/chat` 走 `AgentChatService`（写意图拦截、ticket/审计、审批门不变，串行化执行）；告警确认走 `AlertStore.acknowledge`；审批查看 `GET /api/approvals`（含 diff 预览与策略），批准/拒绝 `POST /api/approvals/decide` 走 `WriteApprovalGate.decide`（与 CLI 同口径，批准仅作决定、执行仍由智能体工具一次性完成），须 token + 二次确认（页面确认框 + 服务端验 `confirm:true`，缺失 400、重复决定 409）。
- CSRF 防护：写接口除 token 外须带自定义头 `X-XG-Console: 1`，Origin 存在时须同源；请求体上限 64KB（超限 413）且须 JSON 对象；只读/写接口审计分离落 `data/console_audit.sqlite3` 的 `console_audit` 表（kind=read/write/auth_rejected），哈希链纳入 `AUDIT_CHAINS` 第四条统一校验（健康检查中控制台未运行不扣分）；审计不记 token，对话正文只记长度与 sha256 前缀。

## 任务队列与异步执行（2026-12-25，零成本、智能体主线）
- `task_queue.TaskQueue`：任务入队持久化到 `data/agent_state.sqlite3` 的 `task_queue` 表（标题/任务文本/优先级 -100..100 越大越先/来源/幂等键），状态机 queued→running→done/failed、queued→cancelled；同优先级 FIFO，queued 上限 500，任务文本上限 4000 字符，同幂等键的 queued/running 不重复入队。结果（result_status/摘要/产出截断 8000 字符/audit_id/审计 verdict/尝试次数）落库可查。仅 queued 可取消，running/终态取消拒绝，不伪造结果。
- Worker 单步消费不常驻：`tick(runner)` 以 `BEGIN IMMEDIATE` 写事务原子认领优先级最高的一个 queued 任务（并发 tick/多进程不重复执行），完成回写带 claimed_by 围栏不覆盖他人状态；runner 异常与非 completed 结果记 failed 并自动进告警中心（source=queue，去重合并）。worker 崩溃遗留 stale running 由 `recover_stale`（默认 3600s，新鲜 running 不动）标记 failed+告警，结果未知绝不自动重放。
- 执行走对话服务既有安全门：`AgentChatService.run_queued_task/tick_queue` 以 source=queue 进入执行层（写意图拦截、ticket/审计、审批门不变，队列不构成授权）；调度整合 `tick_all` 与 `py tools\agent_scheduler.py tick --once` 同一格执行到期定时任务后再单步消费一个队列任务。挂 Windows 计划任务/cron 周期 tick 即可异步排队干活，平台自身不常驻、不启动 Listener/SCM。
- 入口：对话命令 `/queue`（查看）· `/queue submit <任务>` · `/queue tick` · `/queue cancel <id>` · `/queue status <id>`；CLI `py tools\queue.py submit <任务> [--priority N] [--title ..] | list [--status ..] [--json] | status <id> [--json] | cancel <id> | tick [--once] | recover [--stale-seconds N]`（UTF-8 stdio，未知 id/拒绝退出码 1，tick 失败退出码 1）。仪表盘新增「任务队列 QUEUE」区（各状态计数+最近任务表，只读聚合缺失/损坏降级）与排队 KPI 卡。

## 事件驱动与自动化规则（2026-12-25，零成本、智能体主线）
- `automation_rules.RuleEngine`：IFTTT 式「当 <事件> 则 <动作>」规则持久化到 `data/agent_state.sqlite3` 的 `automation_rules`/`rule_executions`。**默认无规则、零自动执行**；只有显式添加并启用的规则才在 tick 时评估。tick 单步不常驻、不联网、不启动 Listener/SCM，可挂 Windows 计划任务/cron 周期跑 `py tools\rules.py tick`，或对话 `/rules tick`；调度整合 `tick_all` 与 `py tools\agent_scheduler.py tick --once` 先评估规则、再跑定时任务、再单步消费队列（规则入队的任务同一格可被消费）。
- 事件源白名单：`alert_raised`（未确认告警，可按 severity/source/category 过滤；source=rules 自产告警不触发防自循环）、`task_failed`（队列/对话任务失败；规则自己入队的任务失败不触发）、`health_below`（健康分低于 threshold，默认 90）、`schedule`（interval_seconds 间隔 ≥300 或 daily_at 每日 HH:MM）、`queue_idle`（无 queued/running）。同事件键水位（last_event_key）不重复触发，告警 occurrences 增加/健康分变化/新失败任务视为新事件。
- 动作白名单只读/受控，绝不绕安全门：`enqueue_task`（入队任务，执行仍走对话路由/写意图拦截/ticket/审计，规则不构成授权；入队文本另筛写/交易/命令意图）、`generate_report`（报告落盘走写审批门，始终允许范围外 pending 等人工批准，路径限 data/reports/*.md）、`create_backup`（一键备份，密钥硬排除+轮转）、`notify_alert`（告警中心通知，severity 限 info/warning 不伪造 critical）。shell/写文件/交易/恢复/批准审批等越权动作添加时拒绝，tick 执行前对库中规则再校验（篡改成越权动作记 rejected_invalid 不执行）。
- 防风暴：每规则冷却 cooldown_seconds（默认 3600、下限 60）+ 每日触发上限 daily_limit（默认 10、上限 100）+ 单次 tick 全局执行上限 20；限流跳过不更新水位，冷却/次日后同事件仍可触发；执行/失败/限流跳过/篡改拒绝均落 rule_executions 可审计（同事件同限流原因只记一次防刷屏）。
- 入口：CLI `py tools\rules.py list|add --name .. --event .. --action .. [--severity/--threshold/--interval/--daily-at/--payload/--message/--keep/--cooldown/--daily-limit/--disabled]|enable|disable|remove <id或名称>|tick [--json]`（UTF-8 stdio，拒绝退出码 2，tick 有失败退出码 1；条件/参数也可 --condition/--params 传 JSON）；对话命令 `/rules [tick|enable <id>|disable <id>]`；仪表盘新增「自动化规则 RULES」区（规则表+最近执行，只读聚合缺失/损坏降级）与启用/总数 KPI 卡。示例：`py tools\rules.py add --name 每日备份 --event schedule --daily-at 03:00 --action create_backup`、`add --name 告警巡检 --event alert_raised --severity critical --action enqueue_task --payload 查看项目结构`。

## 安全加固审计 R1（2026-12-25，零成本、智能体主线）
- 全面审计报告 `docs/SECURITY_AUDIT_R1.md`：三路审计（工具/审批、插件/规则/控制台/技能/调度、输入解析注入面），发现分级 FAIL（已修复）/风险（残余）/PASS。
- 关键修复：始终允许范围收紧（拒 .py 与 src/tools/tests/skills/plugins/config 前缀、data 仅 reports/*.md、大小写不敏感）；tool↔handler 绑定防危险 handler 伪装只读；approval_db 规范路径+内容哈希校验；paper reduce_only 按持仓判定；调度 tick 复验 DB 定义+单 tick 上限；规则入队拒绝报告/代码/抓取路由；技能占位符放大上限；深层 JSON 转领域错误；仪表盘存储型 XSS 封堵+CSP；submit_report 先校验后建目录；provider 有界读/类型校验/repr 不漏密钥；备份别名/链接/zip bomb 防护；类密钥文件拒读；沙箱间接属性访问封堵；web/OKX 禁代理、OKX 不跟随重定向。
- 模糊测试 `tests/test_fuzz_inputs.py`（种子固定）：路由/清单/规则/会话状态/文档解析随机畸形输入只允许领域错误或降级，不崩溃。回归 `tests/test_security_audit_{a,b,c}.py` 共 76 例。
- 残余风险（备份无签名、写执行 TOCTOU、控制台 token 传递、目标预算每轮重置等）见审计报告第二节，接真实模型/开启沙箱/web/实盘复用前须处理对应项。

## 真实模型接入准备（2026-12-26，零成本、智能体主线）
- 多 provider 配置 `config/model_providers.json` + `model_routing.load_model_config`：Meta（api.meta.ai / muse-spark-1.3 / `MODEL_API_KEY`，价格按 2026-12-25 记录的标准价 1.25/4.25 USD 每百万 token，启用前须复核）、OpenAI（api.openai.com / `OPENAI_API_KEY`，价格未配置=null）、本地 Ollama 兼容端点（仅 `http://127.0.0.1:<port>/v1` 回环，拒绝局域网/公网、无 key、零价）。远程端点只允许既有 allowlist；未知字段/重复 id/坏能力/坏预算一律拒绝加载。**transport 配置层硬禁用**：配置里任何 `transport_enabled: true` 加载即拒绝，开启真实传输需 Cameron 单独批准并改代码；key 只引用环境变量名，状态仅报存在性。
- 模型路由 `model_routing.ModelRouter`：按任务类型路由（planning=meta→openai→ollama、review/code=meta→openai、summary=ollama→meta、chat/default=meta→ollama），可按能力过滤，未知任务类型落 default，无可用 provider 抛 NoRouteError。故障切换：候选逐个尝试（max_attempts 上限），provider 故障/未启用/超时自动切下一个，连续失败达阈值熔断冷却（默认 3 次/300 秒）；默认 caller 直接拒绝（transport 硬禁用，绝不发真实请求），Mock caller 注入验证切换链。
- 成本预估：`estimate_tokens` 保守估算（CJK 约 1 token/字、其余约 3 字符/token + 结构开销），`estimate_cost` 按 provider 价格算预估 USD，输入/输出超 provider 上限拒绝，**价格未配置的付费 provider 直接拒绝（不猜价）**；`check_budget` 调用前查单次/日/月预算（默认 0.50/5/50 USD），任一超限拒绝不发请求。路由调用每候选先过成本+预算门，超限/价格未知跳过并记录原因。
- Prompt 工程 `prompt_engineering`：总经理/审计员系统提示模板（角色隔离与铁律：输出永不构成授权、审计员只读给 PASS/FAIL/NOT TESTED、不确定明说、零成本优先）；`assemble_context` 组装任务+验收标准+长期记忆召回+知识库命中（带引用），总长预算截断（系统提示与任务永不截断、超限报错，参考数据逐条装入），记忆/知识视为不可信数据定界包裹并中和伪造定界符防提示注入。
- 结构化输出校验：JSON schema 子集（type/required/properties/additionalProperties/enum/items/minItems/minLength），预置 `PLAN_SCHEMA`/`AUDIT_VERDICT_SCHEMA`；`parse_structured_output` 有界修复（剥代码围栏、截取 JSON 对象、去尾逗号）后校验，`call_with_repair` 校验失败把错误回喂重试（硬上限），最终失败抛错绝不返回未校验数据。
- CLI `py tools\model.py status|estimate|route-test [--json]`（UTF-8 stdio）：status 看 provider/路由/预算/key 存在性；estimate `--task-type/--text|--input-tokens/--max-output-tokens/--spent-today/--spent-month` 做预算检查（超限退出码 2）；route-test `--fail <provider>` 注入 Mock 故障验证切换（不发真实请求）。健康检查配置有效性新增 model_providers.json 解析校验。

## 用户手册与新手引导（2026-12-26，零成本、智能体主线）
- `docs/USER_MANUAL.md` 中文用户手册：快速开始、对话入口、本地 Web 控制台、仪表盘、技能、自主目标、任务队列、自动化规则、插件、健康/告警/评估、审批与始终允许、定时调度、备份恢复、知识库与文档、模型与交易现状、命令速查表、安全边界铁律、常见问题。命令与实际 CLI 逐项核对，测试校验手册引用工具真实存在防漂移。
- `tools/quickstart.py` 一键引导（UTF-8 stdio）：环境体检（Python 3.12+/源码/注册表/策略/技能/插件/手册/对话入口，必需项缺失退出码 1）+ 健康分与问题清单 + 演示一轮只读任务「查看项目结构」（走 AgentChatService 既有安全门，`--no-demo` 可跳过，环境不合格不跑演示）+ 分组命令速查；`--json` 机器可读，`--root/--data-dir` 可指定。离线零成本，不启动 Listener/SCM，不发网络请求，不读凭据值；演示会在 data/ 留任务历史与审计痕迹。
- README 重写为干净 UTF-8 中文（历史文件为乱码）：更新测试基线 1444/1444、快速开始、能力清单、安全边界、文档索引，保持标题结构。

## 仪表盘/控制台体验升级（2026-12-26，零成本、智能体主线）
- 历史指标快照 `metrics_history`：`metric_snapshots` 表落 `data/agent_state.sqlite3`（健康分/状态、任务成功率、审计通过率、任务/目标/记忆/告警计数），`py tools\health.py`、`py tools\evaluate.py` 与仪表盘生成时节流落表（默认 60 秒一条防刷屏，保留最近 2000 条）；只记聚合数字不记凭据/正文，数值有限性校验+钳制，采集失败不拖垮主流程，趋势只读聚合缺失/损坏降级。
- 仪表盘新增「指标趋势 TRENDS」区（健康分/任务成功率/审计通过率统一 0-100 轴 SVG 趋线，描线动画+末端光晕+图例，无数据降级提示）与「智能体拓扑 TOPOLOGY」区（总经理居中派单、专业智能体环绕、审计员顶部独立复核，边带派单/复核/送审/裁决标签与流动虚线，未启用节点半透明，附角色表）；KPI 纯数字滚动动画（终值精确）、卡片入场动画，全部尊重 `prefers-reduced-motion`，仍无外部资源+CSP。
- 本地控制台同步：`/api/overview` 新增 `trends`/`topology` 聚合（逐项降级），页面新增趋势/拓扑区块（前端 SVG 渲染、全转义、呼吸灯标题），token/CSRF/审计口径不变。

## 交易应用层深化：策略实验室与模拟回放（2026-12-26，零成本、模拟盘）
- `strategy_lab.run_grid_search` + CLI `py tools\strategy_lab.py grid --sample|--file <K线JSON> --family ma_cross|rsi_reversion|breakout [--grid-json ...] [--train-ratio 0.7]`：参数网格有界（单参数 ≤20 值、组合 ≤256、无效组合剔除），按时间顺序样本内/样本外分割；样本内段对样本外运行仅作指标预热（不交易、无未来数据回漏）。头条候选只按样本内评分排序，样本外最高仅标为探索结果并明确警告按样本外选参会把测试集变训练集；过拟合检测看收益/夏普衰减、回撤放大、样本外交易数与盈利候选占比/中位数。
- 策略评分卡 `strategy_lab.build_scorecard`：收益、最大回撤、年化夏普（按 K 线周期折算）、胜率、换手率、盈亏比、期望、手续费、敞口时间、平均持仓根数、风控拒绝与 0-100 透明组件分（收益/夏普/回撤/胜率/换手/样本量）；评分仅供模拟相对比较，不是实盘许可。
- 模拟盘逐根回放 `strategy_lab.PaperReplaySession/replay_strategy` + CLI `py tools\strategy_lab.py replay --sample|--file ... --strategy ... [--save]`：已有本地真实 K 线或合成 K 线逐根推进纸面账户，记录每根收盘、权益、现金、持仓方向/数量/均价、未实现/已实现盈亏、手续费、回撤、信号与成交；`--save` 落 `data/paper_replay.sqlite3` 的 `paper_replay_runs/paper_replay_points` 表。仪表盘新增「策略实验室与模拟回放 STRATEGY LAB」区（最近回放评分卡、权益曲线、最近持仓/权益点、连亏与模拟仓位建议，缺失/损坏降级）。
- 风控报告 `strategy_lab.build_risk_report` + CLI `py tools\strategy_lab.py risk --sample|--file ...`：最大回撤峰/谷/恢复点与谷底持仓、未实现/已实现盈亏、累计手续费归因，连亏段与最大单笔盈亏分析；仓位建议只允许按回撤/连亏/样本量降仓（永不放大），明确仅模拟、非投资建议、不可直接用于实盘。
- 安全边界不变：不接真实 OKX、不读凭据、不发真实交易请求、不启动 Listener/SCM；策略实验室模块无网络代码，纸面账户既有单笔/总名义、保证金、日亏熔断与 kill switch 继续生效。

## 手机端控制台（2026-12-26，零成本、智能体主线）
- 本地控制台首页按 Cameron 分享的手机端 UI 稿改造：深蓝科技感、X logo、「轩哥AI智能体平台 / 让AI为你工作，创造更大价值」、内联 SVG 机器人吉祥物 + 气泡问候（按本地时段早上好/下午好/晚上好，兄弟）+「开始任务」按钮、四宫格卡（智能对话→对话视图、任务管理→工作台队列区、智能体团队→工作台拓扑区、自动化控制→工作台规则区）、运行状态区、最近任务列表（已完成/执行中/排队中/失败标签）、底部导航（首页/工作台/发布任务+/消息/我的，消息与铃铛带未确认告警角标）。移动优先响应式（手机宽度适配、桌面居中限宽 560px），零外部资源。
- 数据全部真实聚合：`/api/overview` 新增 `home`（问候、今日完成任务、进行中任务=队列排队+执行+运行中目标、任务成功率、健康分/状态、未确认告警数）、`queue`（collect_queue）、`rules`（collect_rules），逐项降级不编造；工作台保留原总览（KPI/趋势/拓扑/健康/队列/规则/任务/目标/记忆/技能/插件），消息视图含告警确认与审批决定，我的视图含平台状态与安全边界。
- 安全口径完全不变：仅 127.0.0.1、token 鉴权、CSRF 自定义头+同源 Origin、请求体上限、二次确认审批、审计哈希链、CSP/no-store/nosniff、动态内容全转义；不启动 Listener/SCM，不发真实请求。

## 调度器真自动化准备（2026-12-26，零成本、智能体主线）
- 计划任务脚本生成 `scheduler_setup.write_scheduler_scripts` + CLI `py tools\scheduler_setup.py scripts [--interval-minutes 5]`：只把 `data/install_scheduler_task.ps1` 与 `data/uninstall_scheduler_task.ps1` 两个可审计文本脚本原子写入 data/（utf-8-sig、返回 sha256），**不执行、不直接安装**；Cameron 审阅后自己运行安装脚本才生效（当前用户 Interactive+Limited，不需要管理员），每 5 分钟运行 `py tools\agent_scheduler.py tick --once`（规则评估+到期定时巡检+一个队列任务，单步不常驻，MultipleInstances IgnoreNew、执行上限 10 分钟），不启动生产 Listener/SCM、不联网、不读凭据。卸载脚本注销同名任务 `XuanggeAIPlatformSchedulerTick`，不删平台数据。
- tick 心跳：`AgentScheduler.tick` 每格（含无到期任务）落 `data/agent_state.sqlite3` 的 `scheduler_heartbeats`（保留最近 500 条，失败也落 failed 心跳后原样抛出）；`collect_scheduler_health` 只读聚合上次 tick/下次预计（上次+5 分钟）/年龄/是否停滞，缺失损坏降级。从未 tick 视为自动调度未挂载（可选，不扣健康分、不告警）；曾经 tick 后停滞超阈值（默认 30 分钟）健康检查扣分，`py tools\scheduler_setup.py check-stale` 进告警中心（dedupe 带上次 tick 时刻，同一次停滞只报一次、合并计数）。
- 仪表盘新增「调度健康 SCHEDULER」区 + KPI 卡，本地控制台工作台同步区块（`/api/overview` 新增 `scheduler` 聚合），显示状态/上次 tick/下次预计/来源结果/心跳数，未挂载时给出生成脚本指引；token/CSRF/审计口径不变。
- 自动化规则新增事件 `scheduler_stale`（条件 `stale_after_seconds` 默认 1800、范围 300..604800）：调度停滞时可触发白名单动作（如 notify_alert/enqueue_task），从未 tick 不触发。注意规则评估本身靠 tick 驱动：计划任务完全停摆时需靠健康检查/仪表盘/手动 `check-stale` 发现。
- 默认巡检规则包 `py tools\scheduler_setup.py rule-pack`：显式命令才添加每日 03:00 备份（create_backup keep=7）、critical 告警自动巡检（alert_raised→enqueue 查看项目结构）、队列空闲报告（queue_idle→generate_report 走审批门）三条规则；幂等，同名已存在跳过绝不覆盖 Cameron 已调整的规则。

## 多智能体真协作深化（2026-12-26，零成本、智能体主线）
- 角色专长路由 `specialist_collaboration.SpecialistRouter`：任务按领域关键词/显式领域派给专长角色（engineering 研发工程 / quant_research 量化研究 / global_intelligence 全球情报 / computer_automation 电脑自动化 / business_operations 商业运营，general 由总经理接单）；能力必须在该角色注册表权限内，不符直接 blocked 且绝不换角色绕过；未启用角色只给 plan-only 规划不执行工具；审计员（policy）永不作执行器。CLI `py tools\collaboration.py roles|route <任务> [--domain quant] [--json]`，对话 `/roles` 看团队名册。
- 协作流水线模板（技能化）`pipelines/research_execute_audit.json`（严格校验：研究→执行→审计三段顺序固定、审计段必须审计员角色、未知字段拒绝；备份范围新增 pipelines/*.json）：研究段专长角色规划+角色记忆召回 → 执行段只读闭环（ticket/审计/成本门不变，工具执行需 project.read 能力、不足直接 blocked 不换角色）→ 审计段审计员独立复核验收标记；段间产出显式传递、每段验收检查、任一段不通过后续跳过。CLI `py tools\collaboration.py pipeline <任务> [--domain ..] [--path ..] [--marker ..]`，对话 `/collab <任务>`（写意图仍拦截走审批门）。
- 角色记忆隔离：`agent_memories` 新增 `namespace` 列（旧库自动迁移、历史记忆归共享区 shared）；各角色独立记忆区（engineering/quant_research/…）+ 全员共享区，指定角色召回只看本角色区+共享区、私有经验互不串入，`include_shared=False` 只看本区；复合任务/复盘沉淀进执行角色区（不指定命名空间保持旧口径）。CLI `py tools\collaboration.py memory [--namespace engineering]` 看各区统计。
- 安全边界不变：不启动 Listener/SCM、不发真实请求、未启用角色不执行、写/交易能力永不因路由获得、模型/规划输出永不构成授权。

## 知识库智能化：本地语义检索（2026-12-26，零成本、智能体主线）
- `semantic_search` 纯标准库 TF-IDF + 字符 n-gram 向量（英文词+字符三元组、中文单字/双字/三字组），L2 归一化余弦排序，语料/特征有界、坏输入降级不崩溃、不联网；无语义命中自动降级既有 FTS5/LIKE 关键词检索。
- 知识入库自动摘要与标签：`KnowledgeBase.add` 未给 summary 时规则抽取式摘要（句子按关键词覆盖+位置打分），自动提取关键词标签落 `tags_json` 列（旧库自动迁移）；`semantic_search` 语义检索（标题/标签加权）、`related(doc_id)` 相关文档推荐、`get(doc_id)` 查摘要/标签。
- 长期记忆语义召回 `AgentMemoryStore.semantic_recall`：相似度+重要性微加权，命名空间隔离与关键词 recall 同口径（私有经验不串入），过期不召回、坏行跳过、无命中降级关键词。
- 混合召回 `semantic_search.hybrid_search`：知识库+长期记忆统一排序，每条带 `[n]（知识库/长期记忆）标题 — 来源` 引用与相似度/标签，单来源损坏只降级该来源。对话「根据知识库…」与 `/knowledge` 升级为语义混合召回；CLI `py tools\knowledge.py search <词> --semantic`、`related <doc_id>`，add-file 回显自动标签/摘要。
- 安全边界不变：不启动 Listener/SCM、不发真实请求、检索只读本地数据、记忆隔离不放宽。

## 安全审计 R2（2026-12-26，零成本）
- 三路独立只读审计（手机控制台/调度挂载、协作流水线/语义检索、R1 残留风险逐项），报告 `docs/SECURITY_AUDIT_R2.md`，回归 `tests/test_security_audit_r2.py` 16 例。
- 高/中危修复：控制台审批展示 diff 并把决定绑定 content_sha256（盲批封堵）、diff 头尾展示；心跳伪造行不再掩盖停滞；语义索引语料/词表硬上限防 DoS；流水线审计 PASS 后才沉淀经验；audit_review 验 capability、审计员 policy 硬绑定；hybrid 默认只召回共享区；坏 tags 行不崩溃；KB 来源/未来时间注入拒绝、去重不覆盖摘要；pipelines/ 进自动批准硬下限。
- 控制台限速 30 失败/分钟+并发 32、query token 仅首页、请求走私面封堵、allow_reuse_address=False；计划任务绝对解释器路径防 PATH 劫持、脚本 O_EXCL 唯一 tmp 防链接覆盖。
- R1 残留推进：写执行两段终态、网关 mode 校验+拒绝审计、目标原子认领+NaN 成本防护、备份恢复预览清单+确认码、JSON 密钥值排除+明文警告、技能未知字段拒绝。备份签名/加密、技能启用门默认值、目标终身预算语义待 Cameron 决策。

## 数据可视化深化（2026-12-26，零成本）
- 新增 `visualization.collect_visualization` 只读聚合（仪表盘与控制台共用）：近 14 天按日完成量（完成/失败/其他堆叠）、全部历史任务成功率、工具调用分布（tool_audit 优先、agent_tasks 兜底，Top 8 + 其他）、近 7 天 × 24 小时活动热力（任务+工具调用）、记忆增长曲线（窗口前基线+每日新增累计）、首页迷你趋势数据。逐源降级：库缺失/损坏对应图表为空不编造；计数 Python 侧钳制、标签渲染层转义防存储型 XSS。
- 仪表盘新增「数据图表 CHARTS」区（柱状/环形/横向条/热力/面积曲线，纯内联 SVG/CSS、零外部资源、CSP 不变）；控制台工作台同步图表卡，手机端首页运行状态下加近 14 天每日完成 sparkline。安全口径不变：控制台 token/CSRF/审计不变，不启动 Listener/SCM、不发真实请求。

## 技能库扩充+本地技能市场雏形（2026-12-26，零成本）
- 新增五个内置技能（只读工具组合+验收标准）：`log_troubleshooting` 日志排查、`config_audit` 配置审计、`data_quality_check` 数据质量检查、`weekly_report` 周报生成、`dependency_health_check` 依赖健康检查；连同原有巡检/代码审查/文档摘要共八个。技能定义新增可选元数据 `category`/`version`（MAJOR.MINOR.PATCH）/`rating`（0..5），严格校验，未知字段仍拒绝。
- 技能目录 `skills/catalog.json`（保留名，不作技能包加载）：索引八个内置技能的分类/版本/评分/描述/触发词，`load_catalog` 与已装技能严格交叉校验（漏登/过期条目/元数据漂移直接报错）；`search_catalog` 按名称/标题/分类/描述/触发词检索。CLI `py tools\skills.py catalog|search <词>`。
- 本地安装 `py tools\skills.py install-local <包.json>`：源文件拒符号链接/超大，`parse_skill` 全校验（能力白名单/只读工具/验收必填不变，写/交易越权拒绝不入库），同名拒绝覆盖，入库后自动维护 catalog 索引（新技能登记为非内置），失败回滚。
- 技能启用门（解决 R2 B-05 残留）：状态持久化 `data/skill_state.json`（installed/enabled/disabled，损坏 fail-closed 全禁用，备份范围新增该文件）；内置技能默认启用，install-local 新装默认禁用，`py tools\skills.py enable|disable <名称>` 显式切换；未启用技能对话触发被拦截（blocked_not_enabled+启用提示）、CLI run 拒绝（退出码 2）。仪表盘/控制台技能区显示分类/版本/评分/启用状态。
- 安全边界不变：不启动 Listener/SCM、不发真实请求、技能永不获得写/交易能力、执行仍走 ticket+审计+成本门。
- Windows 实测修复：`weekly_report` 第 1 步原用 `*.md` 递归搜 `docs/`，真实项目含 `docs/audit_inputs/` 时命中超 `search_files` 200 条上限整步失败；模式收窄为 `*PROGRESS*.md`（进度文档），上限不放宽。新增回归测试断言内置技能默认 search 模式命中远离上限（<150），防再次变宽。

## 自然语言理解深化（2026-12-26，零成本、智能体主线）
- 新增 `nlu` 规则理解层（全离线）：口语/同义词归一（帮我瞅瞅/查查/搞个报告/咋样/大饼行情等映射规范意图词，写意图同义词删掉/改改/写进去同样归一到写词、拦截面只增不减）；错别字容忍（常见错别字显式映射 + 意图关键词有界编辑距离模糊纠正，含相邻转置）；引号内搜索词、文件路径、URL、代码/插件载荷是字面量受保护、绝不改写。`route_task` 先归一再路由，`RoutedTask.normalized_goal/nlu_notes` 透明记录理解过程，技能/知识匹配走归一文本。
- 实体抽取 `nlu.extract_entities`：时间（明天/后天/下周一/3天后/2小时后/下午3点半/每天9点/每2小时，中文数字可解析，今天已过时刻顺延明天、无时刻的「每天」不猜）、数量（最近5条）、优先级（紧急80/重要50/不急-50）、显式排队意图；引号内字面量不抽实体（搜索「明天」不排期）。
- 实体接入队列/调度：一次性未来任务/显式排队进任务队列（`task_queue` 新增 `available_at` 延迟可用列、旧库自动迁移、认领时 Python 侧解析时刻比较、未到点/坏值不提前执行 + 优先级排序）；每日/间隔周期只支持单个只读工具巡检进调度器，技能/报告等复合动作明确拒绝不立即执行；写意图/未启用领域带时间也走原拦截、绝不排期绕过。数量实体支持「查看最近5条任务」。`/queue submit` 同样解析优先级/时间。
- 多意图复合拆分深化：`conversation.split_compound_detailed` 支持还有/另外/同时/顺便/以及/和/、枚举/编号列表/完了再/之后，弱连接词两侧都须像任务才拆（「搜索包含 A 和 B 的文件」不误拆、「再来一次」不误拆）；依赖上一步的子指令（根据刚才的结果…）标记 `depends_on_previous`，顺序严格按原文、上一步未成功则跳过不伪造。口语模糊指令（搞一下/帮我瞅瞅/查查）缺参数时澄清反问。
- 安全边界不变：不启动 Listener/SCM、不发真实请求、归一/实体永不构成授权、排期任务执行仍走写意图拦截/ticket/审计/审批门。

## 性能与可靠性 R1（2026-12-26，零成本）
- 定位已知 flaky `test_guardian_ledger` 多进程容量竞态根因：`GuardianLedger.__init__` 初始化原在 autocommit 下逐条 DDL，每次打开无条件 DROP+CREATE TRIGGER，多进程同时打开报 `trigger already exists`（复现 17/30 轮异常，容量从未超限）；属产品 bug。修复为整个初始化/迁移单个 `BEGIN IMMEDIATE` 事务（并发打开串行化、失败整事务回滚），复现 0/30，账本重开 27.5ms→11.7ms。测试加 Barrier 同步起跑、先排空队列再 join，断言不放宽。报告 `docs/PERFORMANCE_R1.md`。
- 全量耗时分析（Linux 1570 例 408s，节流环境）：慢例以 CLI 子进程启动+导入为主，保留真实入口覆盖不删减；优化热路径——`route_task` 双重 NLU 归一改单次、模糊纠正改等价快速判定（旧算法 oracle 对拍），route_task 平均 3.35ms→1.00ms。
- 新增 `tests/test_performance_reliability.py` 7 例：并发打开账本（新库首开/既有库重开）、模糊纠正等价对拍、route_task 单次归一、6 线程混合负载长稳计数精确、fd/线程/文件句柄泄漏检查（有界迭代、无墙钟断言）。
- 残留：其余 store 旧库迁移 ALTER TABLE 并发窗口、节流环境负载敏感超时，见报告 §4。安全边界不变：不启动 Listener/SCM、不发真实请求。

## 发布打包准备 v0.2.0（2026-12-26，零成本、里程碑）
- 版本号统一 0.2.0：`src/xg_platform/__init__.py` `__version__` 为唯一版本源，pyproject/README/控制台页脚（注入）/doctor/发布包清单同口径；README 基线更新为发布前 Windows 1577/1577。`CHANGELOG.md` 汇总 0.1.0-dev 以来历轮能力与已知未开启项；`docs/RELEASE_CHECKLIST.md` 发布前逐项清单（版本/测试/安全门/打包校验/备份回滚）。
- 一键自检 `doctor`（`src/xg_platform/doctor.py` + `tools/doctor.py [--json|--strict]`）：环境（Python/版本一致/必需文件）、配置（JSON+注册表/技能目录/模型路由语义，transport 改 true 被拒如实 fail）、数据（磁盘/SQLite integrity 只读/审计哈希链/健康分不入告警）、安全门（写策略范围、web.fetch/沙箱禁用态、凭据环境变量只报存在、插件启用、Listener/SCM 未启动）四类全检，非 ok 项带修复建议；严格只读（不建目录文件、SQLite mode=ro、不联网），空目录如实 fail 且零写入。
- 可移植包 `release_package`（`tools/export_package.py [verify <zip>]`）：白名单打包 src/tools/tests 的 .py、config/skills/plugins/pipelines 的 .json、docs 顶层 .md 与 README/CHANGELOG/pyproject/.gitignore 到 `data/releases/xuangge-ai-platform-0.2.0.zip`（输出目录强制在 data/ 内、原子写、旁置 .sha256）；data/ 运行数据、隐藏/符号链接、.env/私钥/证书/.local_token、含密钥值 JSON 一律排除并计数（密钥文件扩展名不在白名单也计数；credential_store.py/CREDENTIAL_STORE_DESIGN.md 等正常源码文档不误伤）；包内 `RELEASE_MANIFEST.json` 逐文件 sha256+大小+secrets/data_included=false，verify 独立校验哈希与排除口径、篡改/数据/密钥条目检出；不执行安装。
- 手册/quickstart 命令目录同步 doctor/export_package。安全边界不变：不启动 Listener/SCM、不发真实请求、真实模型/交易仍硬禁用待 Cameron 单独批准。

## 量化研究深化（2026-12-26，零成本、模拟 only）
- 新增 `quant_research` 模块（纯本地计算，无网络/凭据/OKX 导入、无实盘路径）：多周期重采样 `resample_candles`（1H→4H/1D 等整数倍周期，epoch 对齐分桶，不完整桶默认丢弃防未收盘重绘）与 `multi_timeframe`；多品种时间对齐 `align_candles`（共同时间戳内连接，缺口两边同丢）。
- 多品种组合回测 `run_portfolio_backtest`：等权 / 逆波动率风险平价权重，权重只用尾随窗口计算（无未来数据泄漏），定期调仓收手续费+滑点；波动率目标仓位 `volatility_target_weight` 缩放总敞口（余量留现金、永不加杠杆）、凯利上限 `kelly_fraction`（分数凯利封顶、负期望归零）限制单品种权重；组合回撤熔断 `drawdown_breaker_pct` 触发后清仓到现金并永久停机留痕（模拟）。
- 策略报告增强：月度收益表 `monthly_returns`、滚动夏普 `rolling_sharpe`、对数收益相关性矩阵 `correlation_matrix`，组合结果含各品种买入持有参考行；全部标注「模拟结果，非实盘、非投资建议」。
- CLI `py tools\quant_research.py resample|portfolio|sizing`（UTF-8）：`--sample` 合成 BTC+ETH 或 `--files` 本地已下载公开 K 线 JSON；手册/quickstart 命令目录已同步。安全边界不变：不连 OKX、不发真实请求、模拟未经实盘验证，实盘仍需 Cameron 单独批准+风险限额+熔断+永不提币。

## 智能体自主性深化：自规划+自检+经验复用（2026-12-26，零成本、智能体主线）
- 新增 `agent_autonomy` 模块（全离线规则/Mock）：`HierarchicalGoalPlanner` 把复杂目标拆子目标树——顶层顺序连接词分组串行依赖、组内枚举连接词拆并行叶子（省略动词自动继承，如「查看A和B」→查看B），叶子带依赖/复杂度权重，步数与成本预算按权重分配（总和不超目标预算，叶子多于步数预算明确标记不可行不截断），验收标准分派到相关叶子；计划校验查重复 id/深度/依赖环/预算超分配。
- 执行自检 `StepSelfChecker`：每步产出完整性（产出信息量/摘要/审计 id/验收标记）+ 一致性（与成功状态矛盾措辞、与上一步雷同）打分，低分按策略阶梯换策略重试（refine 细化表述 → alternate 换方式，默认最多 2 次、硬顶 3，照常扣步数/成本预算），仍不达标失败上报；失败/被安全门拦截步骤自检直接不通过且不给策略，永不洗白状态。
- 经验复用 `ExperienceTemplateStore`（`goal_plan_templates` 表，与目标同库）：目标完成且审计 PASS 后成功叶子路径沉淀为模板，历史已完成目标可幂等导入；新目标用本地 TF-IDF 语义检索相似成功路径（阈值 0.30），命中复用叶子序列、预算与验收按新目标重算；含写/交易意图叶子的模板拒绝复用回退自分解，经验永不构成授权。
- 接入：`GoalRunner(autonomy=True)` 开启（计划/自检/模板审计事件 `goal_plan`/`goal_self_check`/`goal_template_recorded`，结果带 plan_source/reused_from/template_id/self_check_scores）；CLI `py tools\goals.py run` 默认开启（`--no-autonomy` 关闭）、新增 `plan <goal_id>` 预览子目标树与 `templates` 模板列表。安全边界不变：不启动 Listener/SCM、不发真实请求、预算硬上限与审计验收不变、执行仍走写意图拦截/ticket/审批门。

## 控制台交互深化（2026-12-26，零成本、手机端）
- 对话视图：快捷指令按钮（巡检/健康/周报/状态，一点即发，走同一 `/api/chat` 安全门）；任务卡片化结果（问题/状态标签/审计 verdict 与审计 ID/下一步建议，保留最近 10 张，动态内容全转义）；产出打字机流式感（`typeInto` 分段呈现+光标，超长产出与 `prefers-reduced-motion` 时直接全文，防卡顿）；发送防重复（执行中忽略新发送）。
- 工作台：各区块标题折叠/展开（▾/▸）、全部展开/折叠、搜索过滤（标题+内容匹配，命中区块自动展开并报匹配数，清空恢复）；纯前端显隐，不改数据接口。
- 消息告警一键处理流：未确认/critical 计数摘要、「全部确认」「仅确认 critical」二次确认后逐条走既有 `/api/alerts/ack`（token+CSRF+审计不变），无可确认时按钮禁用。
- 外观：深色/浅色主题切换与标准/大字字体（「我的」页设置），偏好只存浏览器 localStorage（`xg-console-theme`/`xg-console-font`），不上传；浅色为 CSS 变量覆盖，零外部资源。
- 安全口径不变：仅 127.0.0.1、token 鉴权（401 不泄数据）、CSRF 自定义头+同源 Origin、审批二次确认+哈希、审计哈希链、CSP/no-store、动态内容全 `esc()` 转义、零外部资源。不启动 Listener/SCM、不发真实请求。

## 插件生态深化（2026-12-26）
- 新增 3 个内置插件（能力白名单不变，均为 `text.process`、默认禁用）：`format_tools` 数据格式转换（`format.convert` JSON/YAML/CSV 互转，YAML 为纯标准库子集解析/生成，锚点/标签/重复键拒绝）、`text_analysis` 文本分析增强（`text.sentiment` 本地词典+否定翻转、`text.summarize` 抽取式摘要，依赖 `text_tools>=1.0.0`）、`math_tools` 数学计算（`math.evaluate` AST 白名单安全求值绝不 eval、幂/量级有界，`math.statistics` 数值统计）。处理器登记进 `BUILTIN_PLUGIN_HANDLERS`、静态 worker 注册表与离线 worker 入口；对话路由新增「情感分析：/文本摘要：/数值统计：/计算：/格式转换 json转yaml：」。
- 插件目录与评分：清单新增可选 `category`/`rating`（0..5）/`dependencies`（名称+最低版本）；`plugins/catalog.json` 为保留名目录，与清单严格交叉校验（漏登/漂移报错），`tools/plugins.py catalog|search <词>` 检索。
- 依赖校验：加载时查存在性/最低版本/无环/自依赖；启用时依赖必须先启用，被已启用插件依赖者不能先禁用；状态被篡改时依赖未启用的插件不算启用。
- 沙箱资源配额：`PluginUsageStore` 记 `data/plugin_usage.json`（原子写、保留 31 天、只记聚合计数、损坏 fail-closed），单插件每日默认 200 次 / 100 万输出字符；闭环发票据前预检超限 `blocked_plugin_quota` 不执行，执行后记调用/输出/失败。`tools/plugins.py usage` 查看；仪表盘/控制台/`/plugins` 显示分类/评分/依赖/今日调用；备份范围新增 `data/plugin_usage.json`。

## 数据管道与 ETL（2026-12-26，零成本、本地）
- 新增 `data_pipeline` 模块：项目内 CSV/JSON（复用只读文档路径/符号链接/大小边界，行列有界）校验→清洗（空值 token 归一、空白修剪、类型推断 ≥80% 或 schema 强制 int/float/bool/date/string、必填缺失剔除、整行或按 key 去重）→转换（select/rename/sort 数值序/limit）。
- 数据质量评分：完整性 40% + 一致性 35%（类型错误权重 2，扣重复/参差行）+ 异常 25%（数值列 IQR 离群，计分放大 3 倍），0..100 与 A–E 等级；质量门默认 70（`min_quality` 可调），未过整批 `rejected_quality` 零写入。
- 加载：通过后可选落知识库（报告 Markdown 含质量表/列统计/20 行预览，来源 `pipeline:<路径>`）与报告落盘（限 `data/reports/*.md`，走 WriteApprovalGate 含限定始终允许，范围外 pending）。
- 定时模板 `data_pipeline_templates/install_data_pipeline_templates`：每日只读解析检查（schedule→enqueue_task→对话只读路由）+ 队列空闲提醒，显式安装、幂等不覆盖；自动 ETL 加载不走自动化，人工运行 CLI。CLI `py tools\data_pipeline.py quality|run|templates`（UTF-8，拒绝退出码 2）；手册/quickstart 已同步。不启动 Listener/SCM、不发真实请求。

## 全平台整合验收 v0.2 收官（2026-12-26，零成本）
- 新增 `acceptance` 模块 + `py tools\acceptance.py [--json|--in-place]`：模拟 Cameron 一天使用逐项 PASS/FAIL——文档一致性、晨间巡检（技能）、自然语言对话、安全门写意图拦截、技能目录、自主目标（自分解+自检）、任务队列、自动化规则、报告生成（审批门）、备份与恢复演练、健康与审计链、控制台聚合（不启动服务）、doctor 自检，共 13 项。默认隔离沙箱（拷贝真实 config/skills/plugins/pipelines 与版本文档、data 全新隔离）不污染真实 data/；`--in-place` 才在真实根运行并留下正常痕迹，验收规则用后即删。宿主磁盘余量单列报告不计入平台判定（沙箱临时目录环境差异），其余 fail 一律不过；单步失败如实记录并继续其余步骤，绝不洗成 PASS。退出码全 PASS=0、有 FAIL=1。
- 文档一致性校验 `check_docs`：手册覆盖的 24 个工具命令必须真实存在、手册引用的所有 `tools\*.py` 无漂移、pyproject/README 版本与 `__version__` 一致、CHANGELOG 更新到整合验收基线。README/CHANGELOG 基线更新为整合验收前 Windows 1657/1657；手册/quickstart 命令目录同步 acceptance。过期 TODO/FIXME 盘点：src/tools/docs 无残留。
- 清理残留：staging `data/` 生成物（tasks.json/memory.sqlite3/approvals.sqlite3 等测试痕迹）已清理，验收默认隔离不再产生此类残留。
- 安全边界不变：不启动 Listener/SCM、不发真实请求、不读凭据值、写走审批门；生产服务/真实模型/实盘仍须 Cameron 单独批准。

## v0.3 第一轮：Ollama 本地大模型接入准备（2026-12-26，零成本）
- 新增 `ollama_local` 模块：本地模型传输层仅回环硬校验 `http://127.0.0.1:11434/v1`（拒绝 localhost/::1/0.0.0.0/局域网/公网/其他端口/带凭据 URL），真实传输禁环境代理、拒重定向、响应字节/超时/输入字符/输出 token 与字符全部有界，畸形响应 fail-closed 不回显原文。OpenAI 兼容 `/chat/completions` 形态，usage 映射 input/output token。
- **默认禁用**：`transport_enabled=False` 时 generate/probe 不连接（回环也不连）；只有显式构造/CLI `--enable-local` 才连本机 Ollama。配置层 transport 硬禁用口径不变（config 改 true 仍被 model_routing 拒绝），远程付费模型仍须 Cameron 单独批准。
- 能力探测与降级：`OllamaLocalProvider.probe()` 未启用返回 reachable=None+降级 Mock；启用后 GET 回环 `/models` 判可达/模型是否已拉取（llama3.1 匹配 :latest 等标签），不可达/未拉取/列表畸形一律优雅降级 Mock 并如实报告原因。`ollama_status_report` 状态报告零 API 费用标注。
- 规划器可选接入：`LocalModelPlanner` 与 MockPlanner 同签名可注入 CompositeAgentService；模型只建议步骤/验收文本，经 PLAN_SCHEMA+数量/长度上限校验与有界修复重试后仅标注到既有 DAG（执行节点验收、汇总标题），DAG 结构/执行工具/能力/审计节点平台固定，模型输出永不构成授权、永不换工具；未启用/不可达/输出不合格自动回退 MockPlanner 并记录 `last_source/last_reason`。
- CLI `py tools\model.py ollama-status|ollama-plan [--enable-local] [--model 名] [--json]`（UTF-8）；手册同步。测试 Mock transport 全覆盖，绝不发真实请求；不启动 Listener/SCM。

## v0.3 第二轮：语音与多模态准备（2026-12-26，零成本、本地）
- 新增 `multimodal` 模块（只做理解与呈现准备，不接真实语音/OCR 服务）：语音指令解析 `parse_voice_command` 把外部 ASR 转写文本清洗唤醒词（轩哥/小轩）/语气词/常见同音误识（巡监→巡检等，引号内字面量不改写）后复用 NLU+`route_task` 路由，启发式置信度透明标注；写/交易（plan-only）/报告意图在语音通道一律 `needs_confirmation`，听不清/太短反问澄清不执行，语音永不构成授权。
- TTS 播报稿 `build_speech_script`：任务结果/健康状态改写为朗读稿（去 Markdown/代码块/表格/链接/文件路径/审计 ID/长哈希，百分比口语化，分段+停顿毫秒提示，超长截断并提示看屏幕）；只生成文本，不合成语音、不调用 TTS 服务。
- 图片/截图理解准备：纯标准库元数据解析 `parse_image_metadata/parse_image_file`（PNG/JPEG/GIF/WebP/BMP 魔数判定、尺寸/位深/色彩/动图/透明，PNG 文本块只报键名不回显值，EXIF 只标记存在不解析 GPS 等隐私字段；10MB/20000px 上限，截断/畸形拒绝；文件版项目路径围栏+符号链接拒绝+扩展名与魔数一致）。不解码像素。
- 本地 OCR 骨架：`OcrConfig` **默认禁用**（disabled 时引擎零调用），启用须显式配置且注入本地引擎 callable（`extract_image_text`），无引擎报 unavailable、引擎故障降级 failed、输出有界截断；本模块不启动子进程、不联网、不下载模型。Mock 引擎仅供测试/演示。
- 多模态路由 `route_multimodal` 统一 text/voice/image 安全口径：图片 OCR 未启用只报 `metadata_only` 不臆测内容；OCR 文本（不可信输入）再经 `route_task` 判定，截图写「删除文件」同样命中写拦截。CLI `py tools\multimodal.py status|voice|speak|image [--ocr|--enable-mock-ocr]`（UTF-8，拒绝退出码 2）；手册/quickstart/验收工具清单已同步。不启动 Listener/SCM、不发真实请求。

## v0.3 第三轮：协作网络准备（多实例/联邦骨架，2026-12-26，零成本、离线）
- 新增 `federation` 模块（协议与策略骨架，不启动网络服务、不联网、不监听）：实例身份 `create_identity/save_identity/load_identity`（实例 ID 由本机密钥派生，密钥只存 `data/federation/identity.json`、永不进清单/外发，篡改 ID 与密钥不匹配即拒绝）；能力广告 `build_capability_advertisement/verify_advertisement` 本地 HMAC 签名清单，只声明可委托只读能力（project.read/memory.read/task.summarize/task.review/research.*/text.process），写/交易/代码/电脑控制等永不委托能力出现在广告即拒绝，安全门声明（写需本地审批、交易/代码不可委托、记忆默认不共享、不受理不信任委托）强制校验，过期/摘要篡改拒绝；无对端公钥体系时签名核验如实标注 `signature_verified=False`，清单完整不等于可信。
- 任务委托协议：委托信封 `build_delegation_envelope`（任务/验收标准必填/能力白名单/预算上限 5 USD/过期/nonce/本地签名）与验收回执 `build_acceptance_receipt/verify_receipt`（绑定委托 ID+信封摘要+结果摘要哈希，completed 必须带审计 PASS）；信任分级 `TrustRegistry` 默认 untrusted——外部委托一律拒绝，known 仅 task.summarize/task.review 且需本地人工确认，trusted 也只限只读白名单，acceptable 仅表示可进入本地安全门、委托永不构成授权；冒充本实例/收件人不符/过期/摘要篡改一律拒绝或报错。
- 跨实例记忆共享 `MemorySharePolicy`：默认不共享（整包拒绝零条目），显式白名单（实例+命名空间+可选分类+过期）精确命中才导出，角色私有命名空间未白名单不共享，含疑似密钥（api_key/secret/token/私钥等）条目剔除，导出包带摘要+本地签名与剔除计数。
- CLI `py tools\federation.py status|identity [--init]|advertise|delegate|share-check`（UTF-8，拒绝退出码 2）；手册/quickstart/验收工具清单已同步。真实互联（非对称签名/传输认证/对端核验）须 Cameron 单独批准；不启动 Listener/SCM、不发真实请求。

## v0.3 安全审计 R3（2026-12-26）
- 三路独立只读审计 ollama_local/multimodal/federation + R2 残留复核，报告 `docs/SECURITY_AUDIT_R3.md`。
- federation 高危 fail-closed：委托受理永不 acceptable（HMAC 无法核验对端，known/trusted 只到人工确认并标注 signature_verified=False），无自验签名 verify_* ok=False，记忆密钥过滤扩围+category 扫描+整包复扫，严格 schema/五门全验/重放登记/身份安全落盘/弱密钥拒绝。
- multimodal：OCR/语音不可信文本触发 execute 需确认，播报稿脱敏扩围，像素炸弹上限，单次围栏读防 TOCTOU，PNG 键名白名单，输入输出有界，polyglot 严格拒绝。
- ollama：总截止时限防慢滴漏，模型文本净化防二阶注入，回包白名单防终端注入，回环身份未验证恒标注，CLI 降级退出码 3。
- ollama deadline guard Windows 修复：Winsock shutdown(SD_RECEIVE) 不保证唤醒另一线程阻塞 recv，守卫改为同步+周期把 socket 超时压到真实剩余时间（下限 1ms），到期 shutdown 仅兜底，总截止在 Windows 同样有界。
- 残留：非对称签名（接网前必做）、federation 审计链、备份签名/加密等 Cameron 决策项同 R2。

## v0.3 收官（版本 0.3.0 + 整合验收升级，2026-12-26，零成本）
- 版本号统一 0.3.0：`src/xg_platform/__init__.py` `__version__` 唯一版本源，pyproject/README 当前版本/控制台页脚（注入）/doctor/发布包清单同口径；README 测试基线更新为 Windows 1767/1767（安全审计 R3 + deadline guard Windows 修复后基线）；CHANGELOG 新增 0.3.0 条目（Ollama/多模态/联邦/R3/验收升级 + 未开启与残余）。
- 整合验收升级 13→16 项：新增只读检查「Ollama 本地模型（默认禁用）」（transport_enabled=False、端点仅回环、probe reachable=None 降级 Mock、身份未验证标注，不连接）、「多模态（语音/OCR 安全口径）」（OCR disabled_by_default、语音 transcript_only/TTS script_only、语音写意图 blocked_write 需确认）、「联邦骨架（默认不信任）」（enabled=False、network_service=not_started、trust_default=untrusted、memory_sharing_default=deny、evaluate_never_acceptable、版本一致）；结论行更新 v0.3。隔离沙箱口径不变，不污染真实 data/。
- doctor 同步：安全门新增 Ollama 本地模型/多模态语音/OCR/协作网络联邦骨架三项只读检查（状态函数默认口径，不连接回环、不读联邦身份密钥），偏离默认 warn+修复建议；手册同步。
- 发布包导出验证：`tools/export_package.py` 导出 0.3.0 可移植包并 verify 清单哈希/排除口径（不含 data/密钥），验证后清理 staging 生成物。不启动 Listener/SCM、不发真实请求。

## v0.4 第一轮：本地模型真正接入对话（2026-12-26，零成本）
- 新增 `local_assistant` 模块：对话 `chat`/总结 `summarize`/审查 `review` 三入口，默认 Mock 降级不连接（连回环也不连），显式 `--enable-local`/`transport_enabled=True` 才连本机 Ollama `127.0.0.1:11434`；每次回复带 `source`（ollama_local/mock_fallback）/`source_label`/`degraded`/`reason`/`truncated`，降级与截断不静默，身份未验证恒标注。
- 安全口径复用 R3：回包白名单+字符净化（控制/ANSI/bidi/零宽剥除）在 provider 内完成；输入按不可信数据定界（定界符中和）才进提示词；审查走 AUDIT_VERDICT_SCHEMA 结构化校验+有界修复，证据逐条净化限长，结论仅为 `advisory_verdict` 建议、不覆盖确定性审计员 PASS/FAIL；对话只回文本不派发执行，模型输出永不构成授权。输入类型/长度前置校验，非法直接拒绝不降级掩盖。
- 聊天接入：`AgentChatService(enable_local_model=..., local_model=..., local_model_transport=...)`（transport 注入仅供测试）；执行完成且启用时自动总结产出并标注 `[模型总结]` 与来源，失败降级 Mock 抽取式总结任务照常完成；`ChatReply` 新增 `model_source/model_label`（render/to_dict 同步）；命令 `/model` 当前来源、`/ask <问题>` 对话、`/review <文本>` 审查建议；`/status` 增模型来源行。CLI `py tools\agent_chat.py --enable-local [--local-model 名]`。
- 控制台接入：`LocalConsoleServer(enable_local_model=...)`/`py tools\console.py --enable-local`，总览 `model` 段（配置口径不连接）、「我的」页模型来源行、对话卡片模型标签（全转义）；安全口径不变。
- CLI `py tools\model.py ollama-chat|ollama-summarize|ollama-review --text ... [--goal ...] [--enable-local] [--json]`（UTF-8，降级退出码 3、参数非法 2，同 ollama-status 口径）；手册同步。不启动 Listener/SCM、不连远程付费模型、测试假 transport 绝不发真实请求。

## v0.4 第二轮：备份签名与加密（2026-12-26，零成本、离线）
- 备份 HMAC-SHA256 清单签名：新备份一律签名，密钥只存本机 `data/.backup-signing-key.json`（O_EXCL/0600/fsync、符号链接与弱密钥/损坏 fail-closed、绝不入包）；带 root 的 verify/drill/plan/restore 强制验签，篡改（含重算清单哈希）/密钥缺失一律拒绝；旧版无签名备份须显式 `allow_unsigned_legacy`/`--allow-unsigned-legacy` 知情放行。不给 root 的 verify 只验哈希且 `signature_verified=None` 明示未核验。HMAC 防本机篡改、不等于跨机来源认证，换机须一并保管密钥文件。
- 可选口令加密导出（默认关，显式 `encrypt=True`/`create --encrypt`）：PBKDF2-HMAC-SHA256 600k 迭代派生双密钥，HMAC-CTR 加密 + Encrypt-then-MAC，容器 `.zip.enc` 魔数判定，错误口令/密文篡改在 MAC 阶段拒绝且不留明文；口令经环境变量 `XG_BACKUP_PASSPHRASE` 或交互 getpass，绝不走命令行参数；只给口令不显式加密会被拒绝。list/轮转/仪表盘清单含加密包并标注。
- 验收备份步升级为签名校验+演练；手册/quickstart 同步。R3 残留「备份无签名/未加密」关闭。不启动 Listener/SCM、不发真实请求。

## v0.4 第三轮：控制台体验升级（手机端，2026-12-26，零成本、本地）
- 详情底部抽屉：首页最近任务行、工作台任务/队列「详情」按钮、审批卡「详情」点开深色高科技风格 bottom sheet（遮罩/Esc/✕ 关闭，reduced-motion 无动画，浅色主题适配）；任务详情含路由/执行智能体、工具、审计结论/ID、结果摘要与产出预览（overview 聚合新增 executor_agent/audit_id，summary/output_preview 各 substr 600 有界，旧库缺列回退基础字段）；队列详情含来源/优先级/可执行时间/尝试/结果；审批详情含目标路径、提交/过期时间、content/base 哈希、diff 与截断警告，批准/拒绝仍走既有二次确认 + expected_content_sha256 接口，抽屉不新增写路径，决定成功自动关抽屉。审批聚合 `pending_approvals` 新增 created_at（缺列 NULL 降级）。全部字段 esc() 转义，数据只来自已鉴权 overview。
- 实时刷新优化：首屏骨架屏（最近任务/趋势/图表/告警/审批 shimmer 占位 + aria-busy，渲染后清除）；轮询节流替代裸 setInterval——30 秒基线、请求在途不重叠、页面隐藏暂停（visibilitychange 回前台立即补刷）、离线/在线事件感知、连续失败指数退避上限 120 秒、成功恢复基线，工作台顶部实时状态点+文案，手动刷新重置退避。
- 快捷入口：首页常用任务一键宫格（巡检/健康/周报/状态/结构/系统走既有对话安全门并自动切到对话页看结果卡，审批/图表直达对应页）；对话页原 4 个快捷指令保留。
- 安全口径不变：127.0.0.1 only、token/CSRF/Host/Origin、安全响应头（CSP/no-store/nosniff/no-referrer）零改动，零外部资源；不启动 Listener/SCM、不发真实请求。新增测试 4 例（抽屉/宫格/骨架/节流标记、安全头不变、任务详情字段有界+转义结构、审批 created_at）。

## v0.4 第四轮：量化研究深化（2026-12-26，零成本、纯模拟）
- 多周期策略组合回测 `quant_research.run_strategy_combo_backtest`：趋势袖套为高周期（如 4H）均线方向信号，完整桶收盘后才对低周期生效（防未收盘重绘/未来泄漏）；均值回归袖套为低周期（如 1H）z-score 反转敞口（死区+0.1 档位量化限换手）；袖套权重为固定资金分配、和 ≤1、余量现金、永不加杠杆，敞口变化收手续费+滑点，结果含袖套贡献（百分点）、袖套收益相关性、买入持有参考与内嵌失效检测。
- 风险预算与仓位建议 `risk_budget_report`：按袖套权重/波动率算总/净敞口、组合波动近似（总敞口加权、完全相关保守口径并标注）、风险贡献、日亏与回撤预算按风险贡献拆分；建议缩放只降不升（目标波动/总敞口/单袖套上限任一超限即缩），状态 within_budget/reduce_recommended + 告警码；仅模拟建议、不构成下单授权。
- 策略失效检测 `detect_strategy_decay`：近期窗口 vs 开局基线窗口对比（均值收益衰减、夏普低于下限、近期负收益、回撤破限、胜率下滑）+ 滚动夏普下穿/回撤首破扫描，状态 healthy/watch/decayed/insufficient_data；只告警供人工复核，不自动暂停/调仓/下单，样本不足不下失效结论。
- CLI `py tools\quant_research.py combo|risk-budget|decay`（UTF-8，拒绝退出码 2）：`combo --sample|--file`、`risk-budget --equity --allocations name:weight:vol,...`、`decay --sample|--file|--equities`；手册/quickstart 同步。不启动 Listener/SCM、不发真实请求、不接真实交易，全部标注模拟/非实盘/非投资建议，实盘仍需 Cameron 单独批准+风险限额+熔断+永不提币。新增测试 13 例（组合权重/完整桶防重绘/均值回归反转/现金余量、风险预算只降不升/预算拆分/校验、衰减检出/健康/样本不足、CLI）。

## v0.4 收官（版本 0.4.0 + 整合验收升级，2026-12-26，零成本）
- 版本号统一 0.4.0：`src/xg_platform/__init__.py` `__version__` 唯一版本源，pyproject/README 当前版本/控制台页脚（注入）/doctor/发布包清单同口径；README 测试基线更新为 Windows 1812/1812（v0.4 第四轮量化组合后基线）并补 v0.4 能力清单；CHANGELOG 新增 0.4.0 条目（本地模型对话/备份签名加密/控制台手机端体验/量化组合 + 未开启与残余）。
- 整合验收升级 16→20 项：新增只读检查「本地模型对话（默认 Mock 降级）」（provider=mock_fallback、transport_enabled=False、对话/总结/审查降级标注、审查 advisory NOT TESTED，不连接回环）、「备份签名与加密口径」（签名密钥状态只报指纹、验收备份签名复核通过、加密默认关 encrypt=False）、「控制台手机端体验（不启动服务）」（详情抽屉/一键宫格/骨架屏/轮询节流标记、零外部资源、旧 setInterval 已移除、总览模型来源默认 Mock）、「量化组合回测（纯模拟）」（合成数据组合回测 simulated+非实盘标注、权重和≤1 不加杠杆、失效检测状态、风险预算建议只降不升）；结论行更新 v0.4。隔离沙箱口径不变，不污染真实 data/。
- doctor 同步：安全门新增本地模型对话/备份签名与加密/控制台手机端体验/量化组合模拟四项只读检查（状态函数默认口径，不连接回环、不回显签名密钥、合成小样本纯模拟），偏离默认 warn（签名密钥损坏 fail）+修复建议；手册同步。
- 发布包导出验证：`tools/export_package.py` 导出 0.4.0 可移植包并 verify 清单哈希/排除口径（不含 data/密钥，含 local_assistant/data_backup 签名加密/quant_research 组合源码），验证后清理 staging 生成物。不启动 Listener/SCM、不发真实请求。

## v0.5 第一轮：目标终身预算与技能门收尾 + 联邦审计链（2026-12-26，零成本、离线）
- 目标终身预算（R3 残余关闭）：`agent_goals` 新增跨运行累计上限 `lifetime_max_steps/lifetime_max_cost_usd`（默认单次预算 10 倍，硬顶 500 步/50 USD，显式设置受硬顶约束，NaN/Inf 拒绝）；累计用量以 `goal_steps` 全历史为准、重跑不重置，`GoalStore.cumulative_steps/lifetime_usage` 可查剩余/耗尽；运行器步前双上限（单次与终身先到者绑定，决策 `fail:lifetime_budget_steps/cost`）、步后成本复查、终身已耗尽时零执行拒绝再跑（`fail:lifetime_budget_exhausted`）；调单次预算不自动放大终身预算，须显式调高。旧库加列迁移并按单次预算派生回填。CLI `goals.py create/run --lifetime-max-steps/--lifetime-max-cost`，list/status/run 显示终身用量。
- 技能门（R3 残余关闭）：风险分级由步骤工具确定性派生（技能包不可自报降级，目录索引不存派生字段防谎报）——含内容读取工具（read_text/read_test_result/grep/doc.parse/data.analyze）的技能为 elevated 高风险，**默认禁用**须显式 enable（内置七个：code_review/config_audit/data_quality_check/dependency_health_check/document_summary/log_troubleshooting/weekly_report）；仅元数据工具的 project_inspection 为 standard 默认启用；install-local 新装一律默认禁用，显式禁用优先。`skill_enabled(name, state, skill)`、enabled_skills/collect_skill_rows/目录条目/对话 `/skills`/CLI list 均带风险与启用状态；未启用对话拦截提示「高风险技能默认禁用」+启用命令。行为变化：此前默认可触发的周报等技能须先 `py tools\skills.py enable <名称>`。
- 联邦审计链（R3 残余关闭）：新增 `FederationAuditLog`（`data/federation_audit.sqlite3`，表 `federation_audit` 纳入 observability `AUDIT_CHAINS` 统一校验，健康分/doctor/备份自动覆盖，未运行不扣分）；委托构建/受理判定、共享判定、广告构建、身份初始化等决策逐条哈希链留痕（BEGIN IMMEDIATE 并发不分叉），只存事件/对端/决策/脱敏预览/摘要，任务原文/记忆内容/签名/密钥永不入链，疑似密钥预览整段脱敏；篡改/删除/重排可检出。CLI `federation.py audit-list|audit-verify`，status 带审计链状态，新增 `--data-dir`；审计写入失败 fail-closed 决策不执行。
- 新增测试 12 例（终身默认/显式/校验、跨运行累计步数与成本、耗尽零执行拒绝、显式调高恢复、旧库迁移、CLI；技能风险分级/默认关/显式启用/CLI 拦截；联邦审计链记录/判定留痕/篡改删除检出/脱敏/CLI）。既有两例技能执行测试按新口径改为显式启用后执行。不启动 Listener/SCM、不发真实请求。R3 残余仅剩：非对称签名+公钥钉住（接联邦传输前必做，须 Cameron 批准）。

## v0.5 第二轮：知识与记忆深化（2026-12-26，零成本、离线）
- 知识库文档版本与引用溯源：`knowledge_docs` 新增 `version/supersedes_doc_id/is_current`（旧库加列迁移按 doc_id 顺序回填版本链，每来源最高版为当前版）；同来源内容变化自动生成新版本、旧版保留不删，同内容再次入库视为回退/确认、该版重新成为当前版且不伪造新版本。检索（关键词 FTS/LIKE、语义、混合、related、recent）默认只看当前版，`include_history=True`/`--include-history` 才含历史版；`KnowledgeHit/HybridHit` 带 `version/is_current/content_hash/ref_id`（`knowledge:<doc_id>`/`memory:<memory_id>`），引用标注含版本号/历史版标记/哈希短码。新增 `KnowledgeBase.history()/current_count()`，`get()` 返回完整溯源；CLI `knowledge.py history|show`，list 显示当前版/历史版计数，add-file 显示版本号。`knowledge_stats` 同步 current_count 并兼容旧库只读降级。
- 记忆重要性衰减与整理建议：新增 `effective_importance`（原始重要性 × 半衰期衰减（默认 90 天，以最近访问/创建为锚）× 访问加成（每次 +2%、上限 +40%），封顶 1，坏输入降级原始值）；关键词/语义召回评分改用有效重要性，`MemoryRecord.effective_importance` 透出，原始 importance 永不改写。新增 `AgentMemoryStore.decay_report()` 只读整理建议（已过期仍在库/重复内容/归档候选/低有效重要性/无标签老记忆/高重要性久未验证，同命名空间判重），`action=suggestions_only_no_delete`——不清理过期、不改重要性、不动访问计数，处置须人工决定。CLI `knowledge.py memory-decay [--namespace/--half-life-days/--json]`，记忆库不存在时报空不建库。
- 混合检索质量评估：新增 `retrieval_eval` 模块——标注用例校验（引用 ID+分级相关度，有界）、Recall@K/Precision@K/MRR/nDCG@K 纯函数指标、关键词/语义/混合三模式同标注集对比（来源损坏该模式降级标注、指标按空结果计；关键词/语义召不回记忆标注如实呈现）、内置合成语料基准 `evaluate_sample_benchmark()`（临时目录构建，不碰真实 data/）。CLI `knowledge.py eval --sample|--cases <仓库内≤256KB标注集.json> [--json]`。合成基准实测混合 Recall@10=1.00、MRR=1.00，优于单源模式（记忆标注只有混合可召回）。
- 新增测试 13 例（版本生成/当前版默认检索/历史显式包含/回退切回/旧库迁移回填、衰减公式/访问加成/锚点刷新、整理建议分类且零删除零改写、衰减影响召回排序、指标纯函数/用例校验/三模式基准/损坏降级、混合命中 ref 与版本、CLI history/show/memory-decay/eval/search 历史开关，subprocess encoding=utf-8）。手册/quickstart 同步。不启动 Listener/SCM、不发真实请求。

## v0.5 第三轮：安全审计 R4（2026-12-26，零成本、离线）
- 三路独立只读审计 v0.4/v0.5 新模块（A local_assistant/data_backup/local_console，B quant combo/agent_goals 终身预算/skills 风险门，C federation 审计链/knowledge 版本/retrieval_eval/记忆衰减），报告 `docs/SECURITY_AUDIT_R4.md`。发现高危 5、中危 28、低危多项，全部修复并配回归测试 61 例（test_security_audit_r4_a/b/c）。
- 高危修复：技能状态/catalog tmp 预置 symlink 截断（O_EXCL 唯一 tmp+fsync）；量化 O(n·w) DoS（CLI 输入上限+O(n) 滑动窗口）；终身预算迁移覆盖显式低上限/坏旧行放大（只回填 NULL 列、非法行 fail-closed）；审计链 NULL 回填洗白（只在链列新建时回填，verify 真只读，NULL 行拒绝追加）；审计链无锚点（联邦链头检查点 HMAC+独立密钥，尾删/删库/重算可检出）。
- 中危修复要点：goal 定界外注入、产出进回环脱敏、备份密钥排除绕过/源目录链接/轮转删源包/解压哈希复核/恢复原子性/空源拒绝、控制台审计限流与失败标注/审批误批、单步成本封顶/intent 记账/DB 行校验/克隆共享额度/技能步数按实扣/启用绑内容哈希/状态锁/快照复验、量化间隙与极端输入、identity 先审计后落盘、审计预览结构化、知识来源类型分组/回退单调性/哈希复验、标注集围栏读、评估只读召回。
- 行为变化：源目录 symlink/junction 备份报错；损坏 JSON 不入包；技能内容改动后须重新 enable；同名同描述目标共享终身额度；量化 CLI 上限与杠杆默认拒绝；联邦审计新增检查点文件（旧库首次 verify 报有行无检查点，下次 record 迁移，备份须连同检查点+密钥）；知识超 10 万字拒绝入库、旧 fetched_at 不回滚；评估不改变记忆访问计数。
- 残余：联邦非对称签名+公钥钉住（接传输前必做，须 Cameron 批准）；检查点三件套同删不可检出；Windows 密钥 DACL 未强制（acl_warning 明示）；旧格式 enabled 下次保存前放行。不启动 Listener/SCM、不发真实请求。Linux 全量 1898（基线失败 6/99/10 不变），Windows 复验预期 1898/1898。

## v0.5 收官（版本 0.5.0 + 整合验收升级，2026-12-26，零成本）
- 版本号统一 0.5.0：`src/xg_platform/__init__.py` `__version__` 唯一版本源，pyproject/README 当前版本/控制台页脚（注入）/doctor/发布包清单同口径；README 测试基线更新为 Windows 1898/1898（安全审计 R4 后基线）并补 v0.5 能力清单；CHANGELOG 新增 0.5.0 条目（终身预算/技能门/联邦审计链/知识版本/检索评估/R4 + 未开启与残余）。
- 整合验收升级 20→26 项：新增只读检查「目标终身预算（跨运行上限）」（默认单次×10、硬顶 500 步/50 USD、验收目标用量剩余口径、非法预算拒绝）、「技能风险门（高风险默认禁用）」（七个 elevated 空状态默认关、标准默认开、未传技能 fail-closed）、「联邦审计链（检查点锚点）」（临时目录记录拒绝判定后哈希链+检查点校验、真只读不建库）、「知识文档版本溯源」（临时库 v1→v2、默认只看当前版、历史显式包含、引用哈希复验）、「检索评估与记忆衰减」（合成基准混合 Recall@10=1.00/MRR=1.00 三模式无降级、衰减只建议不删除）、「安全审计 R4 口径」（报告高危/中危修复与残余非对称签名口径）；结论行更新 v0.5，文档一致性新增 R4 报告校验。隔离沙箱口径不变，不污染真实 data/。
- doctor 同步：安全门新增目标终身预算/技能风险门/联邦审计链/知识文档版本/检索评估与记忆衰减/安全审计 R4 六项只读检查（纯函数/空状态默认口径/真只读 verify/只读统计/合成基准/只读文档，偏离默认 warn、联邦审计链异常 fail+修复建议）；手册同步。
- 发布包导出验证：`tools/export_package.py` 导出 0.5.0 可移植包并 verify 清单哈希/排除口径（不含 data/密钥，含 agent_goals/skills/federation/knowledge_base/retrieval_eval 与 SECURITY_AUDIT_R4 源码文档），验证后清理 staging 生成物。不启动 Listener/SCM、不发真实请求。

## v0.6 第一轮：生产就绪准备（2026-12-26，零成本、不启动生产）
- 上线清单 `production_readiness.build_launch_checklist`：五阶段 21 项（preflight→approval→install→verify→rollback），结构校验保证批准门在安装前、安装项带回滚、全部 `auto_execute=False`、H2-D 七项 NOT TESTED 逐项 blocking；生产入口 `tools/production_service_entry.py` 当前未实现，如实列为未满足 blocking。CLI `production_readiness.py checklist`。
- 演练脚本只生成不执行：`scripts` 把 `production_rehearsal.ps1`（只读查服务状态+doctor+就绪聚合）、`install_production_services.ps1`、`rollback_production_services.ps1` 原子写入 data/ 并报 sha256（utf-8-sig、符号链接拒绝，同 scheduler 口径）。安装/回滚默认 dry-run 只打印计划命令；真正执行须 Cameron 单独批准+管理员+`-Execute`+交互输入确认短语，安装另有生产入口存在（当前必然拒绝）与同名服务不存在硬前置，只安装手动启动不自动启动，回滚只删服务不删数据。
- UNKNOWN 处置骨架：`unknown-scan` 只读扫描 data/ 下 Guardian ledger 的 UNKNOWN_QUARANTINED 存量与围栏状态（mode=ro 不建库）；`unknown-validate` 校验处置证据包（四类 OS 证据齐全/签名摘要格式/带时区时间不超前/nonce 不重放/审计记录+审计员签字，≤256KB 限长读），缺失判定保持隔离；永不自动清除、永不重放，签名核验与状态迁移仍由既有 Guardian ledger 证据门执行。流程文档 `docs/PRODUCTION_READINESS.md`。
- 上线前检查聚合：`readiness`（或 `doctor.py --production-readiness`）聚合 doctor 结论/清单校验/脚本生成状态/UNKNOWN 存量/blockers，结论最多 ready_for_approval，硬 blocker 时 not_ready 退出码 1；当前预期 not_ready（生产入口未实现+H2-D 现场验收未做+批准未下）。doctor 安全门新增「生产就绪准备」只读检查（清单校验+UNKNOWN 存量，默认 ok）。手册/quickstart/验收工具清单同步。新增测试 14 例（清单结构/篡改拒绝、脚本 dry-run 守卫、证据包校验、只读扫描、就绪聚合、doctor 集成、CLI，subprocess encoding=utf-8、sqlite closing）。不启动 Listener/SCM、不发真实请求。

## v0.6 第二轮：非对称签名骨架（2026-12-26，零成本、离线）
- 新增 `asymmetric_signing` 模块：Ed25519 按 RFC 8032 纯标准库实现（hashlib SHA-512 + 扩展坐标曲线运算，固定运算序列标量乘，RFC 向量互验），零第三方依赖。诚实标注：Python 大整数非恒定时间，接真实联邦传输前评估经审计密码库/操作系统密钥库。验签拒绝小阶点/非规范编码/S>=L；种子低熵拒绝；密钥文件 `data/federation/signing_key.json` 0600/拒链接/不覆盖，种子永不外发/入审计链。
- 公钥钉住 `PinStore`（`data/federation/pinned_keys.json`，严 schema/篡改复验）：每实例至多一把 active，显式 `pin` 才信任，自报公钥不构成身份；有效期窗口按签发时判定，撤销立即生效且已撤销钥不得复用；轮换须旧钥授权+新钥持有双签证明（`build_rotation_proof`/`rotate`，证明 7 天内有效），旧钥转 retiring 过渡（默认 1 天、最长 30 天）后失效。
- 联邦信封/回执升级：`build_delegation_envelope/build_acceptance_receipt(signing_keypair=...)` 附 `asymmetric_signature` 块（域分离 context=delegation_envelope/acceptance_receipt，旧版无块信封仍兼容）；`evaluate_delegation/verify_receipt(pin_store=...)` 钉住核验通过标注 `asymmetric_signature_verified=True/signature_scheme=ed25519-pinned`，已钉住实例缺失/伪造/未钉住自报钥一律拒绝（防降级，不回退 HMAC）。**传输未批准：验签通过受理上限仍 needs_confirmation，永不 acceptable**；`federation_status` 新增 `asymmetric_signing/transport_approved=False`，doctor/验收同步口径。
- CLI `federation.py signing-key [--init]|pin-list|pin-add|pin-revoke|rotation-proof|pin-rotate` + `delegate --asymmetric`（UTF-8，拒绝退出码 2）；钉住/轮换/撤销/密钥初始化写入联邦审计链（只记 key_id）。手册/quickstart 同步。新增测试 21 例（RFC 向量、篡改/错钥/小阶/低熵、钉住拦截/撤销/过期、轮换双签与伪造证明、持久化篡改、信封回执验签与防降级、CLI 全流程，subprocess encoding=utf-8）。不启动 Listener/SCM、不发真实请求。

## v0.6 第三轮：性能与可靠性第二轮（2026-12-26，零成本、离线）
- 慢测试优化（不降覆盖）：多进程竞态测试非 Windows 改 fork 免子进程重导入（spawn 在节流环境撞 barrier 60s 超时，Windows 保持 spawn，断言不变）；`tools/knowledge.py` 重模块（agent_core/retrieval_eval/semantic_search/web_fetch）改按命令惰性导入；PBKDF2 600k 与 CLI 子进程覆盖有意保留。报告 `docs/PERFORMANCE_R2.md`。
- 数据库索引：记忆 `(namespace, created_at DESC)` + expires 部分索引（recall 命名空间分支补 LIMIT 2000）、知识 `(is_current, fetched_at DESC, doc_id DESC)`、告警 `(acknowledged, last_at DESC)` + `(dedupe_key, acknowledged)`、审计链 NULL 行部分索引；`chain_values` 拆分聚合走索引（语义不变）、`verify_chain` 流式迭代内存 O(1)。EXPLAIN QUERY PLAN 断言走索引。
- 并发/故障扩展与真 bug 修复：新增 `tests/test_performance_r2.py` 10 例（索引计划、联邦审计 6 线程并发不分叉、记忆+知识混合负载、锁库 fail-closed、DB 截断 verify 不崩、kill -9 中途追加链完整）。并发测试抓到联邦审计检查点窗口 bug（提交后独立事务写检查点，并发误报不一致），修复为插入+检查点同一写事务并去写后全链复验；崩溃窗口检查点领先一行仍 fail-closed。不启动 Listener/SCM、不发真实请求。

## v0.6 收官（版本 0.6.0 + 整合验收升级，2026-12-26，零成本）
- 版本号统一 0.6.0：`src/xg_platform/__init__.py` `__version__` 唯一版本源，pyproject/README 当前版本/控制台页脚（注入）/doctor/发布包清单同口径；README 测试基线更新为 Linux 1943 tests（Windows 复验待连接恢复，不冒充 Windows 全绿）并补生产就绪/非对称签名/性能 R2 能力清单；CHANGELOG 新增 0.6.0 条目（三轮能力 + 未开启与残余）。
- 整合验收升级 26→29 项：新增只读检查「生产就绪准备（不启动生产）」（21 项清单校验、批准门在安装前、全部手动执行、演练/安装/回滚脚本模板默认 dry-run 与确认短语、UNKNOWN 存量 0 且证据不足保持隔离，验收不生成脚本）、「非对称签名与公钥钉住」（Ed25519 RFC 8032 向量、载荷签名与篡改判定、自报公钥不构成身份、钉住后核验、撤销立即拒绝，内存内完成不落盘密钥、传输未批准）、「性能与可靠性 R2」（临时库记忆/知识/告警/审计链索引与 EXPLAIN QUERY PLAN、审计链校验、报告 1943/零新增/fail-closed 口径，不依赖墙钟）；结论行更新 v0.6，文档一致性新增 PRODUCTION_READINESS/PERFORMANCE_R2 报告校验，隔离沙箱同步拷贝两报告。隔离口径不变，不污染真实 data/。
- doctor 同步：安全门新增非对称签名与公钥钉住（状态口径 + RFC 向量内存核验，不读本机种子）、性能与可靠性 R2（报告口径 + 索引代码标记 + 内存审计链校验，不写 root/data）；生产就绪准备已于本版首轮接入。偏离默认 warn+修复建议；手册同步验收 29 项与 doctor 检查清单。
- 发布包导出验证：`tools/export_package.py` 导出 0.6.0 可移植包并 verify 清单哈希/排除口径（不含 data/密钥，含 production_readiness/asymmetric_signing/acceptance/doctor 源码与 PRODUCTION_READINESS/PERFORMANCE_R2 文档），验证后清理 staging 生成物。不启动 Listener/SCM、不发真实请求。Windows 全量复验待连接恢复，预期 1943/1943。

## v0.7 第一轮：智能体协作深化（2026-12-26，零成本、离线模拟）
- 新增 `team_orchestration` 模块：专家竞标 `TeamAuction`（任务能力由目标领域决定、与专长路由同口径，竞标者须持有该能力；综合分=适配 55%+历史成功率 25%+负载余量 20%；审计员永不竞标、未启用只 plan-only 中标、合格者满载排队不超载、无合格者不派单）；批量分配按优先级贪心更新模拟负载做负载均衡，输出最终负载与方差。负载/容量/成功率为模拟输入，严格校验（未知智能体/NaN/越界 fail-closed）。
- 冲突仲裁 `ConflictArbiter`（审计员裁决）：安全优先——主张含写/交易/控制等越界动作直接否决并升级 Cameron，能力越界/未注册/审计员提案否决；其余按证据完整度 60%+置信度 40% 评分（未启用降权标注只规划），分差在平局阈值内升级人工不强行裁决，全部否决无胜者。裁决永不构成写/交易授权。
- 团队绩效 `TeamPerformance`：成功率 45%+审计通过率 35%+低返工 20% 评分分级 A-D，无记录 insufficient_data 不冤枉闲置角色；瓶颈识别（利用率≥85%）与角色优化建议（考虑启用/过载分流/质量/审计/闲置分流）只建议，不自动启用角色/改权限/改注册表。
- CLI `collaboration.py bid|assign-batch --sample|arbitrate --sample|performance --sample`（UTF-8，拒绝退出码 2）。手册同步。新增测试 16 例（竞标分配/plan-only/无竞标者/满载排队/批量均衡/校验、仲裁采纳/越界升级/能力否决/平局升级/全否决、绩效评分分级/建议/校验、CLI subprocess encoding=utf-8）。不启动 Listener/SCM、不发真实请求、不执行工具。

## v0.7 第二轮：数据可视化深化（2026-12-26，零成本、离线）
- 可视化聚合扩展 `visualization.collect_visualization`：协作（派单流向 routed→executor、各智能体任务量/成功率/审计 PASS·FAIL）、绩效（每日成功率走势+各智能体成功率）、预算（目标终身预算步数/成本累计用量与利用率、接近上限/耗尽计数，累计以 goal_steps 为准）、趋势异常标注 `detect_trend_anomalies`（中位数/MAD 稳健 z 分数检出尖峰/骤降，样本不足不标注，只标注不处置）。逐源只读降级、计数钳制、标签渲染层转义口径不变。
- 控制台工作台图表卡新增协作条形/绩效折线/预算利用率条/异常列表（全 esc() 转义、零外部资源、安全口径不变）；静态仪表盘 CHARTS 区同步协作/绩效/预算/异常。
- 仪表盘报告导出 `report_export` + CLI `tools/report_export.py html|pdf|both [--days]`：HTML 自包含单文件（内联 CSS/SVG、CSP 禁脚本、可打印，含协作/绩效/预算/异常）；PDF 为标准库手写最小 PDF 1.4 ASCII 指标摘要骨架（中文明细见 HTML，如实标注）；只写 data/reports/ 原子落盘。手册/quickstart/验收工具清单同步。不启动 Listener/SCM、不发真实请求。

## v0.7 第三轮：安全审计 R5（2026-12-26，零成本、离线）
- 三路独立只读审计 v0.6/v0.7 新模块（A production_readiness/asymmetric_signing，B team_orchestration/性能 R2，C visualization/report_export），报告 `docs/SECURITY_AUDIT_R5.md`。高危 3、中危 21、低危多项，全部修复，新增回归 86 例（test_security_audit_r5_a 45 / b 28 / c 13）。
- A 路：撤销/过期省略签名与 pin_store 漏传降级拒绝、signed_at 回填窗口交集、UNKNOWN 证据结构校验不构成清除依据（恒 keep_quarantined）与扫描 fail-closed blockers、PinStore DoS 缓存与 HMAC 完整性（pinned_keys.key）、祖先 junction 拒绝、生产脚本哈希清单与 scripts --verify、正则 fullmatch/弱种子/同钥多实例拒绝。
- B 路：仲裁能力白名单分级+规范化扫描（写/交易/代码一律升级）、竞标危险目标 escalated、检查点并发重试与显式 recover_in_flight（持续领先 fail-closed 保尾删检出）、仲裁门槛与 winner_mode、绩效缺失维度重归一与矛盾不评分、recall 私有/共享分限额、verify_chain 单事务与 chain_values DISTINCT 校验、CLI 模拟不建库 plan_only 退出码 3、触发器拒绝追加。
- C 路：预算聚合与执法口径对齐（units/Decimal/非法全额）、source_health 降级标注、聚合超时与行数上限、截断真实总量、reports symlink 拒绝与 DB URI 编码、数值钳制、标题脱敏、成对导出随机文件名。
- 行为变化：pin 回滚被拒、祖先 junction 落盘 fail-closed、危险竞标 escalated、报告文件名随机后缀、预算利用率口径变严、UNKNOWN 扫描损坏 DB 为 blocker。残余：纯 Python Ed25519 非恒定时间、检查点领先与尾删不可区分须人工恢复、Windows 密钥 DACL 未强制、确认短语非批准绑定。不启动 Listener/SCM、不发真实请求。Linux 全量 2054 tests（基线失败 6/99/10 不变，零新增相关失败），Windows 复验待连接恢复。

## v0.7 收官（版本 0.7.0 + 整合验收升级，2026-12-26，零成本）
- 版本号统一 0.7.0：`src/xg_platform/__init__.py` `__version__` 唯一版本源，pyproject/README 当前版本/控制台页脚（注入）/doctor/发布包清单同口径；README 测试基线更新为 Linux 2054 tests（Windows 复验待连接恢复，不冒充 Windows 全绿）并补协作竞标仲裁/可视化报告能力清单；CHANGELOG 新增 0.7.0 条目（三轮能力 + 未开启与残余）。
- 整合验收升级 29→32 项：新增只读检查「协作竞标与仲裁（离线模拟）」（真实注册表竞标 plan-only/assigned 如实标注、危险目标 escalated、安全仲裁 upheld、越界主张升级、绩效只建议不改权限，不执行工具）、「可视化报告（离线渲染）」（验收数据协作/绩效/预算/异常聚合、HTML 零外部资源与 CSP、PDF 骨架、逐源健康标注，内存渲染不落盘）、「安全审计 R5 口径」（高危 3/中危 21/86 例回归与残余、Windows 待复验）；结论行更新 v0.7，文档一致性新增 SECURITY_AUDIT_R5 报告与 README 索引校验、手册命令清单新增 collaboration.py，隔离沙箱同步拷贝 R5 报告。隔离口径不变，不污染真实 data/。
- doctor 同步：安全门新增协作竞标与仲裁（合成注册表离线模拟：plan-only 中标、危险目标 escalated、越界仲裁升级、能力白名单）、可视化报告（只读聚合+内存渲染不落盘，逐源降级如实标注）、安全审计 R5（报告残余口径）。偏离默认 warn+修复建议；手册同步验收 32 项与 doctor 检查清单。
- 发布包导出验证：`tools/export_package.py` 导出 `xuangge-ai-platform-0.7.0.zip`（487 文件、zip 2,012,166 字节、sha256 `d4c5c863…c040c`，排除统计全 0）并 verify 清单哈希/排除口径（不含 data/密钥，含 team_orchestration/visualization/report_export/acceptance/doctor 源码与 SECURITY_AUDIT_R5 文档），验证后清理 staging 生成物。不启动 Listener/SCM、不发真实请求。Windows 全量复验待连接恢复，预期 2054/2054。

## v0.8 第一轮：插件与技能市场深化（2026-12-26，零成本、本地离线）
- 新增 `marketplace` 模块统一已装清单（8 技能+4 插件：版本/启用/分类/评分/依赖/风险）；版本管理与更新检查对离线清单（默认 `data/marketplace_updates.json`，严格 schema：未知字段/重复/超限/符号链接拒绝，不存在按已装同版本样本）逐包判定 update_available（patch/minor/major 破坏性标注）/up_to_date/not_in_manifest/incompatible_platform/dependency_conflict，附依赖计划与未装新包；永不自动下载/安装/启用，技能更新后须重新 enable 口径不变。
- 依赖冲突解决：版本区间约束（>=min 且 <max）回溯求解（有界节点预算、确定性、选最高可行版本、依赖先行拓扑序），区间无交集/缺失/依赖环判 conflict 并说明原因，永不静默降级；兼容性矩阵逐格标注依赖 ok/missing/too_old/too_new 与清单最新版平台兼容。
- 使用统计与推荐：插件用量跨日聚合（调用/失败/成功率/活跃天）+ 技能运行只读聚合（成功率/待优化），损坏数据源降级标注；推荐按评分/常用分类亲和/未启用/可用更新/同类替代/查询命中确定性打分并说明理由，只推荐不自动启用/安装。
- CLI `tools/marketplace.py inventory|check-updates|matrix|resolve|usage|recommend [--json]`（UTF-8，清单/约束非法退出码 2，冲突/不兼容退出码 1）。手册/quickstart/验收工具清单同步。新增测试 14 例（版本分类/约束解析/清单严校验、更新状态与冲突平台、回溯求解/冲突缺失环/矩阵、用量聚合与损坏降级/推荐打分、CLI subprocess encoding=utf-8、sqlite closing）。不启动 Listener/SCM、不发真实请求。

## v0.8 第二轮：自动化深化（2026-12-26，零成本、离线）
- 规则链：`automation_rules` 新增 `rule_executed` 事件（condition `source_rule` 指定上游名/id、省略为任意其他规则，`status` 默认 executed 可选 failed）；自身执行永不触发自己，跳过/拒绝记录不传播。执行记录新增 `chain_id/chain_depth/parent_execution_id`（旧库加列迁移、历史行不回填伪造链）；tick 拓扑排序使链同格逐级传播（与添加顺序无关），有界防环=同链同一规则只执行一次（`skipped_chain_cycle`）+链深上限 5（`skipped_chain_depth`）+既有冷却/每日上限/tick 上限，跳过留痕去重不刷屏。链中每条规则仍过全部校验与动作白名单，链不构成授权。CLI `rules.py add --event rule_executed --source-rule <上游> [--chain-status failed]`。
- 新增 `automation_deepening` 只读聚合（不建库、不执行、不联网）：`analyze_rule_chains/collect_rule_chains` 静态链图（边/DFS 环路径/最长链/通配与缺失上游警告）；`build_schedule_calendar` 定时任务（scheduled_jobs）+定时规则（schedule 事件）未来 1..31 天发生投影按日分组（间隔算术跳步、单源 500/总量 2000 截断明示、禁用标明、损坏行警告降级）；`evaluate_automation_effectiveness` 近 1..365 天规则触发/成功率/跳过/逐规则逐动作/链统计+定时任务运行+节省时间估算（透明人工耗时假设表可覆盖、失败扣处理耗时、恒标 estimate 非实测，无数据 insufficient_data 不编造成功率）。CLI `rules.py chains|calendar [--days]|effectiveness [--days] [--json]`，只读命令不建库、参数非法退出码 2。手册/quickstart 同步。新增测试 12 例（同 tick 传播与顺序无关、通配自触发排除、成环有界终止、深度上限、失败链、缺失上游、静态环/最长链、旧库迁移、日历投影/截断/损坏降级、效果指标与估算/空数据、CLI subprocess encoding=utf-8、sqlite closing）。不启动 Listener/SCM、不发真实请求。

## v0.8 第三轮：安全审计 R6（2026-12-26，零成本、离线）
- 三路独立只读审计 v0.7 收官/v0.8 新模块（A marketplace，B automation chain，C calendar/effectiveness），报告 `docs/SECURITY_AUDIT_R6.md`。高危 1、中危 17（含中高/中低）、低危多项，全部修复，新增回归 70 例（test_security_audit_r6_a 29 / b 24 / c 17）。
- A 路：依赖求解按 (kind,name) 分池+platform 过滤+降级标 breaking、清单单 fd 围栏读防 TOCTOU/FIFO、用量 sqlite 预算/真表/拒链接、插件与清单文本终端注入统一拒绝、降级错误全命令披露、求解预算降级与全局缓存、JSON 重复键拒绝、推荐高风险降权提示、回退次高可行版、未验证清单来源标注。
- B 路：并发 tick 原子认领（BEGIN IMMEDIATE+pending 账本+水位条件更新，遗留 pending 转 unknown 不重放）、入队 payload 归一+route 白名单堵同义词报告/抓取、自循环与告警回触发排除、enabled_since 基线防陈旧重放、状态损坏全 fail-closed、名称/id 碰撞禁止与 source 固化、事件按序消费与终局不重报、日计数 SQL 聚合与记录保留、终端注入拒绝、tick_cap 落库、CRUD 审计、报告 pending 不计成功不传播链。
- C 路：sqlite URI 转义防 #/? 截断读外部库、effectiveness 分母纳入全部失败类与 running/pending 单列、SQL 窗口聚合与投影预算/源上限/字符串截断防 DoS、损坏行降级不崩、chains 迭代 DFS、日历投影 tick 同口径复验与冷却/日限封顶、naive 时间统一 UTC、验收新增日历效果步（33 项）与 R5 结构化校验、doctor 新增日历效果检查。
- 行为变化：跨 kind 依赖不再互满足、清单异常显式报错；并发 tick 只执行一次、入队特殊面拒绝、陈旧事件不触发；日历无效定义标 invalid 且次数封顶、效果成功率口径变严。残余：离线清单无签名（已标注未验证）、Windows 无 O_NOFOLLOW 靠 reparse+身份兜底、崩溃外部副作用 unknown 人工核对、效果统计无哈希链、README 基线留收官更新。不启动 Listener/SCM、不发真实请求。Linux 全量 2150 tests（基线 2080+70，failures=6/errors=99/skipped=10 不变，零新增相关失败），compileall 通过，Windows 复验待连接恢复，预期 2150/2150。

## v0.8 收官（版本 0.8.0 + 整合验收升级，2026-12-26，零成本）
- 版本号统一 0.8.0：`src/xg_platform/__init__.py` `__version__` 唯一版本源，pyproject/README 当前版本/控制台页脚（注入）/doctor/发布包清单同口径；README 测试基线更新为 Linux 2150 tests（Windows 复验待连接恢复，不冒充 Windows 全绿）并补市场/自动化深化能力清单与 R6 索引；CHANGELOG 新增 0.8.0 条目（三轮能力 + 未开启与残余）。
- 整合验收升级 33→36 项：新增只读检查「插件与技能市场（本地离线）」（12 包分池清单、离线同版本 up_to_date、依赖求解拓扑序/冲突、推荐不自动启用）、「自动化规则链（有界防环）」（临时库同 tick 传播、chain_id/深度留痕、深度上限 5 超限跳过、水位不重放）、「安全审计 R6 口径」（高危 1/中危 17/70 例回归与残余、Windows 待复验）；结论行更新 v0.8，文档一致性新增 SECURITY_AUDIT_R6 结构化校验与 README 索引、隔离沙箱同步拷贝 R6 报告。隔离口径不变，不污染真实 data/。
- doctor 同步：安全门新增插件与技能市场（只读清单/离线判定/求解，不安装）、自动化规则链（静态分析合成核验+现有链只读）、安全审计 R6（报告残余口径）三项检查，偏离默认 warn+修复建议；手册同步验收 36 项与 doctor 检查清单。
- 发布包导出验证：`tools/export_package.py` 导出 `xuangge-ai-platform-0.8.0.zip`（496 文件、zip 2,116,277 字节、sha256 `395eaac9…85bbeeb`，排除统计全 0）并 verify 清单哈希/排除口径（不含 data/密钥，含 marketplace/automation_deepening/automation_rules/acceptance/doctor 源码与 SECURITY_AUDIT_R6 文档），验证后清理 staging 生成物。不启动 Listener/SCM、不发真实请求。Windows 全量复验待连接恢复，预期 2150/2150。

## v0.9 第一轮：量化交易准备深化（2026-12-26，零成本、纯模拟）
- 新增 `paper_lab` 模块。模拟盘回放仪表 `ReplayDashboardSession/build_replay_dashboard`：离线 K 线逐根确定性回放（play/pause/tick/step/seek/reset 状态机，无线程/定时器/行情源，seek 回退重建精确复现），帧快照有界（max_frames 200 自动放大步长），权益/价格 sparkline、回撤/日亏接近熔断/熔断/kill/保证金占用/风控拒绝告警与告警时间线，finish 评分卡与纯回放一致。
- 策略参数稳健性扫描 `run_robustness_scan`：逐参数单因素邻域扰动（默认 ±10%/±20%）+ 费用/滑点成本压力（x2/x3），整数取整重复邻居跳过不双计、无效邻居（如 fast>=slow）如实报告不钳制；邻域收益中位数/IQR/最差/盈利占比/评分保留/最差回撤/逐参数敏感度与最敏感参数，判定 robust/watch/fragile/insufficient 与参数尖峰/成本敏感标记；总工作量上限 100 万 candle-runs 拒绝超限（R4 口径）。禁止据此挑参上实盘。
- 风控熔断演练 `run_circuit_breaker_drill`：合成价格路径五场景逐项 PASS/FAIL+证据——日亏熔断（开仓拦截、reduce-only 平仓放行）、kill switch（拦截/平仓/解除恢复）、挂单触发时拦截丢弃并审计、次日重置可重开、10x 强平保护；参数使强平先于熔断时诚实 FAIL 不调参掩盖；只用内存 kill switch，不碰真实账户/key/文件开关。
- CLI `strategy_lab.py dashboard|robustness --sample|--file` 与 `drill`（UTF-8，参数非法退出码 2，演练 FAIL 退出码 1）。手册/quickstart 同步。新增测试 15 例（回放控制/seek 精确/finish 一致/帧上限/告警、稳健性结构去重/无效邻居/趋势平台/校验与工作量上限、熔断五场景/强平优先诚实 FAIL/校验/确定性、CLI subprocess encoding=utf-8）。不启动 Listener/SCM、不发真实请求、不接真实交易。Linux 全量 2165 tests（基线 2150+15，failures=6/errors=99/skipped=10 不变，零新增相关失败），compileall 通过，Windows 复验待连接恢复，预期 2165/2165。

## v0.9 第二轮：多模态深化（2026-12-26，零成本、离线模拟）
- 语音会话状态机 `VoiceSession`（multimodal 扩展）：idle/listening/clarifying/awaiting_confirmation/speaking/ended，逻辑时钟确定性推进（时钟倒退拒绝）；听不清有界澄清重试、待确认可取消/被新指令顶替、播报中 feed 打断（barge-in）、确认/澄清/聆听超时丢弃待确认回 idle（fail-closed，过期确认不被救活）。语音说「确认」只记录意图转 `confirmed_pending_external`，永不构成授权；会话本身不执行工具，历史有界 100 条。
- 截图任务理解流水线 `run_screenshot_pipeline/run_screenshot_file_pipeline`：元数据→OCR 骨架→路由→确认门四阶段报告；OCR 默认禁用引擎零调用只报 metadata_only 不臆测，启用只接受注入本地引擎；OCR 写意图 blocked_write、execute 须二次确认、问题本身写意图在 OCR 未启用时也不掩盖；流水线 `dispatch_ready` 恒 False，文件版围栏单次读取。附可选脱敏播报稿。
- 播报队列 `SpeechQueue`：critical>high>normal>low、同级 FIFO；入队一律经播报稿重建脱敏（现成稿件也重建）；dedupe_key 幂等、TTL 逻辑时钟过期、满员仅更紧急条目可淘汰最低优先级最旧条目否则拒绝、打断可回队、取消/清空；只排稿不合成语音、不起线程。
- CLI `multimodal.py session|screenshot|speech-queue`（UTF-8，拒绝退出码 2）；`multimodal_status` 新增 voice_session/screenshot_pipeline/speech_queue 口径。手册/quickstart 同步。新增测试 19 例（会话就绪/确认不授权/取消顶替/澄清上限/超时/打断/校验、流水线禁用零调用/写拦截/execute 确认/问题写意图/围栏、队列优先级/去重 TTL/溢出/打断脱敏、CLI subprocess encoding=utf-8）。不启动 Listener/SCM、不发真实请求。

## v0.9 第三轮：安全审计 R7（2026-12-26，零成本、离线）
- 三路独立只读审计 v0.8 收官/v0.9 新模块（A paper_lab，B multimodal deepening，C 集成面 acceptance/doctor/文档），报告 `docs/SECURITY_AUDIT_R7.md`。高危 2、中危 19、低危多项，全部修复，新增回归 77 例（test_security_audit_r7_a 27 / b 30 / c 20）。
- A 路：二次项 DoS 改增量游标/前缀统计/滑动窗口/单调队列（100k 根约 1.6–2.3s）+grid 预算与窗口上限；--candles 生成前上限；inst_id/symbol/params 终端注入与 K 线文件围栏读；RiskLimits 全字段有限区间、价格量级与溢出业务错误、json allow_nan=False；无有效邻居渲染与畸形文件退出码归一；drill 放宽披露、末帧标注、seek 保护、robust 基准非盈利压 watch。
- B 路：播报脱敏 NFKC+同形映射补 is 赋值/Basic/Bearer 冒号/私钥头/空格分组/OTP；dispatch_ready 收窄白名单无参只读、敏感工具需确认、确认词非 awaiting 走澄清；空队列注入保留、播报状态同步、回队不丢条目、超时全入口、时钟不被失败毒化、dedupe 紧急升级、OCR 截断与交易意图不掩盖；confirmed 带 requires_external_approval、CLI cap 与 mock 标注。
- C 路：v0.9 真实探针并入验收既有步（保持 36 项，删 paper_lab/篡改语音确认不再假 PASS）、doctor 新增 paper_lab 检查、REQUIRED_TOOLS 补齐；验收豁免披露 PASS_WITH_WARNINGS；check_docs 项数/子命令真校验；doctor WAL sidecar 报告与 warn 口径变严；审计步措辞诚实化；quickstart critical 退出码 1。
- 行为变化：非法 RiskLimits/symbol/窗口/K 线拒绝；语音派发收窄；验收 verdict 可带警告；doctor warn 变严。残余：版本/基线统一留 v0.9 收官轮、脱敏模式匹配局限、Windows 围栏竞态。不启动 Listener/SCM、不发真实请求。Linux 全量 2261 tests（基线 2184+77，failures=6/errors=99/skipped=10 不变，零新增相关失败），compileall 通过，Windows 复验待连接恢复，预期 2261/2261。

## v0.9 收官（版本 0.9.0 + 整合验收升级，2026-12-26，零成本）
- 版本号统一 0.9.0：`src/xg_platform/__init__.py` `__version__` 唯一版本源，pyproject/README 当前版本/控制台页脚（注入）/doctor/发布包清单同口径；README 测试基线更新为 Linux 2261 tests（Windows 复验待连接恢复，不冒充 Windows 全绿）并补量化模拟实验室/多模态深化能力清单与 R7 索引；CHANGELOG 新增 0.9.0 条目（三轮能力 + 未开启与残余）。
- 整合验收升级 36→39 项：v0.9 探针自既有量化/多模态步拆出独立成步——新增只读检查「量化模拟实验室（纯模拟）」（paper_lab 回放 seek 精确/帧上限、robustness 工作量拒绝、drill 五场景 PASS，合成纸面账户）、「多模态深化（会话/截图/播报）」（语音确认不授权/确认超时丢弃、截图 OCR 禁用零调用且 dispatch 恒 False、播报队列优先级+脱敏）、「安全审计 R7 口径」（高危 2/中危 19/77 例回归与残余、Windows 待复验）；结论行更新 v0.9，文档一致性新增 SECURITY_AUDIT_R7 结构化校验与 README 索引、隔离沙箱同步拷贝 R7 报告。隔离口径不变，不污染真实 data/。
- doctor 同步：安全门新增安全审计 R7（报告残余口径，复用验收结构化校验）；模拟盘实验室 paper_lab 与多模态深化探针此前已接入。偏离默认 warn+修复建议；手册同步验收 39 项与 doctor 检查清单。
- 发布包导出验证：`tools/export_package.py` 导出 `xuangge-ai-platform-0.9.0.zip`（503 文件、zip 2,191,382 字节、sha256 `1ea3699c…20d96`，排除统计全 0）并 verify 清单哈希/排除口径（不含 data/密钥，含 paper_lab/multimodal/acceptance/doctor 源码与 SECURITY_AUDIT_R7 文档），验证后清理 staging 生成物。不启动 Listener/SCM、不发真实请求。Windows 全量复验待连接恢复，预期 2261/2261。

## v1.0 准备第一轮：全平台整合演练（2026-12-26，零成本、离线）
- 新增 `integration_drill` 模块 + CLI `tools/integration_drill.py e2e|fault|checklist|all [--json]`（UTF-8，FAIL 退出码 1、参数非法 2）。全部在临时隔离沙箱运行（复用验收沙箱搭建口径：真实 config/skills/plugins/pipelines+版本文档，data 全新隔离），不污染真实 data/，不启动 Listener/SCM、不发网络请求、不连真实/本地模型、不接真实交易、不读凭据值；报告带 safety 标志且不泄漏沙箱绝对路径。
- 端到端场景演练 6 段：对话（只读执行+审计 id、写意图 blocked_write 拦截文件完好）→自主目标（自分解+自检 PASS、终身预算内）→多智能体协作（研究→执行→审计三段、审计员 safety_supervisor 独立复核 PASS、未启用量化角色 planned_only 只规划不执行）→报告（审批门落盘）→签名备份（verify+restore_drill，不触碰现网）→健康/审计链/控制台聚合（不启动服务）。单段失败如实 FAIL 不拖垮其余段。
- 故障恢复演练 7 段：队列 stale running 回收 failed 未自动重放；目标中断回收 failed+审计事件、新鲜 running 不误伤；备份字节篡改校验拒绝且原备份完好；审计链行篡改哈希检出；损坏数据库 fail-closed 报 issue 不崩溃；篡改备份拒绝恢复且现网未改动；改动文件经签名备份回滚至原哈希且恢复前自动备份生成。
- 演练发现并修复：`data_backup.verify_backup` 篡改压缩流可抛 `zlib.error`（非 OSError）穿透调用方，现归一为 ok=False fail-closed 报告；`_extract_verified` 解压压缩流异常归一为 BackupError。回归覆盖多篡改位置+非 zip 垃圾。
- v1.0 上线清单草案 `docs/V1_LAUNCH_CHECKLIST.md`（由清单数据渲染，文档与数据对照校验）：20 项分 preflight/drill/approval/launch/verify/rollback，状态 draft_not_approved、全部 pending、auto_execute=False、approval_required=True；结构校验强制批准门在 launch 前、必需项齐全（Windows 全量复验/验收/doctor/备份/UNKNOWN 零/演练双项/Cameron 批准及生产 Listener/SCM、真实模型、OKX 实盘、联邦互联各自单独批准/版本统一/发布包/健康复查/回滚双项）、回滚阶段齐全。清单不构成上线批准，v1.0 发布不自动开启任何真实能力。手册/quickstart/验收工具清单同步（验收仍共 39 项，本轮不升版本）。
- 新增测试 9 例（端到端全链路+安全标志+路径不泄漏、故障恢复七段、备份篡改 fail-closed、清单草案校验/篡改拒绝/文档对照、CLI all --json/checklist/markdown/非法模式退出码，subprocess encoding=utf-8、sqlite closing）。Linux 全量 2270 tests（基线 2261+9，failures=6/errors=99/skipped=10 不变，零新增相关失败），compileall 通过，Windows 复验待连接恢复，预期 2270/2270。

## v1.0 准备第二轮：文档与发布完善（2026-12-26，零成本、离线）
- 新增 `documentation` 模块 + CLI `tools/docs_check.py check|generate-api [--json]`（UTF-8，校验失败退出码 1、参数非法 2）。check 真只读静态 AST 分析：手册覆盖 tools/ 全部 37 个 CLI（补齐此前未入手册的 fetch_candles/backtest_report/h2d_acceptance 并标注联网/模拟/隔离口径），204 条 `py tools\x.py` 示例逐条校验工具存在、84 个 --选项与 argparse 声明一致、258 个子命令（含表格备选）与声明/分发一致；README/手册/架构/API/迁移/CHANGELOG 相对链接全校验；架构过期口径拒绝；API 参考新鲜度逐字校验；迁移指南版本/口径校验。generate-api 只原子写 docs/API_REFERENCE.md 并拒绝符号链接。
- 架构文档 `docs/ARCHITECTURE.md` 由第一阶段基线重写为当前口径：设计原则、交互/编排/安全/记忆知识/工具/存储分层、数据流、模块地图、未开启与残余；README 与手册新增架构/API/迁移入口。
- API 参考 `docs/API_REFERENCE.md` 由源码 AST 确定性生成（125 个公开模块、434 个公开类、387 个公开函数，含类公开方法名；私有模块不收录），无时间戳可复现，docs_check 防漂移。
- 迁移/升级指南 `docs/MIGRATION_GUIDE.md`：通用升级流程（停进程→升级前备份→保留 data/→逐级升级→doctor/acceptance/docs_check 验证→回滚，UNKNOWN 绝不自动重放）、0.2→0.9 逐版数据兼容与行为变化（备份签名与 --allow-unsigned-legacy、技能重新 enable、终身预算、联邦检查点、知识版本、规则链、市场不自动下载等）、兼容矩阵与验证回滚清单、Windows 复验口径。
- 集成同步：验收 check_docs 并入文档全校验且 REQUIRED_TOOLS 扩至 37，隔离沙箱拷贝架构/API/迁移文档；doctor 必需路径新增三份文档；quickstart 命令目录新增 docs_check；README 测试基线更新 Linux 2284（Windows 待复验）。新增测试 14 例（手册全覆盖/坏选项子命令/未文档化工具、API 覆盖/新鲜度/原子写与链接拒绝、架构迁移口径、坏链与漂移检出、CLI check/generate-api/非法退出码，subprocess encoding=utf-8）。不启动 Listener/SCM、不发真实请求。Linux 全量 2284 tests（基线 2270+14，failures=6/errors=99/skipped=10 不变，零新增相关失败），compileall 通过，Windows 复验待连接恢复，预期 2284/2284。

## v1.0 准备第三轮：安全审计 R8 全平台终审（2026-12-26，零成本、离线）
- 三路独立只读审计 integration_drill/documentation/全平台残余（R1–R7 逐项复核），报告 `docs/SECURITY_AUDIT_R8.md`。高危 7、中危 22、低危多项，全部修复，新增回归 69 例（test_security_audit_r8_a 26 / b 26 / c 17）。
- A 路：沙箱拷贝拒链接/junction+大小数量上限+有界流拷贝（acceptance 共用处统一修）；工具读根参数化透传沙箱根（XG_PROJECT_READ_ROOT 构造方给值，哨兵实测真实 data 不可见）；setup 失败进 FAIL 报告、detail 脱敏（bidi/密钥/多路径）、整体 deadline、磁盘 caveat 降 PASS_WITH_WARNINGS、沙箱 config 收紧、清单校验全函数+render 转义、回滚证据收紧、清理 caveat；验收并入 drill 独立探针、production_started 改未实测口径。
- B 路：文档围栏限长读（FIFO/设备/链接拒绝，doctor 同步）、链接线性扫描防 ReDoS、API 生成默认值脱敏+docstring 转义、坏模块不 fail-open、手册示例绕过封堵（python/斜杠/短选项/字面量兜底删除，计数 205/85/271 全过）、链接围栏+锚点、README/CHANGELOG 版本校验、write TOCTOU/junction 复检、错根 generate 拒绝、problems 清洗+文档密钥扫描、总量预算。
- C 路：发布包文本密钥形态扫描（真实树零误报）+sidecar O_EXCL 拒链接、verify_package zip bomb 上限流式哈希、write_approval 祖先链接拒绝+execute 落点复核、SQLite 只读 URI 全仓转义 16 处、code_sandbox 默认不执行+流式限长读、审计链覆盖明示、播报脱敏补 secret key/mnemonic/pin、h2d UTF-8。
- 行为变化：沙箱/演练工具只读沙箱根、演练 verdict 可带警告、文档校验更严、API 签名默认值渲染 =…、发布包密钥文本排除、写批准祖先链接拒绝、沙箱默认 not_enabled。残余：Windows 实机未验、密钥形态扫描非完备、standard 技能默认启用待拍板、now 注入/审计 status 字段等历轮残余口径如实。不启动 Listener/SCM、不发真实请求。Linux 全量 2353 tests（基线 2284+69，failures=6/errors=99/skipped=10 不变，零新增相关失败），compileall 通过，Windows 复验待连接恢复，预期 2353/2353。

## v1.0 收官准备（版本 1.0.0 候选 + 整合验收升级，2026-12-26，零成本）
- 版本号统一 1.0.0 候选：`src/xg_platform/__init__.py` `__version__` 唯一版本源，pyproject/README 当前版本/控制台页脚（注入）/doctor/发布包清单同口径；README/CHANGELOG/架构/迁移指南/上线清单全标注候选版，正式发布须 Cameron 批准+Windows 复验。README 测试基线更新为 Linux 2353 tests（Windows 复验待连接恢复，预期 2353/2353，不冒充 Windows 全绿）并补整合演练/文档完善能力清单；CHANGELOG 新增 1.0.0 候选条目（整合演练/文档完善/R8 终审 + 未开启与残余），原「未发布」节并入本版。
- 整合验收升级 39→42 项：新增只读检查「全平台整合演练（隔离离线）」（真实端到端 6/6+故障恢复 7/7 演练、safety 标志、清单草案不构成上线批准）、「文档完整性（只读校验）」（6 份文档/手册示例 205 条/链接/API 新鲜度/迁移 0.2→1.0 全校验）、「安全审计 R8 口径」（高危 7/中危 22/69 例回归与残余、Windows 待复验）；结论行更新 v1.0 候选，文档一致性新增 SECURITY_AUDIT_R8 结构化校验与 README 索引、隔离沙箱同步拷贝 R8 报告与上线清单。隔离口径不变，不污染真实 data/。
- doctor 同步：安全门新增全平台整合演练（清单草案只读校验+文档对照，不跑演练）、文档完整性（静态只读全校验）、安全审计 R8（报告残余口径）三项检查，偏离默认 warn+修复建议；手册同步验收 42 项与 doctor 检查清单；迁移指南补 1.0 候选章节，文档校验迁移版本覆盖扩至 1.0，API 参考重新生成。
- 发布包导出验证：`tools/export_package.py` 导出 `xuangge-ai-platform-1.0.0.zip`（516 文件、zip 2,328,439 字节、sha256 `f2f34053…5e5e0a`，排除统计全 0）并 verify 清单哈希/排除口径（不含 data/密钥，含 integration_drill/documentation/acceptance/doctor 源码与 SECURITY_AUDIT_R8/V1_LAUNCH_CHECKLIST/API_REFERENCE/MIGRATION_GUIDE 文档），验证后清理 staging 生成物。不启动 Listener/SCM、不发真实请求。Windows 全量复验待连接恢复，预期 2353/2353；正式发布须 Cameron 批准。

## v1.0.0 正式发布（2026-12-27，零成本）
- Cameron 批准正式发布并推 GitHub（「你看着办」，2026-12-27）。v0.6–v1.0 已于 2026-12-27 12:35 同步到 Cameron 电脑并 Windows 复验通过：全量 2353 passed、9 skipped，整合验收 42/42 PASS。
- 文档去「候选」标注：README/CHANGELOG/架构/迁移指南/上线清单/用户手册/API 参考与 acceptance/doctor/integration_drill 措辞统一为 1.0.0 正式版（2026-12-27 发布），测试断言同步；历史轮次记录与审计报告 R5–R8 的当时口径保留为历史记录，验收探针详情更新为 Windows 已复验。
- 安全门不变：生产 Listener/SCM、真实远程模型/API key、联邦互联、OKX 实盘仍未开启，各自须 Cameron 单独批准；v1.0 发布不自动开启任何一项。

## v1.1 第一轮：日常实用化（2026-12-27，零成本、离线）
- 新增 `daily_utility` 模块 + CLI `tools/daily.py templates|template|template-add|template-remove|briefing [--json]`（UTF-8，参数非法退出码 2）。快捷任务模板库：内置 14 个常用模板（晨间简报/巡检/健康/状态/周报/结构/代码搜索/文档摘要/知识检索/目标/队列/审批/备份/报告）+ 自定义模板（`data/task_templates.json`，显式添加/删除、原子写、数量/大小有界、拒符号链接、内置不可删不可冒充）；一键参数化渲染只生成任务文本+路由预览（复用 route_task 只读分类），`dispatch_ready` 恒 False 永不派发，参数严格校验（类型/范围/选项/长度/控制双向字符/路径穿越与密钥类路径/未知缺必填 fail-closed），报告/写意图标 requires_approval，执行仍走对话入口安全门。
- 晨间简报生成器：离线只读聚合健康/告警/待审批/队列/自主目标/今日昨日任务/调度心跳+确定性今日建议，结构化数据+Markdown（用户文本转义防注入），`--save` 显式落盘 `data/reports/morning-briefing-<日期>.md`（拒链接、原子写）；数据源三态诚实标注 ok/uninitialized（尚无记录，空状态明说暂无）/unavailable（损坏不可读，数值 None 不编造）；不确认告警、不做审批、不推进队列/目标。
- 控制台首页数据真实化复核：collect_overview 新增 briefing/templates 与 tasks/goals/memory 状态三态；今日完成/进行中/长期记忆数据源 unavailable 时给 None（页面显示 `-`，不再伪装 0），uninitialized 给 0 并标注；最近任务/工作台任务/目标/记忆空状态区分「暂无」与「不可读」，KPI/我的页同口径；首页新增晨间简报卡，发布任务页新增快捷模板列表（点选填入对话框不自动发送，必填参数留占位待改）。
- 集成同步：验收控制台聚合步并入 daily_utility 探针（保持 42 项，模板不派发/路径穿越拒绝/报告需审批/简报三态），REQUIRED_TOOLS 扩至 38；doctor 新增「日常实用化（模板/简报）」检查；手册新增日常实用化节+速查表、quickstart 命令目录、README 能力清单、CHANGELOG 未发布条目、API 参考重新生成（docs_check 38/38 工具、214 示例通过）。版本保持 1.0.0（v1.1 开发中，收官再升版）。不启动 Listener/SCM、不发真实请求、不接真实模型/key/实盘。
- 新增测试 14 例（模板目录/渲染/参数拒绝/报告需审批/自定义生命周期/损坏与冒充 fail-closed、简报真实聚合/空状态/损坏库 unavailable、首页三态与损坏库 None、CLI templates/template/briefing/非法退出码 2，subprocess encoding=utf-8、sqlite closing）。Linux 全量 2367 tests（基线 2353+14，failures=6/errors=99/skipped=10 既有 Windows 依赖区口径，零新增相关失败；中途一例页面 `src=` 字面量误触零外部资源断言已改名修复），compileall/docs_check 通过。

## v1.1 第二轮：本地模型实用化（Ollama 零成本，2026-12-27）
- 新增 `local_model_utility` 模块 + `tools/model.py` 新子命令 `ollama-doctor|ollama-template|ollama-usage|ollama-feedback`（UTF-8，未就绪/降级退出码 3、参数非法 2）。一键体检：PATH 检测 ollama 程序（不执行它）、回环端点核对、显式 `--enable-local` 才探测连通与模型是否拉取；未装/未启动/未拉模型给明确手动指引（自行 ollama.com 安装、手动 `ollama pull`），绝不自动安装、不下载、不发远程请求，默认连回环也不连。
- 任务模板四件套（摘要/改写/分类/代码解释）：默认 Mock 确定性降级标注来源（改写 Mock 诚实返回原文、分类关键词打分、代码解释 AST 静态解析不执行代码），显式启用才连本机回环、失败回退 Mock，输入定界+脱敏、输出脱敏限长，分类结果须落在候选标签内否则回退，模型输出永不构成授权。
- 用量与质量反馈：`ModelUsageStore` 本地 SQLite（`data/local_model_usage.sqlite3`）只记元数据（模板/来源/模型/降级/字数/耗时）不存原文，`ollama-usage` 统计次数/降级率/平均耗时/平均分（空库诚实报零），`ollama-feedback` 1–5 分+有界脱敏备注，拒符号链接库路径。
- 集成同步：验收 Ollama 步并入实用化探针（保持 42 项），doctor 新增「本地模型实用化（体检/模板/用量）」检查；手册模型节+速查表、quickstart 命令目录、README 能力清单、CHANGELOG 未发布条目、API 参考重新生成（docs_check 38/38 工具、222 示例通过）。版本保持 1.0.0（v1.1 开发中）。
- 新增测试 15 例（体检五态与指引/默认零连接、模板 Mock 四件与真模型假 transport/标签越界回退/失败回退/参数拒绝、用量反馈统计与原文不入库/备注脱敏、CLI doctor/template/usage/feedback 退出码，subprocess encoding=utf-8、sqlite closing）。Linux 全量 2382 tests（基线 2367+15，failures=6/errors=99/skipped=10 既有 Windows 依赖区口径，零新增相关失败），compileall/docs_check 通过。不启动 Listener/SCM、不发真实远程请求、不接真实 key/实盘。

## 安全审计 R9 修复轮（v1.1 实用化审计，2026-12-27，零成本、离线）
- 三路独立只读审计 daily_utility/local_model_utility/集成面，报告 `docs/SECURITY_AUDIT_R9.md`。高危 2（探针只测子集、docs 能力宣称零校验）、中危 14（A6+B4+C4）、低危多项，全部 fail-closed 修复，新增回归 45 例（test_security_audit_r9_a 17 / b 17 / c 11）。
- A 路：简报假零/少报修（告警/审批 COUNT(*) 与 recent 分离、截断明示、不可读 None+unavailable、调度 unavailable、控制台 KPI 同口径）；聚合层密钥/路径脱敏+落盘再扫；Markdown 全插值转义+ANSI 剥离+CLI sanitize；模板单遍渲染+参数禁花括号/URL/指令前缀+非只读路由标需审批；路径组件级黑名单（隐藏/密钥 token/后缀/ADS/保留名）；模板文件 stat 限长读+深嵌套转 DailyUtilityError；链接 DB/data_dir 拒绝、tmp 唯一名、status 归并封顶、ro timeout、description 同口径。
- B 路：Mock code-explain MemoryError/RecursionError 转解析失败；标签/语气先脱敏进定界 JSON、分类回显脱敏；用量库父链拒链接+表结构指纹+stats mode=ro 不写盘+CLI sqlite 错误退出码 2；redact 补 password is/Authorization Basic/Digest；超长参数先限长、记录失败不吞回复、体检 ready 三齐口径、未分类标注。
- C 路：探针种子库简报数字对账+内置精确 14+custom_error+四模板各一例+用量原文不入库（措辞与实测一致、明示未测真实 Ollama）；documentation REQUIRED_MODULES 能力宣称校验+catalog 参数层复用+choices/模板 id 校验+参考式链接/href 围栏+API 生成脱敏扫描拒绝落盘；doctor 两新检查升 fail+必需路径/自定义模板/用量库只读检查，验收 doctor warn 进 caveats；KPI goals 真总数、模板失败前端诚实。
- 集成同步：验收 R8/R9 报告口径合并步（保持 42 项）、check_docs R9 结构校验、doctor R9 报告检查；README/手册/CHANGELOG 同步，API 参考重新生成，docs_check 通过（38/38 工具、222 示例）。版本保持 1.0.0（v1.1 开发中），GitHub 不推（待推清单含 v1.1 前两轮+本轮）。不启动 Listener/SCM、不发真实请求、不接真实 key/实盘。
- Linux 全量 2427 tests（基线 2382+45，failures=6/errors=99/skipped=10 既有 Windows 依赖区口径，零新增相关失败），compileall 通过。Windows 全量 2427 tests OK（skipped=9），验收 PASS 42/FAIL 0（2026-12-27 复验，23 文件 hash 逐个一致）。

## v1.1.0 收官（2026-12-27，零成本）
- 版本统一 1.1.0（`__version__` 唯一版本源，pyproject/README/CHANGELOG/架构/迁移指南/上线清单/控制台页脚/doctor/发布包同口径）；README/CHANGELOG 基线 2427 tests，Windows 复验如实标注。历史轮次与审计报告当时口径保留。
- 整合验收 42→45 项：R8 恢复独立成步，新增只读检查「日常实用化（模板/简报）」（模板只渲染不派发、简报种子库数字对账、三态诚实）、「本地模型实用化（体检/模板/用量）」（默认不连回环、Mock 标注、未测真实 Ollama）、「安全审计 R9 口径」（高危 2/中危 14、45 例回归，只核报告结构未重跑审计）；结论行更新 v1.1 正式版。doctor 同步三项检查（日常/本地模型核验失败记 fail，R9 只核报告结构），手册共 45 项，迁移指南补 1.1 章节且文档校验迁移覆盖扩至 1.1，API 参考重新生成。
- Linux 全量 2427 tests（failures=6/errors=99/skipped=10 既有 Windows 依赖区口径，零新增相关失败），compileall/docs_check 通过。不启动 Listener/SCM、不发真实请求、不接真实模型/key/实盘；GitHub 待 Cameron 批准后推送（manifest 已备）。
