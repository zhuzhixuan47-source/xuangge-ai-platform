# H2-C-04C Guardian SQLite Owner Metadata / TPM Anchor Binding r1

状态：DESIGN + ISOLATED SQLITE STORE；不代表真实 TPM、Windows Mutex 或生产 Guardian 验收。
负责人：聊天11主线工程；聊天5只做独立只读复验。

## 1. 范围与明确排除

本交付只实现 Guardian owner 元数据的 SQLite schema/migration 和事务边界。它不调用 TPM、不创建 NV index、不取得 Windows Mutex、不查询进程、不签发 Owner Lease、不创建 Worker/Job/Pipe，也不接入 GuardianServiceHost。外层未来实现必须先取得跨进程 Mutex、验证 TPM 和核验旧进程身份，再调用本 Store。

## 2. Schema 设计

### `xg_schema_migrations`

全数据库共享迁移登记表，以 `(component, version)` 为主键，保存 migration checksum 和 applied timestamp。现有 `GuardianLedger` 使用数据库级 `PRAGMA user_version=3`；SQLite `user_version` 是整个数据库唯一值，不能由 owner store 再独立改成自己的版本。因此本组件只使用命名空间迁移表，不读写 `PRAGMA user_version`。

### `guardian_anchor_binding`（singleton）

保存已由独立 provisioning ceremony 建立的 TPM NV anchor 身份绑定：

- TPM identity digest（只存 SHA-256，不存 EK 私钥或 TPM authorization secret）；
- NV index handle；
- TPM NV Name（固定 SHA-256 Name，算法 ID `000b` + 32-byte digest）；
- NV public area SHA-256；
- 经审定的 NV attributes/profile SHA-256；
- provisioning ID。

该行一经写入即不可变。TPM index 缺失、clear、reprovision、Name/public area/attributes/TPM identity 变化都必须由上层进入 `ANCHOR_QUARANTINED`，不能调用本 Store 自动替换绑定。

### `guardian_owner_state`（singleton）

保存当前 owner epoch、owner instance、Guardian instance、PID、process creation FILETIME 和状态。`UNOWNED` 只允许全部 owner identity 字段为空；`ACTIVE`、`RELEASE_INTENT`、`QUARANTINED` 必须有完整身份字段。缺少整行不是首次启动许可：除独立 provisioning 外，运行时必须 fail closed，不能自动重建。

### `guardian_owner_instances`（append-only identity history）

以 `owner_instance_id` 为主键、`guardian_epoch` 为唯一键，保留每个 epoch 对应的实例标识，防止 SQLite 当前行被更新后重复使用旧 owner instance ID。历史行不随正常 release 删除。

## 3. TPM / SQLite owner-generation 事务协议

设 `T` 为本次 Increment 前经 TPM NV_Read 读到的计数，`D` 为 SQLite 当前 guardian_epoch：

1. 上层必须先持有真实 Global Mutex，并在同一 owner thread 完成前序 owner process identity reconciliation。
2. 从 TPM 读取 NV public area/Name/attributes/TPM identity，逐字段验证与不可变 binding 相符；执行 NV_Read 得到 `T`。
3. 读取 SQLite owner snapshot，确认 schema、binding、owner state 完整；若 `D > T`，立即 quarantine。若 `D < T`，只表示 DB 落后，仍必须完成旧 owner 身份核验，不能因 epoch 较低而跳过 observer。
4. 执行 TPM2_NV_Increment。命令响应不含新计数值。
5. 执行 TPM2_NV_Read 得到 `T2`。必须满足 `T2 == T + 1` 且 TPM identity / NV Name / public area / attributes 仍匹配；否则 quarantine，不签发 Lease。
6. SQLite `BEGIN IMMEDIATE`：重新读取并 CAS 核对原 `D`、prior owner_instance_id 和 binding；要求 `D <= T`；向 `guardian_owner_instances` 插入新 owner instance / epoch；更新 singleton owner row 为 `ACTIVE, guardian_epoch=T2`；检查 rowcount；COMMIT。
7. 只有 SQLite COMMIT 明确成功后，上层才可以构造 Lease。Store 本身不返回 Lease。

## 4. 崩溃与不确定提交

- TPM increment 前崩溃：计数未改变；下一次按正常流程重新开始。
- TPM increment 成功后、NV_Read 前崩溃：无 Lease；下一次重新 NV_Read 后再 Increment，允许跳号。
- NV_Read 成功、SQLite BEGIN/写入/COMMIT 失败：无 Lease；不得猜测提交状态，不得在内存缓存里补发 Lease。
- COMMIT 报错或结果未知：统一按“不得签发 Lease”处理。下次启动必须重新读取 TPM 并再次 Increment；若前次 SQLite 实际已提交，新 epoch 仍更大；若未提交，允许跳号。
- SQLite D 高于 TPM T、binding 不匹配、owner row 缺失、schema checksum 不匹配、owner instance 历史冲突：fail closed。禁止自动降低 D、重建 owner row、自动重建 TPM index 或降级到文件/时钟/DPAPI。
- Release 顺序仍是先持久化 `RELEASE_INTENT`，再永久关闭 no-more-operations，最后同一 owner thread ReleaseMutex。ReleaseMutex 成功后不要求依赖另一次数据库写入才能保持安全；若状态仍为 RELEASE_INTENT，下一任 owner 仍需核验旧进程身份。

## 5. SQLite 事务与迁移要求

- DDL 和 migration ledger 写入在 `BEGIN IMMEDIATE` 事务内；SQLite DDL 可回滚。
- 使用 `foreign_keys=ON`、`busy_timeout`、`synchronous=FULL`；owner update 使用 CAS 条件和严格 rowcount。
- migration checksum 不一致或发现未来 schema version 时 fail closed。
- 不改数据库级 `PRAGMA user_version`，避免与 GuardianLedger 既有版本 3 冲突。
- 备份必须使用 SQLite Backup API 或一致性快照方式处理 WAL；不能在 WAL 活跃时只复制主 `.sqlite3` 文件并声称完整。
- 数据库 ACL、TPM authorization、密钥保管和备份防篡改不属于本模块；SQLite 本身不是 rollback 权威。

## 6. 本轮实现与测试边界

新增 `src/xg_platform/guardian_owner_store.py`，只负责 SQLite migration、不可变 anchor binding 元数据、owner state CAS、owner instance 历史、RELEASE_INTENT 和 quarantine 标记。`record_provisioned_binding()` 只记录外部已完成的 provisioning 结果；不创建或访问 TPM。新增 `tests/test_guardian_owner_store.py`，覆盖 migration idempotency、user_version 隔离、checksum mismatch、binding immutable、owner identity、DB rollback / TPM ahead、安全跳号、commit failure、missing owner row、CAS 和 quarantine。

这些测试使用 TEMP SQLite 数据库与模拟 TPM 计数；不调用真实 TPM 或 Windows API。该 Store 当前未接入 `GuardianServiceHost` 或生产 runtime。独立审计通过前，不得接入服务或标记 H2-C 完成。

## 7. 下一步门禁

聊天5只读复验本检查点的 schema、事务顺序、约束、测试、ZIP 和边界。通过后，再单独设计/实现真实 TPM NV adapter 与 Windows Mutex/Process Observer adapter；实际 TPM provisioning 必须作为独立受审计安装流程，不能由服务启动触发。

## 8. r1 P1 修复增量（SQLite migration v2）

独立只读复验发现 guardian_anchor_binding 的 API 层不可变检查可被直接 SQL UPDATE/DELETE 绕过。本增量已修复：

- 新增组件 migration v2；保留并校验既有 v1 checksum，v2 使用独立 checksum，不修改全库 PRAGMA user_version。
- 新增 guardian_anchor_binding_no_update 与 guardian_anchor_binding_no_delete 两个 BEFORE 触发器，直接 SQL UPDATE/DELETE 均以 SQLite ABORT 拒绝。
- 增加 TEMP SQLite 直接 SQL 负向测试，并增加 v1 → v2 前向迁移测试。
- commit_new_owner() 的 singleton UPDATE CAS 条件现在同时包含 guardian_epoch、owner_instance_id IS ? 和 state，将 prior owner identity 明确纳入 SQL 原子条件。
- 专项测试 18/18 PASS；完整离线 unittest 506/506 PASS；warnings-as-errors compileall PASS。

此修复仍只建立 SQLite schema/trigger 约束，不提供对有权修改数据库 schema 的恶意本机管理员的防护，也不替代 TPM NV Counter。真实 TPM、Windows Global Mutex、Process Observer、SCM/IPC 与生产 owner fence 仍未实现或验收。


## Component migration v3: owner_generation naming

- The TPM-backed monotonic integer previously named `guardian_epoch` is now named `owner_generation` in `OwnerRecord`, owner-state/history columns, CAS inputs, release-intent and quarantine APIs.
- Migration v3 transactionally renames the two SQLite columns and preserves every integer value. It has a stable component checksum, rejects mixed/partial old/new column layouts, and does not modify SQLite global `PRAGMA user_version`.
- This is a semantic naming migration only. It does not reprovision or increment TPM NV, issue a Lease, or provide whole-database rollback protection.


### Migration checksum compatibility policy (v3 correction)

- The published v3 checksum is frozen as a legacy compatibility marker (`4ee52f313daf0867bd943a46a6b6c2330701d6c5d192ed439b2a9556676e5df1`). The original v3 prose descriptor contained a naming typo; the corrected descriptor now states `guardian_epoch -> owner_generation`.
- Existing databases are not rewritten and the v3 marker is not silently changed. The frozen v3 digest is not claimed to be a hash of the actual SQLite DDL. It verifies only compatibility with the previously published marker.
- For any future migration version, the checksum must be SHA-256 over a versioned canonical manifest containing the ordered exact DDL/operations and relevant pre/post schema expectations. Prose descriptions are not valid migration fingerprints.
- Formal regression tests now exercise a v1 marker on the legacy two-column layout with distinct nonzero state/history values, and an injected interruption after the first column rename; SQLite transaction rollback must restore both original column names and leave the v3 marker absent.
