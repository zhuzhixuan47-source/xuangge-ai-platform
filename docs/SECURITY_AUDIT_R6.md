# 安全审计 R6（v0.7 收官/v0.8 新模块复核）

日期：2026-12-26。基线：Linux 2080 tests（Windows 复验待连接恢复）。
范围：marketplace（插件与技能市场）/ automation chain（规则链）/
calendar 与 effectiveness（日历投影与效果评估），三路独立只读审计
（A marketplace，B automation chain，C calendar/effectiveness），
关键假设均以隔离探针实证。威胁模型：本地恶意进程/预置文件、
不可信离线清单与任务文本、状态文件/DB 篡改、畸形与极端输入、
并发与崩溃窗口、资源耗尽、降级与重放。本轮不启动 Listener/SCM、
不发真实请求、不降低任何安全门槛。市场永不自动下载/安装/启用，
规则链不构成授权，写/交易永不自动执行。

## 一、FAIL：真实问题（本轮已修复）

### A 路 marketplace（中危 5 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | 依赖求解跨 kind 同名合并、忽略依赖 platform 约束、依赖降级不标注，建议自相矛盾 | 候选池/已装/矩阵按 (kind,name) 分池，依赖默认 plugin 可显式 kind，跨 kind 同名判歧义；Candidate 带 platform 求解过滤；降级标 downgrade 计 breaking |
| M2 | 中 | load_manifest TOCTOU：竞态换 symlink 绕过拒绝、换大文件无界读、换 FIFO 无限挂死、删除 traceback | 单 fd 围栏读（lstat+O_NOFOLLOW/O_NONBLOCK+fstat 复核+限长 read）；Windows reparse+文件身份一致性兜底 |
| M3 | 中低 | collect_usage sqlite 无执行超时/大小上限/跟随链接，递归 CTE 视图可无限挂死 | progress handler 时间步数预算、128MiB 上限、拒 symlink/reparse、agent_tasks 须真表 |
| M4 | 中低 | 插件标题/描述、用量包名、清单 notes 终端注入（ESC/OSC8/bidi） | 文本字段拒 C0/DEL/C1+bidi 与技能统一；用量包名过正则丢弃；CLI 打印转义 |
| M5 | 中低 | 清单/用量降级在 check-updates 等命令静默掩盖，已装包报成未装新包 | 结果携带 inventory_errors/usage_errors 并打印；降级缺失标 unknown 不冒充未装 |
| 低危 | 低 | 求解预算超限整表失败、多根放大；JSON 重复键/语义重复版本/超大整数裸异常；推荐推高风险技能无提示；只看最高版掩盖可用更新、版本位宽不一致整表失败；清单无签名来源未标注、默认清单异常静默当无清单 | 预算降级该包 conflict+全局预算/缓存；重复键/NaN 拒绝、版本规范化查重、异常统一转业务错误；推荐带 risk_level 且 elevated 降权提示；回退次高可行版标注、位宽统一；标 unverified_offline_manifest、默认路径存在即显式校验 |

### B 路 automation chain（高危 1 + 中危 7 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | 并发 tick 无原子认领：4 线程同规则（日限 1/冷却 3600）全部 executed，冷却/日上限/防环全绕过；崩溃窗口重放或无审计 | BEGIN IMMEDIATE 认领事务内复检+pending 账本+条件更新水位，提交后执行再 finalize；pending 唯一索引纵深；遗留 pending 超 6h 转 unknown 不重放；入队/通知幂等键 |
| M1 | 中高 | enqueue payload 黑名单被 NLU 同义词绕过：「搞个报告」→报告写、「上网查」→web.fetch | 原文+归一文双筛，route_task 整句与复合子指令逐段 tool_id 白名单（仅只读），报告/抓取/代码/测试/插件/技能拒绝 |
| M2 | 中 | queue_idle+enqueue 自循环重武装；规则任务失败告警回触发 | idle 事件键排除 rule:% 任务更新；告警排除规则任务来源 |
| M3 | 中 | 陈旧事件重放：新建/重启用下游被 30 天前上游执行立即触发 | enabled_since 基线，只认创建/最近启用后事件；链事件 7 天新鲜度窗口 |
| M4 | 中 | 状态损坏 fail-open：condition 非 dict 变通配、链深非法重置 0、冷却时间垃圾视为无冷却、查询出错日计数 0 | 全部 fail-closed：corrupt 拒绝告警、链深非法 rejected_invalid、时间垃圾拒绝、查询失败与表不存在区分 |
| M5 | 中低 | 规则名可与他人 rule_id 碰撞，链匹配与 CRUD 寻址歧义 | 禁 rule- 前缀/id 形态名与现存 id 同名；source_rule 固化 rule_id；get_rule id 优先 |
| M6 | 中低 | 事件只看最新+LIMIT 50 丢事件；终局跳过每 tick 重报 | 按发生序消费最早未消费（账本去重游标）、SQL 过滤分页；终局跳过推进水位 |
| M7 | 中低 | _today_count 全历史加载逐行解析，记录无保留 | SQL 日界聚合（含 pending/unknown 占额、损坏行计入）；跳过/拒绝记录 180 天保留清理；事件索引 |
| 低危 | 低 | 规则名/消息终端注入；tick_cap 不落库；CRUD 无审计；报告审批 pending 记 executed 计成功传播链 | 拒 C0/DEL、输出剥离 ANSI；tick_cap 落库去重；rule_audit 审计表；pending 记 pending_approval 不计成功不传播 |

### C 路 calendar / effectiveness（中危 5 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | sqlite URI 未转义：data_dir 含 #/? 截断读外部库、在外创建文件、静默报空 | readonly_uri（resolve().as_uri()+mode=ro）；表皆缺失 available=False+warning；查询超时预算 |
| M2 | 中 | effectiveness 把失败洗成 100%：rejected/detect 与非 completed 不进分母不扣成本、文本隐藏 | 分母纳入全部失败类、running 单列疑似卡死、pending 单列、成本覆盖、文本同等披露 |
| M3 | 中 | 无界读取投影 DoS：全表加载、总量上限投影后才生效、per_rule/名称输出无界（100MB 级） | SQL 窗口过滤聚合 LIMIT、源数量上限截断警告、投影前扣预算、字符串截断 120、per_rule 上限标注 |
| M4 | 中 | 损坏行崩溃：深嵌套 RecursionError、interval 10^18 OverflowError、BLOB 排序 TypeError、chains 递归崩 | 限长解析捕获、interval 复验、文本清洗限长、迭代 DFS 限节点、CLI 转退出码 2 |
| M5 | 中 | calendar 不复验定义：okx.trade_place/shell.exec、enabled=2 投影为启用；忽略冷却/日限虚报 288 次/天；过期锚点虚构 | 投影前 tick 同口径复验标 invalid；有效间隔与 daily_limit 封顶；过期只投影下一次补跑+后续 |
| 低危 | 低 | format 终端注入；naive 时区与 tick 差 8 小时；统计无去重/白名单；available 误导/JOIN 失败丢统计；acceptance/doctor 未覆盖新功能、R5 标记子串可伪造、降级源无门槛 | 输出剥离限长；naive 统一 UTC；action 白名单/链深上限/event_key 去重；available 以读表为准、JOIN 降级；验收新增日历效果步（33 项）、R5 结构化校验、降级阈值、doctor 新增检查 |

## 二、查过且无问题（要点）
- marketplace 本体只读：不下载/安装/解包/启用/写状态/联网，无路径穿越与
  zip 面；启用判定复用技能哈希绑定门；清单大小/包数/依赖上限与
  RecursionError 捕获成立；无 HTML/XSS 消费面，密钥不进错误与用量。
- 规则链单线程有界：深度 5、同链一次、自触发排除、跳过不传播、
  tick 上限 20、规则上限 100、冷却下限与日上限严格类型校验；
  动作白名单 tick 前再校验，篡改 shell/交易/写文件被拒绝；
  写/交易同义词下游仍被 blocked_write/planned_only 拦截，SQL 全参数化。
- calendar/effectiveness/chains 全程 SELECT，无执行/网络/写库路径，
  日历不接外部服务；只读命令不建库；参数范围与 manual_minutes
  校验严格；估算恒带 estimate 与假设表；查询最小列，密钥不进统计。

## 三、残余风险
- 离线清单无签名/哈希，真实性靠文件放置权；输出已标注未验证来源，
  notes 为不可信文本，后续若接 agent 自动消费须记录清单哈希与判定。
- Windows 无 O_NOFOLLOW，清单围栏靠 reparse 属性+文件身份一致性
  收窄竞态；sqlite 只读可能读 WAL sidecar（已有大小/预算/真表围栏）。
- 并发认领靠同库事务与 pending 账本；动作执行中崩溃的外部副作用
  （备份轮转/报告落盘）以 unknown 不重放收口，须人工核对。
- effectiveness 统计无哈希链完整性，DB 篡改仍可虚报（已做白名单/
  去重/链深上限）；节省时间为透明假设估算，非实测。
- README 测试基线仍为 2054 与实际不一致，留 v0.8 收官轮统一更新；
  联邦传输、生产 Listener/SCM、真实远程模型、实盘仍未批准。

## 四、回归
新增回归 70 例：test_security_audit_r6_a 29、test_security_audit_r6_b 24、
test_security_audit_r6_c 17（subprocess encoding=utf-8、sqlite closing）。
行为变化：跨 kind 依赖不再互满足、降级计划标 breaking、清单竞态/
异常默认路径显式报错、推荐高风险降权；并发 tick 只执行一次、入队
同义词特殊面拒绝、陈旧事件不触发、损坏状态 fail-closed、报告
pending 不计成功；日历无效定义标 invalid 且次数封顶、效果分母含
全部失败类、验收 32→33 项。Linux 全量见 AGENT_RUNTIME 本轮记录
（基线失败口径不变、零新增相关失败），Windows 复验待连接恢复。
