# 轩哥AI智能体平台 · v1.0 上线清单（草案记录）

> 当前版本 1.1.0（正式版，2026-12-27 发布；Windows 复验 2427 passed、9 skipped，整合验收 45/45 PASS）；本清单保留为发布草案记录，状态 draft_not_approved。
> 本清单是草案，不构成上线批准：全部条目 pending、auto_execute=False；正式发布已由 Cameron 批准，生产能力仍逐项单独批准。
> 生产 Listener/SCM、真实远程模型、联邦互联、OKX 实盘各自仍须单独批准，v1.0 发布不自动开启任何一项。

## 发布前检查（preflight）

- [ ] `preflight-windows-full`（blocking）Windows 全量测试全绿（连接恢复后复验，不以 Linux 基线冒充）
  - 证据：Windows 全量 Ran/OK 输出与测试数记录
  - 命令：`set PYTHONPATH=src&& py -m unittest discover -s tests`
- [ ] `preflight-acceptance`（blocking）整合验收全 PASS（项数与手册一致）
  - 证据：验收 PASS 数与 caveats 披露记录
  - 命令：`py tools\acceptance.py`
- [ ] `preflight-doctor`（blocking）doctor 全检无 fail（warn 均为已知项并记录）
  - 证据：doctor 报告结论与逐项结果留存
  - 命令：`py tools\doctor.py`
- [ ] `preflight-backup`（blocking）发布前备份 verify/drill 通过，签名密钥与联邦检查点密钥另行保管
  - 证据：备份包 sha256、验签与恢复演练结果
  - 命令：`py tools\backup.py create`
- [ ] `preflight-unknown-zero`（blocking）UNKNOWN_QUARANTINED 存量为零（或逐项完成审计处置）
  - 证据：unknown-scan 输出；非零时按处置流程留痕
  - 命令：`py tools\production_readiness.py unknown-scan`
- [ ] `preflight-security-audit`（blocking）最新安全审计残余逐项确认（接真实能力前处理对应项）
  - 证据：审计报告残余清单与处置/接受记录
## 整合演练（drill）

- [ ] `drill-end-to-end`（blocking）全平台整合演练端到端全 PASS（对话→目标→协作→报告→备份）
  - 证据：integration_drill e2e 逐段结果
  - 命令：`py tools\integration_drill.py e2e`
- [ ] `drill-fault-recovery`（blocking）故障恢复演练全 PASS（崩溃回收/损坏检出/回滚）
  - 证据：integration_drill fault 逐段结果
  - 命令：`py tools\integration_drill.py fault`
## 批准门（approval）

- [ ] `approval-cameron-v1`（approval）Cameron 批准发布 v1.0.0（范围与回滚窗口留存）
  - 证据：批准原文留存；无批准不得进入 launch 阶段
- [ ] `approval-production-listener-scm`（approval）生产 Listener/SCM：单独批准才可安装/启动（v1.0 发布不自动开启）
  - 证据：单独批准原文；未批准时保持未启动并如实标注
  - 回滚：py tools\production_readiness.py readiness
- [ ] `approval-real-model`（approval）真实远程模型：单独批准+预算上限才可启用（默认 Mock/本地回环）
  - 证据：单独批准原文与预算/熔断配置记录
- [ ] `approval-okx-live`（approval）OKX 实盘：只读→模拟→小额实盘分阶段单独批准，永不开启提币权限
  - 证据：单独批准原文、限额与 kill switch 记录
- [ ] `approval-federation-transport`（approval）联邦互联传输：单独批准+非对称签名/公钥钉住就绪才可接网
  - 证据：单独批准原文与对端公钥钉住记录
## 发布（launch）

- [ ] `launch-version-bump`（manual）版本号统一 1.0.0（__version__/pyproject/README/CHANGELOG/控制台/doctor/发布包同口径）
  - 证据：版本一致性校验与测试基线回填记录
  - 命令：`py tools\doctor.py`
  - 回滚：回退版本提交并重新导出发布包
- [ ] `launch-package-export`（manual）发布包导出并 verify 通过（不含 data/密钥，清单哈希一致）
  - 证据：发布包文件名、sha256 与 verify 输出
  - 命令：`py tools\export_package.py`
  - 回滚：删除问题发布包，以上一版包为准
- [ ] `launch-github-sync`（manual）GitHub 私有仓库同步 v1.0.0 全部文件
  - 证据：推送提交 sha 与文件清单核对记录
  - 回滚：以 GitHub 上一提交为回退基线
## 发布后验证（verify）

- [ ] `verify-post-launch-health`（manual）发布后健康分/审计链/告警中心复查
  - 证据：health 与 verify-chains 输出
  - 命令：`py tools\health.py`
- [ ] `verify-acceptance-rerun`（blocking）发布后整合验收+整合演练复跑全 PASS
  - 证据：acceptance 与 integration_drill all 输出
  - 命令：`py tools\integration_drill.py all`
## 回滚（rollback）

- [ ] `rollback-from-backup`（manual）回滚：从发布前签名备份恢复（预览+确认，恢复前自动备份）
  - 证据：恢复预览清单与确认记录
  - 命令：`py tools\backup.py restore <备份包>`
- [ ] `rollback-unknown-recheck`（blocking）回滚后 UNKNOWN 复查：隔离项不得自动清除/重放
  - 证据：unknown-scan 输出与审计处置记录
  - 命令：`py tools\production_readiness.py unknown-scan`

校验：`py tools\integration_drill.py checklist`（结构校验：批准门在 launch 前、回滚齐全、永不自动执行）。
