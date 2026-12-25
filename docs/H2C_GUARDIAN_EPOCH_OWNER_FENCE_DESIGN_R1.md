# H2-C-04 Guardian Epoch 与跨进程 Owner Fence 设计 r2（P1 rollback 修复）

状态：DESIGN / FAKE MODEL ONLY；不是生产实现或 Windows 验收。
日期：2026-12-19（r2 P1 修复增量）
负责人：聊天11主线工程；聊天5仅独立只读审计。

## 1. 不变量

1. 任一时刻至多一个 Guardian owner 可执行 OS 资源操作。
2. `guardian_epoch` 必须严格单调、不可回退、不可复用；不能只依赖可被旧备份覆盖的 SQLite 文件。
3. `guardian_epoch` 与 Ledger `recovery_generation` 完全分离。
4. 旧 owner 身份必须由可信 observer 对照持久记录中的 PID、process creation FILETIME、instance ID 核验；调用方不得传入 `exited=true` 一类自证结果。
5. 只有持有跨进程 Mutex 的专用 owner thread 可调用 OS Adapter；检查 fence 与 OS 调用必须在同一 owner-thread command 中，整个调用期间持有 Mutex。
6. RELEASE_INTENT 一旦持久提交，owner executor 永久进入 no-more-operations；即使 ReleaseMutex 失败，也不得恢复队列消费或再次调用 OS Adapter。
7. 任何 TPM anchor、SQLite、Mutex、process observer 或资源恢复状态不确定时，业务 Listener 不得 READY。

## 2. 防 SQLite 回滚：TPM NV 单调计数器为权威锚点

### 2.1 为什么 SQLite 不能单独承担 epoch 防回滚

SQLite `synchronous=FULL`、WAL/rollback journal 和事务原子性只处理正常提交/崩溃一致性，不阻止管理员或恢复流程将旧数据库快照覆盖当前数据库。仅比较 SQLite 内部 epoch、row checksum、hash chain 或同库审计记录均无法发现整库回滚，因为这些数据会一起回退。外置普通文件若与数据库一起备份也不是独立可信锚点。

### 2.2 选定方案：TPM 2.0 NV Counter

生产目标架构采用 TPM 2.0 NV Counter index 作为唯一可信单调 epoch 锚点；SQLite 仅为可重建的 owner metadata/cache。TPM NV index 必须在首次部署时由受控 provisioning 流程创建为 counter 类型，固定 index handle、NV Name、TPM identity/EK 或受信平台身份绑定信息，以及受限的 auth/policy。服务运行时只允许 Guardian service identity 通过专用 TPM adapter 读取/递增该 counter。

- 首次 provisioning 是独立、受审计、人工授权的安装动作；不是服务启动时自动创建。
- 每次 Guardian owner 成功持有 Global Mutex 后，必须读取 TPM counter 与其 index identity，再执行一次 `TPM2_NV_Increment`；该命令的成功响应不作为计数值。随后必须显式执行 `TPM2_NV_Read`，以读取到的 NV counter 值作为本次 `guardian_epoch`。递增后读取失败、身份变化或无法证明计数严格增加时，进入 `ANCHOR_QUARANTINED`，不得签发 Lease。
- TPM increment 成功后，才在 SQLite `BEGIN IMMEDIATE` 短事务中写入该 epoch、NV index identity、guardian instance、PID、creation FILETIME、owner token digest 与状态；提交成功后才签发 Lease。
- SQLite `guardian_epoch` 小于 TPM 当前计数是允许的恢复状态：说明数据库可能落后或恢复了旧快照。新启动仍先 increment TPM，使用新的更大值覆盖 SQLite；旧值不得作为 epoch 来源。
- SQLite `guardian_epoch` 大于 TPM counter，NV index identity 不匹配、index 不存在、TPM 被 clear/reprovision、TPM 读取/递增结果不确定、TPM 不可用或 TPM policy/auth 失败：永久 fail closed，进入 `ANCHOR_QUARANTINED`，不得自动创建新 counter、不得回退到 SQLite/file/clock/lease，也不得启动 Listener。
- TPM increment 已成功但 SQLite commit 失败/结果未知：不签发 Lease；Mutex 保持占用直至 owner thread 安全退出。下次启动再 increment 一次，允许跳过 epoch 数字；跳号是安全的，复用不是。
- SQLite 备份恢复、磁盘快照回滚、数据库复制到另一台机器都不能降低 TPM counter。恢复后的数据库必须经 TPM 校准；只允许将 SQLite epoch 向前修复到新 TPM counter，不允许降低 TPM counter。
- TPM NV counter 的容量/写入寿命必须在产品配置阶段评估。每次 Guardian owner generation 仅递增一次，禁止心跳/每条请求递增。若设备没有可用且已 provisioning 的 TPM NV counter，则该设备不能进入生产 READY；可继续离线开发 Fake model，但不得宣称生产 fencing 已启用。

### 2.3 TPM 与 SQLite 崩溃一致性状态机

设 TPM counter 为 T，SQLite epoch 为 D：

| 阶段 | TPM | SQLite | 恢复策略 |
| --- | --- | --- | --- |
| 正常 owner 前 | T=n | D<=n | Mutex 后读取锚点，检查 D<=n |
| TPM increment 成功 | T=n+1 | D<=n | 未签发 Lease；若崩溃，下次再 increment，允许跳号 |
| SQLite commit 成功 | T=n+1 | D=n+1 | 可以签发 epoch n+1 Lease |
| SQLite commit 失败/未知 | T=n+1 | D<=n 或不确定 | 不签发 Lease；保持 fence；重启再次 increment |
| 旧 DB snapshot 恢复 | T=n+k | D<n+k | 检查 D<T；increment 得 n+k+1，写回更高值；旧 epoch 不复用 |
| DB 值高于 TPM | T=n | D>n | anchor inconsistency，ANCHOR_QUARANTINED，不自动修复 |
| TPM index missing/reset/identity changed | 不可信 | 任意 | ANCHOR_QUARANTINED；人工恢复流程，禁止自动重建 |

**安全边界：** TPM NV counter 防止普通 SQLite 文件/备份回滚造成 epoch 复用；不声称抵御恶意管理员清除 TPM、主板更换、固件/TPM 厂商缺陷、TPM rollback 攻击或硬件物理攻击。TPM clear/index 丢失被视为不可自动恢复的信任根丢失。若产品威胁模型要抵御管理员级 TPM 重置，必须增加远程独立 monotonic witness/企业 HSM 服务；本地 SQLite、DPAPI 文件或系统时钟不能替代。

## 3. Windows 生命周期互斥与 owner thread

- 使用固定版本化 `Global\\<vendor>.<product>.GuardianOwner.v1` 命名 Mutex；对象 DACL 限定 Guardian service SID、SYSTEM 与必要管理员主体。不得静默回退到 Local Mutex、进程内锁或文件锁。
- Mutex 所有权属于线程；只有取得 Mutex 的同一线程可 ReleaseMutex。因此 Guardian 必须有专用、长期存活的 owner thread。IPC、SCM control、日志与健康检查线程只投递消息。
- 所有 OS Adapter 调用只能通过专用 owner-thread executor queue。队列执行函数在同一个线程中执行 `assert_current`、同步调用 Adapter、记录结果；不允许把检查与调用拆到不同线程/回调。
- OS Adapter 不向调用方返回原生 handle 或可关闭 delegate；只返回逻辑 resource ID。OVERLAPPED completion 回调只能向 owner queue 投递完成事件，CloseHandle/CancelIoEx/资源状态迁移仍由 owner thread 执行。
- owner thread 退出、异常或 Mutex abandoned 后，所有非 owner 线程入口必须已由结构性封装禁止，而不是仅靠一个布尔状态。无法证明时保持 RECOVERY_ONLY。

## 4. Abandoned recovery 与进程身份 observer

持久 owner record 必须包含 `{pid, process_creation_filetime, guardian_instance_id, owner_instance_id, guardian_epoch}`；`owner_instance_id` 是独立且必填的实例标识，不得以 guardian instance 或 owner 显示名替代。`ProcessInstanceObserver.query(pid)` 返回结构化结果：

- `MATCH`: PID、creation FILETIME、instance identity 全部匹配，旧进程仍存活；拒绝接管。
- `PID_REUSED`: PID 存在但 creation FILETIME 不同；旧 process instance 已不存在，可继续恢复，但新 PID 进程绝不能被误认为旧 owner。
- `NOT_FOUND`: 查询 API 以可信、明确的进程不存在结果确认旧实例已终止。
- `UNKNOWN`: access denied、查询失败、creation time 不可读、身份字段不一致或 observer 异常；拒绝接管。

只有 `PID_REUSED` 或 `NOT_FOUND` 才允许继续；不能接受调用方字符串、布尔值或未绑定的 PID-only 结果。真实 observer 必须持有/查询进程句柄并获取 creation FILETIME；service SID/会话身份在 H2-C-04 后续 PeerIdentity 任务中绑定。Fake observer 必须读取持久 owner record 并与注册的进程实例表比对。

Mutex `WAIT_ABANDONED` 只说明前 owner thread 异常终止，不说明 Guardian process 已退出。最保守策略要求旧 Guardian process instance 终止后才允许新 owner；同一进程内 owner thread 异常退出时，若旧进程仍活着则保持 RECOVERY_ONLY，不允许另一个线程接管 OS Adapter。

## 5. Owner Lease / OS operation contract

Lease 绑定 guardian instance、TPM epoch、owner instance、PID、process creation FILETIME、owner thread ID 与私有 Mutex wrapper。owner thread ID 必须在实际执行边界通过 `threading.get_ident()` / Windows 原生当前线程 API 读取；任何公开函数都不得接受调用方传入的 thread_id 作为身份凭据。每个 OS command 都由 owner queue 取出并在 owner thread 上验证 Lease；整个调用持有 Mutex。Adapter 不暴露给调用方，其他线程不能通过伪造数字绕过检查。

`RELEASE_INTENT` 持久提交后，executor 原子设置 `no_more_operations=true` 并关闭队列入口；拒绝所有后续 OS command。然后才调用 ReleaseMutex。若 ReleaseMutex 失败或结果未知，状态保持 STOPPING/FAILED，保留 Lease/Mutex 引用，且 `no_more_operations` 永远不可清除。不能通过重试 OS 业务命令来恢复释放。

## 6. Clean release

1. Listener 停止接受新连接，并确认 accept loop 退出。
2. Supervisor 停止新请求；owner queue 在同一把 admission lock 下原子关闭入口并追加 STOP 标记；submit 的检查与入队、close 的 closed 状态切换与 STOP 入队必须串行化。已接受的命令必定位于 STOP 之前并排空；STOP 之后的新命令全部拒绝。
3. OVERLAPPED operation 全部完成/取消并排空；资源 observer 确认可关闭；quarantine 必须为空。
4. owner thread 核对 `in_flight==0`，持久提交 RELEASE_INTENT。
5. 提交成功后永久关闭 executor command gate（no-more-operations），再由同一 owner thread ReleaseMutex。
6. ReleaseMutex 成功后 owner thread 不再执行 OS Adapter，关闭 Mutex handle 并退出。
7. ReleaseMutex 失败/不确定时保留引用、FAILED、no-more-operations；不得报告 STOPPED，不得再次调用 OS Adapter，不得创建新 owner。

## 7. 主要故障矩阵

| 故障 | 必须行为 |
| --- | --- |
| SQLite 回滚到旧备份，TPM counter 更高 | 以 TPM 为准，increment 后写回更高 epoch；绝不复用旧 epoch |
| TPM NV index missing/clear/reprovision/identity changed | ANCHOR_QUARANTINED；禁止自动创建、fallback 或 READY |
| TPM increment 成功、SQLite commit 前崩溃 | 下次再次 increment；允许跳号，绝不复用 |
| SQLite epoch > TPM counter | ANCHOR_QUARANTINED，不自动降库或升锚 |
| PID/creation/instance 全匹配 | 旧进程仍活，拒绝接管 |
| PID 相同但 creation FILETIME 不同 | PID_REUSED；旧实例已退出，可继续恢复 |
| Observer access denied/UNKNOWN | 拒绝接管 |
| RELEASE_INTENT 后 ReleaseMutex 失败 | no-more-operations 永久生效；保留 Lease，不执行新 OS command |
| Listener/OVERLAPPED 未排空 | 不写 RELEASE_INTENT、不 ReleaseMutex |
| Mutex WAIT_ABANDONED | 只进入恢复，不等于资源清理完成 |

## 8. 不采用方案与威胁边界

- 仅 SQLite、SQLite hash chain、同库审计记录：随旧快照一起回滚，不能防 rollback。
- 仅 DPAPI/普通文件/注册表/系统时钟：不提供本设计要求的独立硬件单调计数保证。
- 仅超时租约、心跳、PID 存在性：不能证明 stale process 失去 OS 操作能力。
- 仅 in-process lock：不能跨进程互斥。
- 检查 epoch 后释放 Mutex 再调用 OS：TOCTOU，禁止。
- ReleaseMutex 失败后继续消费队列：禁止。

防护范围包括正常崩溃、重复启动、并发启动、PID 复用、SQLite 旧快照恢复、提交失败、owner thread/process 异常、Listener 部分启动、资源状态未知和 ReleaseMutex 失败。明确不抵御管理员恶意清除 TPM、内核/固件/TPM 恶意或缺陷、同权限任意代码注入、硬件谎报持久化或跨机器共识攻击。

## 9. 分阶段门禁

- H2-C-04A-r2：本设计与 Fake observer/TPM anchor/owner-thread release 模型；不调用真实 TPM/Win32。
- H2-C-04B：真正专用 owner-thread executor 的可审计实现与确定性并发/故障矩阵；通过独立审计后再做。
- H2-C-04C：SQLite guardian_meta schema migration 与 TPM anchor binding/recovery 事务设计。
- H2-C-04D：Windows Mutex adapter、TPM NV counter adapter、PID + creation FILETIME observer、DACL；必须在隔离环境和独立审批下。
- H2-C-04E：SCM + Guardian owner thread + IPC listener 整合和真实双实例/崩溃/恢复验收。

本轮没有实现真实 TPM、Windows Mutex、SQLite migration、OS observer、SCM 或 IPC。Fake 测试不构成生产验收。TPM 不可用时生产 Guardian 必须保持 NOT READY。

## 10. 本轮结论

防回滚的权威来源从可回滚 SQLite 移至 TPM NV 单调计数器；SQLite 仅为可恢复 metadata。abandoned recovery 改为基于持久 PID + creation FILETIME + instance ID 的结构化 observer 结果；RELEASE_INTENT 后 executor 永久 no-more-operations。任何锚点/身份/释放不确定均 fail closed，H2-C 整体仍 FAIL / OPEN。

## 11. H2-C-04A-r2 Fake model validation

- `tests/test_guardian_owner_fence_model.py` contains 26 deterministic tests.
- TPM anchor cases: SQLite snapshot rollback, SQLite epoch ahead of TPM, missing/unprovisioned TPM index, TPM index identity change, TPM increment failure, and crash after TPM increment but before SQLite commit (safe epoch skip).
- Process identity cases: exact old process still alive, old process exit, PID reuse with changed creation FILETIME, observer access denied/query failure, and instance identity mismatch. Recovery reads the persisted owner record and observer; no caller-supplied `exited` flag/string is accepted.
- Executor cases: actual dedicated Python owner thread executes the operation; caller thread cannot directly invoke the Adapter path; queue close waits for in-flight work to drain; closed executor rejects commands; ReleaseMutex failure leaves no-more-operations permanently enabled.
- Release cases: in-flight/quarantined resources prevent release; RELEASE_INTENT persists before the no-more-operations gate; wrong-thread release is rejected.
- Main workspace: Fake model 26/26 PASS; complete offline unittest 483/483 PASS; `py -3.12 -W error -m compileall -q src tests` PASS.
- Independent ZIP extraction: compileall warnings-as-errors PASS; full unittest 483/483 PASS. This is a Python Fake model only; it does not exercise TPM hardware, Windows Mutex, native process observer, SCM, Named Pipe or production OS resources.


## 12. H2-C-04A-r2 P1 修复增量（聊天5复验反馈）

本节记录对 r2 首轮独立复验发现问题的模型级修复；仍为 Fake-only，不构成真实 Windows/TPM 验收。

- TPM API 契约：Fake `increment()` 只表示命令成功，不返回 counter 值。模型在 increment 后显式执行第二次 `read()`，核对 index identity 且要求新值严格大于递增前读数。递增后读取失败/身份不符/值未增加均 quarantine，不签发 Lease；加入 post-increment NV_Read 失败测试。
- 持久 owner record：显式保存 `owner_instance_id`，与 `guardian_instance_id` 分开；ProcessInstanceObserver 对照持久记录中的 PID、creation FILETIME 和 owner instance identity。
- Owner-thread 身份：移除 `thread_id` 参数信任路径；Fence 在操作与释放边界自行读取真实当前 Python thread ID，并与 Mutex owner thread 和 Lease 内部身份比对。负向测试在另一个真实 Python thread 调用操作/释放接口，必须拒绝。
- Queue 关闭竞态：`submit()` 的 closed 检查和 queue put，与 `close()` 的 closed 状态变更和 STOP put，使用同一 admission lock 串行化。增加 submit/close 并发排空测试；增加 operation 抛异常后仍可安全 drain/close 的测试。
- 当前专项 Fake 模型 31/31 PASS；完整离线 unittest 488/488 PASS；`py -3.12 -W error -m compileall -q src tests` PASS。
- 该模型仍不能证明 TPM 命令实际语义、TPM NV index provisioning、安全策略、Windows Global Mutex 线程归属、原生线程 API、真实进程句柄/creation FILETIME 查询或 SCM/IPC 行为。
