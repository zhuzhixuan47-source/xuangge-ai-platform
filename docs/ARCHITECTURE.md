# 总体架构（第一阶段基线）

## 分层
- 交互层：统一控制台 / ChatGPT 指挥入口（后续接入）。
- 编排层：总指挥、任务拆解、依赖关系、超时、重试和状态恢复。
- 模型适配层：统一 Provider 协议、模型配置、调用预算；当前仅离线 Mock。
- 智能体层：全球情报、量化研究、研发工程、电脑自动化、商业运营。
- 安全层：权限策略、审批门、敏感信息脱敏、审计、紧急停止。
- 记忆层：SQLite 项目共享记忆；短期任务上下文和知识文档索引后续扩展。
- 工具层：文件、浏览器、代码执行、数据源和外部服务适配器（后续接入）。
- 存储层：本地 JSON/SQLite；稳定后再评估 PostgreSQL、向量数据库与 Redis。

## 调度原则
1. 总指挥只负责路由与汇总，不绕过安全监督。
2. 专业智能体只能声明所需能力，不能自行扩大权限。
3. 每个任务具有唯一 ID、状态、创建时间、输入摘要、执行记录和结果摘要。
4. 默认失败关闭：权限不明、依赖缺失、数据过期或校验失败时停止。
5. 模型调用与工具执行分离；模型输出不等于已执行动作。
6. 可重试任务必须幂等或具备去重键。
7. 模型调用必须受请求预算、输入长度和输出长度限制；真实模型接入前必须单独审批。

## 数据流
用户目标 -> 总指挥任务服务 -> 规则路由 -> 安全策略 -> 离线模型规划辅助 -> 任务登记与审计 -> 返回规划结果。
实际工具执行链路尚未实现；高风险动作必须人工明确批准，模型输出不能代替批准。

## 当前实现
0.1.0-dev 已实现静态角色注册、规则路由预览、安全策略、任务存储与审计、SQLite 共享记忆、只读查询 CLI、低风险任务登记 CLI、离线模型 Provider 协议、Mock Provider 和总指挥服务整合。尚未实现真实模型 API、HTTP API、GUI、MCP 客户端、向量检索或后台常驻服务。

## Shared memory access control
- `ProjectMemory` is the SQLite persistence layer; `SharedMemoryService` is the role-aware access layer.
- Access is denied by default for unknown or disabled agents.
- `memory.read` and `memory.write` must be explicitly present in the enabled agent's registry permissions.
- Current grants: commander read/write; safety supervisor read-only; specialists remain disabled and have no memory grants.
- Entries retain source provenance. There is no automatic ingestion of chat history, credentials, or account data.

## Commander memory retrieval flow
1. Task submission is evaluated by the existing policy and router.
2. Only an approved, planning-only task may request memory through the commander's `memory.read` grant.
3. Up to five matching entries are returned with ID, category, bounded content, and source provenance.
4. The same context is passed to `AgentRequest` and included in the planning-only model prompt.
5. High-risk, unknown-action, or disabled-agent paths do not retrieve memory. No chat history is ingested automatically.


## OpenAI adapter preparation (offline only)
- `openai_adapter.py` validates the exact official HTTPS API origin and a local model allowlist, then builds a Responses API request plan.
- It does not read credentials or environment variables, create a network connection, or send requests. `send()` is hard-disabled.
- Request planning is not an API call and does not incur API usage. Real transport requires separate approval and an independent credential/egress/budget design.
