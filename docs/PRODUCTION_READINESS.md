# 生产就绪准备（v0.6 第一轮）

本文件是生产 Listener/SCM 上线前的准备口径，**不构成上线批准**。
生产安装/启动仍须 Cameron 单独批准；本轮只生成清单与脚本、
定义 UNKNOWN 处置流程、聚合上线前检查，不启动任何生产服务。

## 1. 上线清单

`py tools\production_readiness.py checklist [--json]` 输出五阶段清单
（preflight → approval → install → verify → rollback），结构校验
保证：批准门在安装项之前、每个安装项带回滚说明、全部手动执行
（`auto_execute=False`）、H2-D 七项 NOT TESTED 逐项列为 blocking。

要点：

- preflight：doctor 无 fail、整合验收全 PASS + Windows 全量全绿、
  备份 verify/drill 通过、UNKNOWN 存量为零、生产入口
  `tools/production_service_entry.py` 已实现并通过审计
  （**当前未实现，本项未满足**）。
- approval：Cameron 单独批准原文留存（服务名/启动方式/回滚窗口）。
- install：Guardian `XGPlatformGuardian` 与 Gateway
  `XGPlatformGateway` 以各自 `NT SERVICE\…` 账户安装、手动启动
  （DEMAND_START），首启由 Cameron 现场手动进行。
- verify：H2-D 七项现场验收逐项留证据（见
  `docs/H2D_ACCEPTANCE_R1.md`），FAIL 保留现场，不得以离线测试
  替代；另做 UNKNOWN 处置演练与健康/审计链复查。
- rollback：停止并删除两服务（不删数据）、必要时备份恢复、
  UNKNOWN 复查（隔离项不得自动清除/重放）。

## 2. 演练脚本（只生成不执行）

`py tools\production_readiness.py scripts` 把三个脚本原子写入
`data/` 并报 sha256，生成过程不执行：

| 脚本 | 作用 | 默认行为 |
|---|---|---|
| `production_rehearsal.ps1` | 查两服务状态 + doctor + 就绪聚合 | 只读，无系统变更 |
| `install_production_services.ps1` | 安装两服务（手动启动） | dry-run 只打印计划命令 |
| `rollback_production_services.ps1` | 停止并删除两服务（不删数据） | dry-run 只打印计划命令 |

安装/回滚真正执行须同时满足：Cameron 已单独批准、管理员
PowerShell、显式 `-Execute`、交互终端输入确认短语
（`INSTALL PRODUCTION` / `ROLLBACK PRODUCTION`）。安装脚本另有
硬前置：生产入口文件存在（当前不存在，必然拒绝）、同名服务
不存在（拒绝覆盖）。脚本内容固定模板，运行前逐行审阅。

## 3. UNKNOWN 审计 OS 证据处置流程

背景：请求结果未知时 Guardian ledger 把请求置为
`UNKNOWN_QUARANTINED` 并锁存隔离围栏；重启对账永不自动恢复、
永不重放（H2-D 已验）。处置只能走证据门：

1. **发现**：`py tools\production_readiness.py unknown-scan`
   只读扫描 `data/` 下 ledger，报 UNKNOWN 存量与围栏状态，
   不建库、不写库。存量非零或围栏锁存时 doctor 安全门 warn，
   上线聚合列为硬 blocker。
2. **取证**：由受信 OS adapter 对四类资源逐项观察并签名：
   `worker_terminated`、`pipe_closed`、`job_closed`、
   `worker_handles_closed`。每条证据含 adapter_id、观察值、
   带时区观察时间、nonce 与 HMAC 签名（密钥只在 adapter
   托管内，见 `guardian_ledger.OSAdapterEvidence`）。
3. **组包校验**：证据包 JSON（≤256KB）先过结构校验：
   `py tools\production_readiness.py unknown-validate --file <包>`
   ——四类齐全、签名摘要格式、时间不超前、nonce 不重复、
   审计记录 id 与审计员签字齐全，任一缺失判定保持隔离
   （`keep_quarantined`，退出码 2）。结构校验不替代签名核验。
4. **审计签字**：审计员独立复核证据与现场，给出审计记录 id
   并签字；无签字不得清除。Cameron 知情确认。
5. **执行迁移**：由既有 Guardian ledger 证据门核验签名后迁移
   `UNKNOWN_QUARANTINED → RESOURCES_CLOSED → CLOSED`，围栏
   须绑定最新 LATCH 的审计记录才能清除（append-only 留痕）。
   本轮工具不写 ledger、不清除隔离。
6. **复查**：再次 `unknown-scan` 确认存量归零、围栏状态与
   审计链完整后，才允许恢复正常派发/上线流程。

铁律：证据不足保持隔离；永不自动清除、永不重放未知任务；
不得删库/改行洗白（审计链与触发器会留痕并拒绝）。

## 4. 上线前检查聚合

`py tools\production_readiness.py readiness [--json]` 或
`py tools\doctor.py --production-readiness`：聚合 doctor 结论、
清单校验、演练脚本是否已生成、UNKNOWN 存量与 blockers。
结论最多 `ready_for_approval`（准备项全清、只剩现场验收与
批准）；有硬 blocker（doctor fail / 清单校验失败 / 生产入口
未实现 / UNKNOWN 存量 / 围栏锁存）时结论 `not_ready`、
退出码 1。当前预期 `not_ready`：生产入口未实现、H2-D 现场
验收未做、Cameron 批准未下——这正是如实口径。
