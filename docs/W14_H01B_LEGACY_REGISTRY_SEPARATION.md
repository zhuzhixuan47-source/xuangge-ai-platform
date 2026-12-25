# W-14 H-01b 修复记录（2026-12-18）

## 审计发现

聊天5第二轮独立复验确认：ToolGateway 专用入口的 H-01 修复通过，但旧版 `_isolated_worker_entry.py` 仍直接导入共享 `STATIC_HANDLER_REGISTRY`，并可独立执行其中 Handler。当前共享表仅含测试 Handler；若未来把生产 Handler 放入共享表，legacy 入口可能重新获得绕过 Gateway 的调用面。

## 修复

- 新增 `src/xg_platform/legacy_test_worker_registry.py`，将旧版隔离执行器使用的 Handler 映射独立出来。
- Legacy 注册表使用独立名称 `LEGACY_TEST_HANDLER_REGISTRY`，并在模块导入时强制每个 Handler module 必须以 `tests.` 开头；否则拒绝导入。
- `_isolated_worker_entry.py` 仅导入 Legacy test registry，不再导入 ToolGateway 的 `STATIC_HANDLER_REGISTRY`。
- `IsolatedWorkerExecutor` 的父进程 allowlist 校验同步改为 Legacy test registry，避免父子两侧映射不一致。
- ToolGateway 的 `worker_handler_registry.py` 与 Gateway/Adapter 继续使用独立的 `STATIC_HANDLER_REGISTRY`；生产 Handler 若将来注册，不能因此进入 legacy test registry。
- 新增测试验证两套 registry 对象独立、legacy 注册表只含 `tests.*` 模块，且 legacy entry 源码不导入 ToolGateway registry。

## 验证

- Worker/ToolGateway bootstrap、legacy executor、Gateway Host、Win32 Adapter 相关专项：57/57 PASS。
- 平台完整 unittest：345/345 PASS（Python 3.12，`-W error::ResourceWarning -W error::SyntaxWarning`）。
- `compileall -q src tests`：PASS。
- Git diff/status 检查未能运行：当前 Windows 环境未发现 git 命令；不能报告 Git 检查 PASS。

## 边界与剩余风险

- H-01：聊天5已判定 ToolGateway 专用入口 PASS（限定范围）。
- H-01b：本轮完成 registry 分离和测试，等待聊天5独立复验；不自行宣布审计 PASS。
- Legacy 入口仍是一个只供旧版测试执行器使用的子进程入口；安全边界依赖其注册表永远仅允许 `tests.*`。未来生产 Handler 不得加入 Legacy test registry。
- H-02 / W-04：SCM Service Host 与独立 Guardian 尚未实现；宿主崩溃后的 Job handle 接管仍未闭环。
- M-01：process/job 部分创建失败、非法返回对象、重复 PID/handle 与 rollback 失败仍待补强。
- W-13：真实 Win32 handle/OVERLAPPED 资源释放现场仍 NOT TESTED；W-14 整体仍 FAIL / NOT CLOSED。
- 未注册/启动服务、未创建真实生产 Pipe、未修改 ACL/防火墙/端口、未开放公网、未接真实 API/凭据、未启用 Make 执行或交易。
