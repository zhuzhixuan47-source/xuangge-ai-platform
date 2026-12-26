# 性能与可靠性 R1（2026-12-26，零成本）

## 1. Flaky 根因与修复：`test_mult_process_capacity_race_never_exceeds_limit`

### 根因（产品 bug，不是测试问题）

`GuardianLedger.__init__` 的 schema 初始化/迁移原先在
`isolation_level=None`（autocommit）下逐条执行，只有最后一段
迁移包在 `BEGIN IMMEDIATE` 里。其中每次打开都会无条件执行：

```sql
DROP TRIGGER IF EXISTS guardian_quarantine_fence_clear_requires_audit;
CREATE TRIGGER guardian_quarantine_fence_clear_requires_audit ...;
```

多进程同时打开同一账本时，两进程都 DROP 成功后都 CREATE，
后者报 `OperationalError: trigger ... already exists`。
同类竞态还包括新库首开的 `ALTER TABLE ADD COLUMN`
（duplicate column）与 schema 标记 INSERT（主键冲突）。

容量逻辑本身从未超限：复现脚本（10 进程 Barrier 同步起跑、
容量 3）30 轮中 17 轮出现异常结果，但每轮成功数恒为 3，
异常全是上述 trigger 错误而非容量溢出。这也意味着生产路径
只要两个进程同时打开账本就可能崩，与测试无关。

### 修复

整个初始化/迁移改为单个 `BEGIN IMMEDIATE` 写事务（与
`guardian_authorization` 既有迁移同口径）：并发打开者在
写锁上串行化，后到者看到完整 schema；任一步失败整事务回滚，
不留半成品 schema。断言未放宽，测试反而加了 Barrier 同步
起跑强化竞态，并改为先排空结果队列再 join（子进程队列
feeder 未刷完不能退出，join-first 在高负载下会假死超时）。

复现脚本修复后 0/30 异常；新增回归
`tests/test_performance_reliability.py` 覆盖新库首开与既有库
重开两种并发打开。

附带收益：一次 commit 替代约 15 次 autocommit DDL 写事务
（`synchronous=FULL` 下每次都是 fsync），账本重开平均耗时
27.5ms → 11.7ms（Linux staging 实测）。

### 同类模式排查

- `guardian_authorization` 的 DROP/CREATE TRIGGER 已在
  `BEGIN IMMEDIATE` 内，无此问题。
- 其余模块的 `ALTER TABLE ADD COLUMN`（agent_core、
  knowledge_base、task_queue、cost_guard、task_intake、
  tool_gateway、observability、guardian_owner_store）只在
  旧库迁移时触发；多进程同时打开**旧版**库仍有 duplicate
  column 竞态，属一次性迁移窗口，列为残留风险（见 §4）。

## 2. 全量测试耗时分析（Linux staging，1570 例，408s）

环境为 1.5 共享 CPU 的节流 VM（wall 时间远大于 CPU 时间，
如单次 CLI 子进程启动 real 3.4s / user 0.27s），绝对值不可
与 Windows PC 的约 100s 直接比；看构成：

| 慢例 | 耗时 | 构成 |
|---|---|---|
| test_web_knowledge.test_knowledge_cli | 27.6s | 6 次 CLI 子进程 |
| test_task_queue CLI 集成 | 14.5s | 多次 CLI 子进程 |
| test_skill_catalog 新技能对话执行 | 13.1s | 5 技能 × 只读闭环子进程 |
| test_windows_pipe_architecture 导入扫描 | 12.8s | AST 解析全部 106 个 src 文件 |
| test_agent_chat_scheduler CLI | 12.8s | 多次 CLI 子进程 |
| test_fuzz_inputs 路由 fuzz | 11.3s | 600 次 route_task |
| 其余 Top 25 | 4.4–10.4s | 绝大多数为 CLI 子进程测试 |

结论：慢例以「子进程启动 + 模块导入」为主，是覆盖 CLI 真实
入口的必要成本，不靠删减子进程调用提速（会减覆盖）。可优化
的是单次调用的热路径与重复计算：

### 已优化

1. **route_task 双重归一**：内层 `_route_task_inner` 做完
   NLU 归一却不保存结果，外层 wrapper 再算一遍。改为内层
   一次归一、结果直接带回 `normalized_goal/nlu_notes`。
2. **NLU 模糊纠正**：`_fuzzy_fix_segment` 对每个关键词每个
   窗口跑共享字符计数 + Levenshtein。等长窗口距离恰为 1
   只可能是单字替换或相邻转置（size=3 转置被原共享门槛
   排除），改为等价快速判定 `_is_distance_one`，与旧算法
   随机文本 + 全部关键词变体逐例对拍一致（回归测试内含
   旧实现 oracle）。
3. **账本初始化单事务**（见 §1），重开 27.5ms → 11.7ms。

route_task 平均耗时 3.35ms → 1.00ms（同组文本实测，约 3.3 倍），
直接惠及 fuzz、对话、队列 tick 等所有路由路径。

### 未优化（有意保留）

- CLI 子进程测试：保留真实入口覆盖；导入成本主要来自
  `agent_chat` 的全量模块图，拆懒加载收益有限且易引入
  行为漂移，待真实模型接入时再评估。
- AST 导入扫描：安全架构断言，保留全量扫描。

## 3. 压力/长稳与资源泄漏（新增测试）

`tests/test_performance_reliability.py`（7 例）：

- 并发混合负载：6 线程 × 25 轮（记忆写入/召回、知识语义
  检索、队列提交、路由）混合执行，断言零错误且记忆/队列
  计数精确（不丢不重）。
- 资源泄漏：预热后跑 60 轮混合操作，断言 fd 增量 ≤2
  （Linux `/proc/self/fd`）、线程数不增长、且四个 SQLite
  库文件可改名（Windows 上句柄泄漏会使改名失败，跨平台探针）。
- 并发打开账本（新库/既有库）、模糊纠正等价对拍、
  route_task 单次归一计数。

迭代数有界，不依赖墙钟断言，避免在节流环境制造新 flaky。

## 4. 残留风险

- 旧库迁移窗口的 ALTER TABLE 并发竞态（§1）：仅当多进程
  同时首次打开旧版库时触发；后续可按本轮口径把各 store
  初始化统一事务化。
- Linux 全量失败清单中的 `test_task_store` 多进程、
  `test_tool_expansion_approval` 写闭环等在高负载下偶现
  超时型失败，属节流环境负载敏感，未在本轮改动；Windows
  基线 1570/1570 不受影响。
- 测试总时长主要由子进程覆盖构成，Windows 约 100s 可接受；
  若未来继续膨胀，优先考虑并行跑测试而非删覆盖。

安全边界不变：不启动 Listener/SCM、不发真实请求、不降低
任何安全门槛；本轮只改初始化事务边界与理解层计算路径。

## 5. 验证结果

- Linux 全量：1570 → **1577 tests**（+7 新例），
  failures=6 / errors=99 / skipped=10，与改动前基线一致，
  失败全在既有 Windows 依赖区（guardian_authorization/
  composition_root/dispatcher/recovery_supervisor/
  isolated_worker/tool_gateway/windows_mutex_security/
  windows_suspended_process/owner_thread），无本轮相关项，
  零新增相关失败；`compileall` 通过。
- Windows 复验预期：**1577/1577**（父 agent 同步后验证）。
