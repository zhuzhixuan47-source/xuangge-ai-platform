# 离线模型网关（第二阶段 2.1a）

日期：2026-12-18
状态：已实现并通过离线测试；尚未接入总指挥生产链路，也没有真实模型传输。

## 实现

新增：
- `src/xg_platform/offline_model_gateway.py`
- `tests/test_offline_model_gateway.py`

网关组合现有 Mock Provider、ProviderManager、费用预留账本和故障分类器。

## 安全约束

- 构造时只接受精确的 `MockProvider` 类型；拒绝自定义 Provider 和 Mock 子类，防止通过覆写 generate 注入外部行为。
- 不导入 HTTP 客户端，不读取环境变量或凭据，不创建 DNS/socket/网络连接。
- 先按最大输入/输出 Token 预留费用，再调用 Mock Provider。
- 预算不足、输入过长、非法 Token 数和并发槽耗尽时，不调用 Provider。
- 限制每个网关实例的请求启动次数、并发数和输入字符数。
- 只有确认是本地 Mock 调用失败时才释放预留；费用结算失败则保留 pending 记录，供检查，避免静默丢失账务状态。
- 超时/429/5xx 等故障分类仍不允许自动重试。

## 测试

新增测试 **10/10 通过**，覆盖：
1. 预留先于 Provider 调用、成功后结算。
2. 单次预算不足时 Provider 零调用。
3. 输入长度限制。
4. 请求次数限制。
5. 模拟超时分类及不重试。
6. 账务结算异常保留 pending。
7. 并发上限。
8. 拒绝非 Mock Provider。
9. 拒绝 Mock 子类。
10. 非法 Token 用量在预留前拒绝。

全平台回归测试：**109/109 通过**；新增文件编译检查通过。

## 明确限制

- 这是离线 Mock 网关，不是真实模型 API 网关。
- 未连接 CommanderService 或 AgentRuntime，当前不会改变现有任务执行路径。
- Token 用量来自显式测试输入，不是 tokenizer 计算结果。
- 当前并发限制只保护单个网关实例，不是跨进程/跨机器全局限制。
- 超时目前只做故障分类，不是 HTTP 传输超时控制；真实 transport 必须另行设计连接/读取超时、幂等与费用结算。
- 没有配置真实 API 费用上限，没有访问密钥，没有产生 API 费用。

下一步：在不启用网络的前提下，把网关作为可选规划服务接入 CommanderService 的测试环境，验证预算拒绝不会触发模型或工具执行；生产默认仍使用 Mock。


## CommanderService 测试路径接入（2026-12-18）

- `CommanderService` 增加可选 `offline_gateway` 注入；默认不传时，旧有 Mock Provider 路径保持不变。
- 注入离线网关后，必须显式提供 `GatewayTestFixture`（最大输入/输出 Token 数及模拟 usage）；没有 fixture 时 fail closed，不回退到未计费 Provider。
- 只有低风险规划路径会尝试模型辅助；高风险/未知动作仍在模型调用前被策略拦截。
- 模型结果标记 `execution_authorized=False`；模拟费用与账本请求 ID 返回给调用方；不会启动任务执行或工具调用。
- 新增 CommanderService 集成测试 4 项：成功路径、缺少 fixture 拒绝、预算不足零 Provider 调用、高风险任务零调用。
- 离线网关专项 10/10、CommanderService 专项 13/13；平台完整测试 **113/113 通过**。

此接入只用于显式注入的测试/规划环境，不改变默认服务配置；没有真实模型网络、真实 Token 计量、凭据读取或 API 费用。


## 2.1d 持久化请求配额与账本并发保护（2026-12-18）

- 在 SQLite 新增 gateway_request_usage 表，以 UTC 日期为窗口持久化每日请求数；重启或重新创建网关后继续累计，UTC 新的一天自动切换窗口。
- 通过 SQLite BEGIN IMMEDIATE + UPSERT 原子增加请求槽，跨线程/跨 CostLedger 实例竞争时不会超过每日上限。
- 网关顺序：先预留费用，再原子消耗请求槽，之后才允许调用 Mock Provider。请求槽不足时会将尚未发送的费用预留标记为 released；Provider 调用次数为 0。请求尝试一旦占用请求槽，即使离线 Mock 失败也计入当日请求额度，避免反复失败无限尝试。
- 新增测试：账本重开后配额保留、UTC 日界重置、12 线程争抢 3 个槽只有 3 次成功、旧版 SQLite schema 自动迁移、新网关实例继承原配额。
- 修复测试过程中发现的导入错误和 Windows SQLite 测试连接未关闭问题。
- 编译检查通过；平台完整测试 **119/119 通过**。
- 静态网络隔离复核：费用账本与离线网关模块未导入 HTTP 客户端、socket、urllib、requests 或 subprocess；没有环境变量/凭据读取路径。此项仅为静态检查，不等于操作系统级网络沙箱。
- 仍需注意：请求配额是每日 UTC 计数；不同网关若使用不同 SQLite 文件，不共享配额。部署时必须为同一费用/请求预算使用同一个受保护账本文件。当前仍只接受精确 MockProvider，不能调用真实模型。

下一步：检查 SQLite 数据库文件权限、备份与恢复后的配额一致性；将请求额度与费用额度的配置指纹纳入审计；再设计工具网关的 capability allowlist、审批票据、幂等执行记录和回滚策略。真实 API/凭据/网络仍关闭。
