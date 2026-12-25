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
