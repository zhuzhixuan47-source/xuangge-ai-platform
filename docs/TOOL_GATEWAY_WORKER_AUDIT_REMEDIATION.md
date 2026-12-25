# ToolGateway Worker 独立审计修复记录（2026-12-18）

## 审计基线

聊天5独立审计结论：有条件不通过，9 PASS / 4 FAIL / 1 NOT TESTED。主线在原最终检查点之外继续修复，原始审计 ZIP 保留不覆盖。

## 已修复并复测

- W-05：父/子进程 JSON 解码均拒绝重复键（嵌套重复键也拒绝）和非标准常量 NaN/Infinity/-Infinity。协议解码异常 fail closed。
- W-04/W-13：Job Object CloseHandle 失败时显式调用 TerminateJobObject，重试关闭句柄；失败路径不再忽略清理异常。Worker finally 记录并传播清理失败，等待超时不再被静默吞掉。
- W-08：新增 Worker 非零退出、协议重复键污染、Gateway unknown 终态与不重试测试；新增 Job Object 关闭/终止失败注入。

## 当前测试证据

- `tests/test_isolated_worker.py`：15/15 PASS。
- `tests/test_tool_gateway.py`：20/20 PASS。
- Windows Python 3.12；专项测试通过。
- 上述专项之外尚未运行完整测试套件，完整回归待执行。

## 未关闭的阻断项

- W-14：Worker 入口仍处于与主应用相同 Windows 用户安全主体下。任何同权限本机程序都可能自行启动 Python 并伪造普通进程间握手；单靠 Python 参数、环境变量或随机 nonce 不能构成 OS 级父进程认证。
- 正式关闭 W-14 需要 Gateway 运行在独立受保护 Windows 服务身份（或等效隔离主体）下，使用服务 SID ACL 保护的 IPC/继承句柄，并由 Worker 验证服务端身份。该服务化架构尚未实现。
- 在 W-14 关闭且聊天5独立复验之前：生产 Handler 为空；不启动服务、不开放 HTTP/MCP、不启用 Make 执行、不接真实 API/凭据、不执行交易或外部副作用。

## 备份

修复前快照：`%TEMP%\\xg_worker_pre_fix_20261218_184356.zip`
SHA-256：`DBFF1DCBFF6B2BF48391A56A36A3473F09464BCAE52725AB87BBE709E554D76E`
8 个目标文件；ZIP 条目可读。该快照未覆盖原始独立审计检查点。
