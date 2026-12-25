# H2-D 真实 Windows 验收说明 R1（隔离环境）

状态：Cameron 已批准隔离环境验收（2026-12-25）。**不安装/注册/启动
Windows 服务，不启动生产 Listener，不碰生产 pipe 名与生产数据。**
本文界定本轮可真实执行的验收项与必须装服务才能验的 NOT TESTED 项；
Fake/离线测试不能替代真实 Win32 证据（H02 设计 §9）。

## 运行方法

在 Cameron 的 Windows 电脑、仓库根目录执行：

```powershell
$env:PYTHONPATH = "src"
py tools\h2d_acceptance.py
```

- 每项输出 PASS / FAIL / NOT TESTED + 证据（stderr 人类可读行，
  stdout JSON 汇总）。
- 退出码 = FAIL 数（上限 125）；0 表示无 FAIL。
- Linux 上运行：全部 Windows 项优雅报告 NOT TESTED，退出码 0。

## 隔离保证

- Named Pipe 名为 `\\.\pipe\XG_H2D_ACCEPTANCE_<随机32hex>`，与生产
  session pipe 命名空间（`XGPlatformGateway.<32hex>`）不重叠。
- 文件/数据库全部在 `tempfile` 临时目录，结束清理。
- TPM 只做只读探针（TBS `Tbsi_GetDeviceInfo`、NCrypt 打开
  Platform Crypto Provider 读 Name 属性），不创建持久密钥、
  不写 NV、不递增计数器。
- 不调用 SCM（无 OpenSCManager/CreateService/StartService），
  不修改系统 ACL，不写注册表。
- crash 模拟是子进程在临时目录种 RUNNING intent 后 `os._exit`
  自杀，不杀任何外部进程。

## 本轮真实执行项（预期 PASS）

| # | 检查 | 真实证据 |
|---|------|----------|
| 1 | env_windows_admin_session | nt 平台、当前用户 SID |
| 2 | service_sid_derivation_matches_lookup | Guardian/Gateway 服务 SID 派生值与 `LookupAccountNameW(NT SERVICE\…)` 一致（服务未安装时 lookup 可能不可用，证据中注明，不算 FAIL 的前提是派生成功） |
| 3 | pipe_production_sddl_dacl_and_client_rejection | 真实 CreateNamedPipeW 用生产 SDDL；`Win32PipeSecurityVerifier` 验 live DACL 恰为 SYSTEM+Guardian 服务 SID、owner 合规；非服务客户端 open 被 ACCESS_DENIED |
| 4 | pipe_first_instance_collision_rejected | 同名 SECOND FIRST_PIPE_INSTANCE 创建被拒绝（防抢占） |
| 5 | pipe_duplex_roundtrip_client_server_pid_sid_impersonation | 双向字节往返；GetNamedPipeClient/ServerProcessId 正确；peer token SID 与 ImpersonateNamedPipeClient 线程 token SID 均为当前用户 |
| 6 | tpm_presence_tbs_readonly | TBS 设备信息：TPM 版本/接口/厂商/固件（父 agent 已探明 TPM Present/Ready/Enabled/Activated） |
| 7 | ncrypt_platform_provider_readonly | Microsoft Platform Crypto Provider 可打开并读属性，不建密钥 |
| 8 | file_identity_pinning_no_delete_share | 无 DELETE 共享的 pin 句柄下 rename/delete 被拒、volume+file index 稳定，关闭后可删 |
| 9 | crash_child_kill_restart_unknown_reconcile | 子进程种 RUNNING 后崩溃；重启对账 RUNNING→UNKNOWN_QUARANTINED 且 supervisor RECOVERY_ONLY；二次重启未审计仍阻断、永不自动恢复 |

## NOT TESTED 项及原因（本轮不做）

| 检查 | 原因 |
|------|------|
| scm_service_install_start_stop | 需注册/启动真实服务，未批准 |
| service_sid_in_process_token | 需 SCM 以服务 SID 拉起进程；本轮只验派生/lookup |
| atomic_job_createprocess_membership | 需生产 Worker 启动路径，未批准 |
| tpm_nv_counter_write_increment | NV 写是持久 TPM 状态变更；本轮只读探针 |
| system_restart_recovery | 需重启 Cameron 电脑，未批准 |
| production_listener_accept_worker | 生产 Listener 启动需单独批准 |
| cross_session_pipe_access | 仅单个 SSH 会话，无第二登录会话 |

## 判定

- 9 项真实执行项全 PASS 且 NOT TESTED 仅上表 7 项 → H2-D 隔离
  验收 PASS（不等于生产就绪；SCM/服务 SID 入 token/系统重启/
  生产 Listener 仍待后续单独批准与现场验收）。
- 任一 FAIL → 保留 JSON 证据，按缺口修复后重跑；不得以离线
  测试通过替代。
