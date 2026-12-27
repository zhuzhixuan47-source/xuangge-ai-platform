# 性能与可靠性 R2（2026-12-26，零成本）

## 1. 全量测试耗时分析与慢测试优化（不降覆盖）

Linux staging 节流环境（1.5 共享 CPU）增量画像（前 800 例
累计 287.7s wall，绝对值不可与 Windows PC 直接比，看构成）：

| 慢例 | 耗时 | 构成 |
|---|---|---|
| test_guardian_ledger 两例多进程竞态 | 各约 60s | spawn 10/8 子进程并行重导入，撞 barrier 60s 超时 |
| test_knowledge_memory_eval CLI | 35.8s | 8 次 CLI 子进程，每次顶层导入 agent_core 全量模块图 |
| test_integration_stress 全旅程/并发/基准 | 5–12s/例 | 混合负载与 CLI 子进程，必要覆盖 |
| test_local_assistant CLI | 5–9s/例 | CLI 子进程 + 模块导入 |
| test_backup_signing_encryption | 6.0s | PBKDF2 600k 迭代（安全参数，不降） |

### 已优化

1. **多进程测试 fork（非 Windows）**：`test_guardian_ledger`、
   `test_guardian_authorization`、`test_performance_reliability`、
   `test_task_store` 的 spawn 改为
   `spawn if os.name == "nt" else fork`。Windows 无 fork 保持
   spawn；Linux 子进程免重导入，barrier 不再撞超时。竞态
   断言（容量上限/单赢家/并发打开）不变。两例 60s 级 →
   相关 32 例合计 4.3s（本机实测，含新 R2 测试）。
2. **knowledge CLI 惰性导入**：`tools/knowledge.py` 顶层只留
   `knowledge_base`；`agent_core`（全量模块图）、
   `retrieval_eval`、`semantic_search`、`web_fetch` 改到对应
   命令内导入，list/search/history/show 不付重导入成本。
   命令行为与退出码不变。
3. **联邦审计 record 单事务 + 去写后全链复验**（见 §3，
   同时是正确性修复）：写后链头由校验结果 + 新 seq 直接
   得出，不再对全链二次 verify。

### 未优化（有意保留）

- PBKDF2 600k 迭代：备份加密安全参数，不降。
- CLI 子进程覆盖与 AST 安全扫描：保留真实入口/架构断言。
- integration_stress 混合负载：有界迭代，保留。

## 2. 数据库索引与查询优化（审计链/记忆/知识/告警）

- **记忆** `agent_memories`：新增
  `idx_agent_memories_ns_created (namespace, created_at DESC)`
  （命名空间召回倒序取最新 2000）与部分索引
  `idx_agent_memories_expires (expires_at) WHERE expires_at
  IS NOT NULL`（purge_expired）。同时 `recall` 命名空间分支
  补齐与语义召回一致的 `ORDER BY created_at DESC LIMIT
  2000`（此前无界全表返回）。
- **知识** `knowledge_docs`：新增
  `idx_knowledge_current_recent (is_current, fetched_at DESC,
  doc_id DESC)`，recent/list/语义语料共用。
- **告警** `platform_alerts`：新增
  `idx_platform_alerts_unacked (acknowledged, last_at DESC)`
  与 `idx_platform_alerts_dedupe (dedupe_key, acknowledged)`。
- **审计链**（全部哈希链表，经 `ensure_chain_columns`）：
  新增 NULL 行部分索引 `idx_<table>_chain_null`（正常链恒
  空）；`chain_values` 拆分聚合使 NULL 检查走部分索引、
  MIN/MAX 走 chain_seq 唯一索引两端、COUNT 走最小索引，
  语义与原单查询完全一致（NULL 洗白/序号断裂仍拒绝
  追加）。实测 20k 行链上 `chain_values` 200 次 0.016s。
- **verify_chain 流式迭代**：fetchall 改游标迭代 + COUNT(*)
  取总行数，长链校验内存 O(1)，issues 上限提前停时 rows
  口径不变。实测 20k 行校验 0.22s。

索引存在与查询计划走索引由 `tests/test_performance_r2.py`
以 EXPLAIN QUERY PLAN 断言（不依赖墙钟，避免节流 flaky）。

## 3. 并发压力与故障注入扩展（含一处真 bug 修复）

新增 `tests/test_performance_r2.py` 10 例：

- 索引存在 + 查询计划（记忆/知识/告警/审计链）、NULL 行
  追加仍拒绝。
- **联邦审计并发 record 不分叉**：6 线程 × 15 条，序号
  1..90 连续、verify 通过。首跑即抓到真 bug：原实现提交
  后独立事务写检查点，并发 record 在窗口内读到「链已
  前进、检查点未更新」误报不一致拒绝。修复为插入 +
  检查点更新同一 `BEGIN IMMEDIATE` 写事务串行化；代价是
  检查点落盘后 commit 失败/进程被杀时检查点领先一行，
  verify/追加 fail-closed 报不一致（与原口径同为
  fail-closed，不洗白，须人工核对）。
- 记忆 + 知识混合并发负载：4 线程 × 20 轮写入/召回/
  入库/检索，零错误、计数精确。
- 故障注入：写锁被占时短超时写入报错且锁释放后恢复；
  审计 DB 截断 verify 报 ok=False 不崩溃；子进程持续
  record 中途 kill -9，链序号/哈希完整（至多检查点
  不一致，不报链损坏）。

## 4. 残留风险

- 联邦审计检查点与 DB 仍非原子（文件 vs 事务）：崩溃
  窗口内检查点领先/落后均 fail-closed，须人工核对后
  处理，不自动修复。
- `record` 写前全链 verify 为 O(n)/条，长链高频写入
  成本线性增长；以检查点锚点 + 链头校验替代全链复验
  会降低中间篡改的追加时检出，暂不做，待真实传输
  批准时评估。
- 旧库迁移窗口 ALTER TABLE 并发竞态（R1 §4）未变。
- Linux 全量失败清单仍为既有 Windows 依赖区口径。

安全边界不变：不启动 Listener/SCM、不发真实请求、不降低
任何安全门槛（PBKDF2 迭代、审计校验、竞态断言均未放宽）。

## 5. 验证结果

- Linux 全量：1933 → **1943 tests**（+10 新例），
  failures=6 / errors=99 / skipped=10，与基线完全一致，
  失败全在既有 Windows 依赖区（guardian_authorization/
  composition_root/dispatcher/recovery_supervisor/
  isolated_worker/tool_gateway/windows_mutex_security/
  windows_suspended_process/owner_thread），零新增相关
  失败；`compileall` 通过。全量 wall 约 90s（优化前同
  环境画像前 800 例即 287.7s，含两例 60s spawn 超时；
  环境负载波动大，作构成参考不作精确对比）。优化后最慢
  例为 PBKDF2 加密往返 5.3s（安全参数保留），其余均为
  CLI 子进程类 ≤2.4s。
- Windows 复验预期：**1943/1943**（父 agent 同步后验证；
  fork 分支在 Windows 走 spawn 原路径，索引/事务改动
  跨平台）。
