# M-01 部分创建失败与资源隔离（第一轮补强）

状态：PARTIAL REMEDIATION；不是 M-01 完成或 PASS。

## 本轮变更

文件：
- src/xg_platform/windows_gateway_host_adapter.py
- tests/test_windows_gateway_host_adapter.py
- docs/H02_SCM_GUARDIAN_DESIGN_DRAFT.md

Win32GatewayHostAdapter 新增 unresolved resource 强引用隔离队列：
- 进程 factory 返回畸形 PID/句柄、重复 PID 或与已登记 Worker 句柄冲突时，不再直接丢弃对象。
- 能确认句柄不与现有 owner 冲突时，尝试终止、等待并关闭原生 thread/process handle；清理不能确认时，将完整 process wrapper 保留在隔离队列。
- 对重复数字句柄不执行盲目 CloseHandle，避免关闭已有 owner 正在使用的同一 handle；保留冲突 wrapper，标记为 alias quarantine。
- Job factory 返回无效句柄时保留 Job wrapper；返回已被本 Adapter 占用的数字句柄时，不关闭别名，保留隔离记录。
- 新增只读 unresolved_resource_count() 与 retry_unresolved_resource_cleanup()。重试只处理可明确归属的资源；句柄别名无法安全自动关闭，继续隔离，等待人工/更高层 Guardian 对账。

新增测试：
- 畸形进程结果被保留；无法证明所有 native handles 关闭时，重试仍保留隔离记录。
- 重复 Job handle 不关闭现有 owner，重复资源进入隔离。

## 验证

- Adapter + suspended process 专项：15/15 PASS。
- 平台完整 unittest：347/347 PASS（Python 3.12，ResourceWarning/SyntaxWarning 作为错误）。
- compileall：PASS。
- 独立检查点解压后完整 unittest：347/347 PASS；compileall PASS。
- ZIP：%TEMP%\xg_toolgateway_m01_quarantine_20261218.zip
- entries：104；bytes：223,415。
- SHA-256：20841BDE6EE7BF2F6FE3542C2222CB1650E3DD99FA4B21D81AD9B3A4970FEBC7。
- ZIP 所有条目可读取；仅打包 config/src/tests/docs，排除运行时 data、备份、缓存、.env 和 .local_token。

## 未解决边界（因此 M-01 仍 OPEN）

1. windows_suspended_process.py 的底层 CreateProcessW API 若返回畸形 partial result，launcher.create() 当前仍缺少统一的 partial-native-result ownership object 和持久化隔离记录。
2. 默认 process factory 在创建原生进程后、创建 Python stream wrapper 之前失败时，launcher 内部 terminate_and_close() 若无法确认释放，partial native result 仍没有跨 factory 边界交给 Adapter/Guardian 的结构化 owner。
3. Pipe factory 创建 handle 后 connection 构造失败的资源接管尚未统一纳入同一隔离队列。
4. Job factory 自身若在 OS 创建 Job 后、返回 wrapper 前抛异常，调用层无法取得 handle；需 factory contract 使用结构化 partial result/ownership token。
5. 目前 unresolved queue 仅在 Adapter 进程内存中；进程崩溃后不持久化，不能代替独立 Guardian 的持久资源账本。
6. 没有真实 Win32/SCM 现场故障注入；所有本轮新增测试均为 Fake API。

下一步：设计跨 factory 的 ResourceAcquisition/PartialResourceResult 契约，使创建成功瞬间即由 owner 接管；统一 process/job/pipe 资源状态与持久隔离记录；补齐上述故障注入后再提交下一轮独立检查点。W-04/W-13/W-14 不因本轮补强改变状态。
