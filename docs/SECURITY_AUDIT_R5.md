# 安全审计 R5（v0.6/v0.7 新模块复核）

日期：2026-12-26。基线：Linux 1968 tests（Windows 复验待连接恢复）。
范围：production_readiness / asymmetric_signing（Ed25519+公钥钉住）/
性能 R2（索引/并发）/ team_orchestration（竞标/仲裁/绩效）/
visualization / report_export，三路独立只读审计（A 生产就绪·非对称
签名，B 协作·性能，C 可视化·报告导出），关键假设均以隔离探针实证。
威胁模型：本地恶意进程/预置文件、不可信任务文本、状态文件/DB 篡改、
畸形与极端输入、资源耗尽、降级与重放。本轮不启动 Listener/SCM、
不发真实请求、不降低任何安全门槛。联邦传输与生产启动仍未批准，
受理上限仍为 needs_confirmation。

## 一、FAIL：真实问题（本轮已修复）

### A 路 production_readiness / asymmetric_signing（中危 8 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | 撤销/过期/未生效后省略签名不拒绝（降级）；pin_store=None 带签名块放行 | 存在任意钉住记录即要求签名；漏传 pin_store 带块拒绝；回执有记录不回退 HMAC |
| M2 | 中 | signed_at 回填使轮换 overlap/过期失效，旧钥可冒充至信封 TTL | signed_at≤now+300s；pin 窗口与 now 取交集，过期/retiring 超 expires+7天拒绝 |
| M3 | 中 | UNKNOWN 证据包仅结构校验却呈现通过/resources_closed | observed_value 枚举、新鲜度 30 天、未知字段拒绝；structure_ok/clearance_decision=keep_quarantined 恒定，CLI 明示不构成清除依据 |
| M4 | 中 | UNKNOWN 扫描聚合 fail-open（损坏 ledger/截断/symlink/VIEW 静默） | error/截断/围栏非预期/symlink/VIEW 记 blockers 进硬 blocker 与 doctor；真值集判定；嵌套扫一层 |
| M5 | 中 | PinStore 全量复验 DoS 放大（256 把数秒/次、深嵌套 RecursionError） | 已校验缓存、key_id 构造时计算、先查条数、RecursionError 转业务错误 |
| M6 | 中 | PinStore 无完整性，文件编辑/回滚可撤销撤销、重放轮换 | HMAC 签名+独立密钥 pinned_keys.key；带签必验、无签但密钥存在拒绝、旧文件迁移标注 |
| M7 | 中 | 祖先 symlink/junction 未拒、既有父目录权限不收紧、Windows ACL 名不副实 | 目标及全部祖先 link/junction（reparse）拒绝；父目录收紧 0700 或拒绝 |
| M8 | 中 | 生产脚本生成后无完整性复核、混合集、binPath 裸 py、确认短语大小写不敏感 | 全目标先校验后统一落盘+哈希清单 manifest+scripts --verify；binPath 绝对路径；-cne |
| 低危 | 低 | 正则 $ 尾随换行、canonical 键/tuple 歧义、已知弱种子、同钥多实例、证据/proof TOCTOU、空脚本/入口算存在、备份扫描漏 seed | fullmatch、canonical 严化、拒绝测试/弱种子、同钥全局唯一、fd 限长读、内容校验、词表补 seed/signing_key |

### B 路 team_orchestration / 性能 R2（高危 3 + 中危 7 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | 仲裁越界防线可绕过：关键词黑名单+能力无分级，换说法即 upheld | 能力白名单分级（写/交易/代码/未知一律升级）；主张+证据+主题 NFKC/去零宽规范化扫描；英文与同义词纳入；否定邻近豁免 |
| H2 | 高 | 竞标不筛目标安全性，危险目标 assigned/execute，能力可任意覆盖 | 竞标前安全筛，危险 goal/能力 escalated；覆盖须只读白名单，领域不一致 rejected |
| H3 | 高 | 检查点单事务并发窗口误报、领先一行永久砖化、首写崩溃无自愈 | verify 短暂重试复读（瞬态自愈、持续领先 fail-closed 保尾删检出）；恢复须人工显式 recover_in_flight；首写崩溃允许迁移重建 |
| M1 | 中 | 仲裁评分可操纵、0 证据幸存者 upheld、胜出语义含糊、裁决者不校验 | unsafe 前置升级；证据去重+门槛；结构化 winner_mode；校验 arbiter 启用/policy |
| M2 | 中 | 绩效缺数据记 0 罚分、矛盾数据不校验、审计员被建议承接任务 | 缺失维度剔除权重；一致性校验矛盾不评分；policy 不产生 idle/启用建议；自报标注 |
| M3 | 中 | 记忆召回 LIMIT 2000 共享洪水/过期行挤出私有记忆 | 私有/共享分别限额；过期过滤下推 SQL 后再 LIMIT |
| M4 | 中 | verify_chain 双快照不一致、提前停口径矛盾、chain_values 放行重复+缺口 | 单只读事务；truncated 标注；DISTINCT 计数校验拒绝追加 |
| M5 | 中 | 竞标满载误报、领域平局与路由不一致、自报输入无标注 | queued 理由区分+plan-only 兜底；平局复用路由顺序；input_source 标注 |
| M6 | 中 | CLI 模拟命令建 5 个库、plan_only 退出码与 assigned 同为 0 | 轻量构造不建库；plan_only 退出码 3 |
| M7 | 中 | 插入触发器篡改写后不再当场检出 | record 查 sqlite_master 触发器拒绝+写后行数/链头校验 |
| 低危 | 低 | loads 类型静默、domain 类型异常、重复 --load、half-life nan、semantic 建库、告警 dedupe 分裂 | 逐项校验/拒绝/合并/不建库口径统一 |

### C 路 visualization / report_export（中危 6 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | 预算聚合 fail-open：忽略 units、非法成本记 0、耗尽可被掩盖 | 与执法口径对齐（units 求和、Decimal 严格、非法全额、cap=0 利用率≥1、查询失败整段降级不填 0） |
| M2 | 中 | 逐源降级静默，篡改/损坏与无数据不可区分 | source_health 每源状态/错误/回退标注，报告 HTML/PDF/CLI 显式呈现 |
| M3 | 中 | 聚合无超时无行数上限，锁库/大库挂死三处入口 | timeout=1+query_only+progress 总时限、GROUP BY LIMIT、SQL substr、单连接 |
| M4 | 中 | LIMIT 截断无序且总量按截断集求和，大户可被挤出 | 精确 IN 查询、聚合排序后 LIMIT、总量单独 COUNT、truncated 标注 |
| M5 | 中 | reports/DB symlink 重定向、URI 未编码串库 | reports resolve 校验拒绝链接目录；DB URI percent 编码；DB symlink 标注 |
| M6 | 中 | _count Inf OverflowError 打死整个导出 | isfinite+OverflowError 钳制，逐源 try 降级 |
| 低危 | 低 | 标题密钥进报告、成对导出半套/覆盖、利用率 9900%、控制符伪装、CSP 边角、PDF generated_at 无界 | 脱敏+剥离、双 tmp 后 replace+随机文件名、钳制、base-uri/form-action、清洗限长 |

## 二、查过且无问题（要点）
- Ed25519 核心：RFC 8032 向量逐字节一致；小阶/非规范/S≥L 拒绝；域分离、
  key_id 绑定、未钉住自报钥不构成身份、轮换双签与防复用成立。
- 生产脚本：dry-run 默认、批准门在安装前、auto_execute 全 False、
  H2-D 七项齐全、就绪结论上限 ready_for_approval。
- 协作：数值校验扎实（NaN/Inf/bool/超界拒绝）、审计员在正常注册表下
  永不竞标/提案、绩效建议不写注册表/权限；模块无执行消费者。
- 可视化：XSS 转义三处扎实、报告零外部资源 CSP 禁脚本、PDF 对象注入
  不成立、只读参数化查询无 SQL 注入、落盘 O_EXCL+fsync+replace。

## 三、残余风险
- 纯 Python Ed25519 非恒定时间（已如实标注 constant_time=False）；
  接真实联邦传输前换经审计密码库/操作系统密钥库，传输仍须 Cameron 批准。
- 检查点领先一行与尾删一行不可区分：verify 持续不一致 fail-closed，
  恢复须人工核对后显式 recover_in_flight；检查点三件套同删不可检出。
- PinStore/种子/检查点密钥 Windows DACL 未强制（祖先 junction 已拒，
  ACL 继承风险仍在）；pinned_keys.key 须与 pin 文件一并保管，备份不入包。
- 生产脚本确认短语为公开常量只防误触，批准绑定一次性令牌未做；
  production_started 为未实测标注（unknown_not_measured），非实查服务状态。
- 仲裁/竞标关键词扫描为辅助信号，能力白名单为机制防线；下游消费
  裁决/中标结果前仍须走既有审批门，裁决永不构成授权。
- 报告文件 Windows 权限随 ACL 继承；标题脱敏为模式匹配非完备。

## 四、行为变化（需知情）
- pin_store=None 带签名块、撤销后省略签名一律 rejected；旧钥回填信封拒绝。
- PinStore 首次 save 新增 pinned_keys.key；回滚无签名 pin 文件被拒。
- 祖先 junction/symlink 下身份/钉住/脚本落盘 fail-closed。
- 危险竞标目标 escalated、plan_only 退出码 3；绩效矛盾数据不评分。
- 报告文件名带毫秒+随机后缀不再覆盖；reports 为 symlink 导出拒绝；
  无审计库如实标 partial；预算口径变严利用率可能上升。
- UNKNOWN 证据包结构通过不再呈现清除结论，恒 keep_quarantined。

回归测试：tests/test_security_audit_r5_a.py（45）/
test_security_audit_r5_b.py（28）/ test_security_audit_r5_c.py（13），
共 86 例。Linux 全量见 AGENT_RUNTIME 本轮记录；Windows 复验待连接恢复。
