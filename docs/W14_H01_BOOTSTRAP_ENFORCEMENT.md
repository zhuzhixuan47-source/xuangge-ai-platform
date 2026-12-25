# W-14 H-01 修复记录（2026-12-18）

## 变更

- ToolGateway 专用入口 `_tool_worker_entry.py` 在 bootstrap 缺失时不再回退到本地 Handler 执行；`main()` 直接返回拒绝代码 30。
- 完整 bootstrap 仍必须通过 `connect_worker_pipe_session` 完成服务端身份验证后，才会进入 Handler 分发；会话在 Handler 正常或异常退出时均关闭。
- 新增独立的 `_isolated_worker_entry.py`，仅供既有 `IsolatedWorkerExecutor` 使用。该路径仍由父进程的固定 Handler allowlist、Job Object、受限环境和资源回收机制约束；它不属于 ToolGateway 的服务身份入口。
- `IsolatedWorkerExecutor` 的入口路径已改为 `_isolated_worker_entry.py`，避免旧执行器继续复用 ToolGateway 服务入口。
- 新增真实子进程回归：使用与生产启动相同的 `-I -S` 方式直接启动 ToolGateway Worker，未提供 bootstrap 时必须退出 30，且不得输出 Handler 响应。

## 验证

- Worker bootstrap 专项：7/7 PASS。
- 平台完整 unittest：343/343 PASS（Python 3.12，`-W error::ResourceWarning -W error::SyntaxWarning`）。
- `compileall -q src tests`：PASS。

## 边界

- 本修复关闭审计发现的“缺少 bootstrap 仍直接执行 Handler”回退路径；仅完成代码与测试层验证。
- 尚未在真实专用 Windows 服务身份下创建 Pipe 并完成真实 PID/SID 双向握手。
- 尚未实现 SCM Service Host、独立 Guardian、宿主崩溃后的 Job handle 接管与恢复；W-04 仍 FAIL。
- M-01 的 process/job 部分创建失败时句柄所有权与 rollback 仍待补强。
- W-13 仍需对真实 Win32 资源回收现场独立验证；W-14 不得据此标记关闭。
- 未注册或启动服务、未创建真实生产 Pipe、未修改 ACL/防火墙/端口、未开放公网、未接真实 API/凭据、未启用 Make 执行或交易。
