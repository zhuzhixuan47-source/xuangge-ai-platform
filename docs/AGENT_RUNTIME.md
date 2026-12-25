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
