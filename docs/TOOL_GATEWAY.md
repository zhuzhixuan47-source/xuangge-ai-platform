# 只读工具网关（阶段 2.3）

当前版本只提供授权与调用框架，不包含生产工具 Handler。

## 安全机制

- 工具必须显式注册，未知工具默认拒绝。
- 当前仅接受 risk=read_only。
- 智能体必须 enabled 且持有工具所需 capability。
- 输入对象必须严格匹配工具 schema；字符串参数上限 4096 字符。
- 审批票据绑定智能体、工具、能力和参数 SHA-256 摘要；进程内登记、单次使用，拒绝伪造、篡改和重放。
- 输出必须为文本并受每工具字符上限约束。
- 审计记录不保存原始参数或输出正文，也不保存异常消息。

## 明确限制

- 目前没有生产 Handler，不连接文件系统、Desktop Commander、shell、MCP 或网络。
- 票据仅进程内有效，重启即失效；尚未加入 TTL。
- timeout_seconds 当前为元数据，不是强制中断机制；正式接入前必须用隔离进程/任务执行器实现硬超时。
- 审计数据库写入失败时当前调用可能已执行但无法返回完整审计保证；正式接入前必须改为先写入 started 记录，写入失败不执行 Handler，执行后再记录最终状态。
- 任何写入、删除、外发、账户、付款、交易、公开部署动作均不在此网关范围。

完整进展与风险见 PHASE2_PLAN.md。


## 2.3b 安全增量

- 审批票据默认 60 秒过期（1–3600 秒可配置），且只在当前进程有效、仅能使用一次。
- 调用前必须成功写入 SQLite 的 `started` 审计行；审计库不可写时不调用 Handler。完成后更新结束时间、状态与输出长度。
- 完成状态更新失败时保留 started 记录并抛出 `ToolAuditError`，表示结果需人工/恢复流程对账。
- 审计不存原始参数、输出正文或异常消息。
- 尚未实现强制超时/进程隔离；`timeout_seconds` 目前不是硬中断保证。生产 Handler 仍为空。


审计完成阶段也已故障注入验证：若 Handler 执行后，审计完成更新失败，调用返回 ToolAuditError，且 started 行保留用于对账；不会返回伪成功。

## Trusted agent identity and permissions

- `ToolGateway` now requires a trusted `agents` mapping at construction. The mapping must contain validated `Agent` objects keyed by their own IDs; production application code must inject this mapping from the server-side registry loader.
- `issue_approval()` and `invoke()` accept only the agent ID as identity input. They no longer accept caller-supplied `enabled` or `permissions` values.
- The gateway resolves the current agent record internally at both approval and invocation time. Disabled agents and missing capabilities are denied; permission revocation after ticket issuance is rechecked at invocation.
- This is an application trust boundary, not an authentication mechanism by itself. Any future HTTP/MCP adapter must derive the agent ID from a server-authenticated principal and must never forward an arbitrary client-provided agent ID as trusted identity.



## Trusted registry immutability (M-12)

- The gateway copies the trusted agent registry, tool specs, and handler map at construction and exposes read-only mapping views. ToolSpec input schemas are copied and frozen too, so caller-owned dictionaries cannot mutate the authorization or dispatch configuration after registration.
- Permission refresh uses the private `_replace_agent_registry()` seam; only trusted server-side control-plane code may call it. The ToolGateway object itself must never be exposed to untrusted agents, plugins, or request clients.
- This is an in-process integrity guard, not a sandbox against hostile Python code with arbitrary introspection or process-memory access. Production transport must authenticate callers outside the gateway and keep the gateway reference private.


## 2026-12-18 integrated isolated execution (supersedes earlier timeout limitation)

- ToolGateway now accepts only trusted HandlerRef registrations, not in-process callable handlers. The registry is copied into an immutable mapping; callers cannot supply module paths or executable code at invocation time.
- Each invocation writes a durable started audit row before starting a Worker. Audit-start failure blocks process creation.
- The Worker is started with isolated Python, a minimal environment, bounded JSON IPC, and a Windows Job Object with process-memory limit and kill-on-close. The parent assigns the process to the Job before sending the request that allows handler import/call.
- ToolSpec.timeout_seconds is now enforced by the Worker executor (1–30 seconds). Timeout is recorded as timeout_unknown; abnormal exit or protocol failure is recorded as unknown; a handler exception is recorded only by exception type, e.g. failed:RuntimeError. No automatic retry occurs.
- Completion audit update failure leaves the durable started record and raises ToolAuditError. reconcile_started() can mark stale started rows unknown only after a minimum 35-second age (maximum Worker timeout plus cleanup margin); it never retries or infers success.
- Production Handler registry remains empty. Tests use only tests.worker_handlers; no filesystem, shell, network, MCP, Desktop Commander, or trading Handler has been registered.
- Windows Job Objects are process-tree/resource lifecycle controls, not a hostile-code sandbox. Only trusted read-only handlers are eligible.

## 2026-12-18 独立审计修复增量（当前状态）

- 双向 JSON IPC 使用严格解码：拒绝对象内重复键（包括嵌套对象）以及 NaN、Infinity、-Infinity；解码失败按协议错误处理，不返回成功结果。
- Windows Job Object 句柄关闭现在检查 CloseHandle 返回值；关闭失败时显式调用 TerminateJobObject 并重试句柄关闭。任何终止/关闭无法确认的路径都会报 cleanup failure，不再静默吞掉进程 wait 超时。
- Worker 故障注入覆盖非零退出、重复键协议污染、Job 关闭失败/终止失败；Gateway 集成测试确认崩溃与协议错误写入 unknown 终态且不自动重试。
- 当前复测：Isolated Worker 15/15；ToolGateway 20/20（Windows Python 3.12）。
- W-14 仍未通过：`_tool_worker_entry.py` 仍在同一 Windows 用户安全主体下运行。Python 入口参数/握手无法抵御同权限本机进程自行伪造父进程；移除任意模块/函数 CLI 参数并采用受保护服务身份之前，不能宣称 Worker 入口具有独立认证边界。
- 生产 Handler 必须保持空；不得将当前 Worker 当作抵御同权限本机恶意进程的沙箱。W-14 的正式修复需独立 Windows 服务身份（或等效受保护主体）、服务 SID ACL 保护的 IPC，以及子进程验证服务端身份；服务化前不开放外部调用。
