# H-02 SCM Service Host 与独立 Guardian 设计草案（审计修订版）

> Architecture authority (2026-12-19): This file contains Guardian SCM/OS security design details. Process boundaries, sole resource ownership, Gateway data-only IPC and migration priority are governed by H2C_GUARDIAN_GATEWAY_OWNERSHIP_DECISION.md. If they conflict, the H2-C decision prevails. This file remains DESIGN ONLY; it does not mean SCM/Win32 is implemented or accepted.

> **???????2026-12-19??** ??? Guardian SCM/OS ?????????????????? owner?Gateway ? IPC ??????????? `H2C_GUARDIAN_GATEWAY_OWNERSHIP_DECISION.md` ????????????????? H2-C ????????? DESIGN ONLY???? SCM/Win32 ???????

状态：DESIGN REVISION；仅设计，不代表实现或验收通过。未安装服务、未启用真实 Worker、未修改系统 ACL。

## 1. 进程与资源所有权

- Guardian 是 Worker、Job Object、Pipe、OVERLAPPED 状态和原生句柄的唯一 OS 资源所有者。
- Gateway 负责策略、审批、请求编排与审计，不持有 Worker/Job/Worker Pipe 原生句柄。
- Worker 仅接受静态 Handler ID 和受限 JSON，不接收密钥、任意命令或任意模块名。
- Guardian 与 Gateway 使用不同服务 SID；Worker Pipe 的服务端身份锚定 Guardian SID，而非 Gateway SID。

## 2. 必须关闭 CreateProcess → Job 接管崩溃窗口

**禁止采用“先普通 CreateProcess(CREATE_SUSPENDED)，再 AssignProcessToJobObject”的两步方案作为生产安全边界。** Guardian 在两步之间崩溃会留下尚未加入 Job 的挂起进程；关闭普通 process/thread handle 不会自动终止它。

优先方案：Guardian 先创建带 JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE 的 Job，再通过 STARTUPINFOEX 的 PROC_THREAD_ATTRIBUTE_JOB_LIST 将该 Job 纳入 CreateProcessW 的原子创建属性列表，同时使用 CREATE_SUSPENDED。只有 CreateProcessW 成功返回且创建契约证明子进程从诞生起就在该 Job 中，才登记为已受保护 Worker。随后仍需查询 Job membership/active process 状态作为独立验证；验证失败立即终止并隔离。

实现前必须确认目标 Windows 版本支持该属性、Job 限制兼容性及嵌套 Job 约束；若不支持，不得静默退回两步方案。应改用受信任的独立创建监督器/预先持有的 Job 创建机制，并证明其崩溃窗口已闭合，否则生产 Worker 启动保持禁用。

强制故障注入：在 CreateProcessW 成功返回后、Guardian 写入任何内存/持久记录前立即强杀 Guardian；验证子进程已处于 KILL_ON_JOB_CLOSE Job 并被系统终止。再覆盖创建 API 返回异常、Job 属性设置失败、CreateProcess 失败和 membership 查询失败。

## 3. 持久审计、幂等与租约

Guardian 需要独立持久存储，不得仅依赖内存 GuardianRecord。每条记录至少包含 request_id（全局唯一约束）、Gateway service identity、handler_id、参数摘要、策略/授权票据摘要、协议版本、创建/启动/终态时间、资源阶段与回收确认位；不存原始密钥和敏感参数。

- PREPARED：请求和参数摘要已原子提交，但尚未创建 Worker。
- CONTAINED：Worker 已由原子 Job 创建属性证明纳入 Job，PID/句柄归属已登记。
- AUTHORIZED：服务间票据验证并原子标记单次消费。
- STARTED：先持久提交并完成所需 flush，再允许 Worker 接收业务输入。
- TERMINAL：结果摘要与执行状态持久提交。
- CLOSED：OS 终止与全部资源关闭逐项确认后提交。
- 任意崩溃恢复无法证明资源状态时写入/保持 UNKNOWN_QUARANTINED，不得释放容量或重放 Handler。

request_id 使用唯一索引，重复请求只返回已有状态，绝不重新执行。持久化提交失败时不 Resume、不发送业务请求。数据库损坏、回滚、磁盘满、flush 错误均 fail closed；恢复时先盘点 OS 进程/Job/句柄可观测状态，再恢复接单。

Gateway 心跳使用有界租约（租约长度、心跳周期、时钟漂移容差均配置并写入审计）；租约过期后 Guardian 停止该 Gateway 会话下的 Worker。租约不能替代 OS 进程身份验证。使用单调时钟判断本机租约，墙上时钟仅用于审计展示。

## 4. Gateway → Guardian 授权协议

Gateway 的布尔值或普通 JSON approved=true 不构成审批。Gateway 与 Guardian 使用受保护本地 IPC、双向服务 SID/PID 校验和协议版本协商。授权票据至少绑定 request_id、Gateway PID 与服务 SID、handler_id、capability、规范化参数 SHA-256、审批策略版本/策略指纹、签发时间、过期时间、随机唯一 nonce 和单次消费标识。

票据必须由 Guardian 可验证的受信任签发机制认证（例如独立密钥保护下的 HMAC/签名）；密钥不得交给 Worker，且必须定义轮换、权限、审计和重启恢复。Guardian 原子验证并消费 nonce；过期、改参、跨调用方、重放或协议降级一律拒绝。Gateway 与 Guardian 不共享可由普通同权限进程读取的明文密钥。

## 5. Guardian 崩溃与重启恢复

KILL_ON_JOB_CLOSE 仅保护已成功纳入 Job 的 Worker；它不自动恢复持久状态。Guardian 重启必须停止接单并进入 RECOVERY_ONLY；读取最后一致性持久记录并验证 schema/版本/校验和；对所有非 CLOSED request 执行 OS 对账；不能将 PID 不存在直接视为句柄已释放，也不能仅凭 PID 重用/退出码推断旧资源状态。只有确认旧 Job/Worker 已消失且资源关闭状态可信，才释放容量；无法确认时保持 UNKNOWN_QUARANTINED 并要求人工诊断。旧 request_id 永不重放；新请求必须使用新 ID 与新票据。系统重启、Guardian 强制终止、Gateway 单独崩溃、IPC 断连、租约超时、持久库损坏均有独立恢复用例。

## 6. 服务安装、升级和身份生命周期

定义 Guardian/Gateway 服务账户最小权限、服务 SID、可执行文件及父目录 ACL、配置/授权材料 ACL、SCM recovery actions、停止超时、升级/回滚、协议版本协商、服务 SID 变化、授权密钥轮换和审计保留策略。安装/升级操作单独审批；生产服务默认不安装、不启动。

## 7. 状态机与资源不变量

PREPARED → CONTAINED → AUTHORIZED → STARTED → COMPLETING → TERMINATION_CONFIRMED → RESOURCES_CLOSED → CLOSED。

任何阶段失败转入 ABORTING；无法确认终止或任一资源释放转入 UNKNOWN_QUARANTINED。每个原生资源在创建成功的瞬间必须有唯一 owner；owner 记录在任何可能抛异常的后续步骤之前建立。清理步骤逐项确认、可重试、幂等；已确认关闭的资源不得再次关闭；未确认的资源不得丢弃引用。Handler 执行结果与资源回收结果分开记录。

## 8. M-01 部分创建与回滚契约

每个 factory 必须返回明确 ownership object 或结构化 partial result，明确每个已创建资源及其 owner。若 factory 在资源创建后抛异常，必须通过异常携带 partial result，或由 factory 内部完成可查询、可重试的回收；不得只返回普通异常而隐藏已创建原生句柄。

必须覆盖 CreateProcess 成功但封装/标准流建立失败；畸形 process result、缺失句柄、重复/相等 process/thread handle；PID 重复但新 process 已创建；Job 创建后包装/注册失败、无效或重复 Job handle；AssignJob 失败、membership 查询失败；Pipe 创建后 connection 构造失败；Resume、Connect、Handshake、审计提交任一步失败；Terminate、Wait、Query、Disconnect、CancelIoEx、CloseHandle 各步骤失败；Guardian 在每个 ownership transfer/持久提交边界崩溃。

所有故障断言：资源唯一 owner、清理失败仍保留引用并进入隔离队列、重试只处理未确认步骤、不会重复执行 Handler、容量只在全部资源确认关闭后释放。

## 9. 验收阶段

- H2-A：本设计修订经独立评审通过。
- H2-B：Fake API 故障注入与持久化/幂等状态机测试。
- H2-C：隔离 Windows 测试机上的 SCM Guardian 原型；安装前单独授权。
- H2-D：真实服务 SID、DACL、原子 Job 创建、双向身份认证、Guardian 崩溃与系统重启现场验收。
- H2-E：聊天5独立只读复验。Fake 测试不能替代真实 Win32/SCM 证据。

生产门槛未全部满足前，不安装/启动服务、不注册生产 Handler、不开放公网、不接真实 API/凭据、不启用 Make 执行或交易。
