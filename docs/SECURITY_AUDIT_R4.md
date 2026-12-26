# 安全审计 R4（v0.4/v0.5 新模块复核）

日期：2026-12-26。基线：Windows 1837/1837。
范围：local_assistant / data_backup（签名加密）/ local_console（手机端）/
quant combo·risk-budget·decay / agent_goals（终身预算）/ skills（风险门）/
federation 审计链 / knowledge 版本溯源 / retrieval_eval / 记忆衰减，
三路独立只读审计（A 本地模型·备份·控制台，B 量化·预算·技能，
C 联邦审计链·知识·检索），关键假设均以隔离探针实证。
威胁模型：本地恶意进程/预置文件、不可信任务文本与模型输出、
状态文件/DB 篡改、畸形与极端输入、资源耗尽、恢复竞态。
本轮不启动 Listener/SCM、不发真实请求、不降低任何安全门槛。

## 一、FAIL：真实问题（本轮已修复）

### A 路 local_assistant / data_backup / local_console（中危 12 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | summarize/review 的 goal 拼在不可信定界之外，可注入指令区操纵审查建议 | goal 单独定界+定界符中和+标注不可信；先限长再净化；非字符串报错 |
| M2 | 中 | 任务产出全文进未验证回环无脱敏，总结回显后落库 | 进提示前/模型输出/Mock 抽取/审查证据均脱敏疑似密钥（sk-/AKIA/JWT/Bearer/赋值形态），`*_env` 变量名不误杀 |
| M3 | 中 | 备份 JSON 密钥排除可绕过（畸形 JSON/非字符串值/嵌套 pass） | 解析失败/超限 fail-closed 排除；密钥键词组件判定（补 pass/pwd/passwd）下递归扫描任意标量/容器；重复键逐对查 |
| M4 | 中 | 备份源目录 symlink/junction 不查，复制 TOCTOU 跟随链接带出包外文件 | 源目录与 backup_dir 链接/联接直接拒绝；O_NOFOLLOW 打开核身份+哈希比对，Windows 回退复核；staged JSON 复扫，竞态含密钥整包中止 |
| M5 | 中 | 恢复 pre-backup 轮转删掉正在恢复的源备份 | 轮转排除源包（不占 keep 配额），新包受保护 |
| M6 | 中 | 解压不复核条目哈希，验签与解压间换包竞态绕过签名；整条目入内存 | 逐条流式写 O_EXCL tmp 边算 sha256，与 manifest 一致才改名落盘 |
| M7 | 中 | 真实恢复非原子，中途失败留混合状态，sqlite 侧车先删后拷 | 全部先同盘 staging 校验+现网回滚副本再批量 replace，侧车在 replace 成功后删，失败尽量回滚并报告已覆盖清单 |
| M8 | 中 | 控制台审计静默失效；坏 Host 无限流可灌爆审计库；轮询审计无保留 | bad Host/坏 token/CSRF 共用失败限流池（超限 429 不逐条记）；审计失败写响应标注 audit_failed、页面 503；超 10000 行整库轮转归档（保留 5 份） |
| M9 | 中 | 轮询无条件重渲染审批区+确认框无路径/哈希，误批风险 | 审批签名未变不重渲染；confirm 带路径+content_sha256 前缀 |
| M10 | 中 | 恢复预览只报计数，sensitive 漏状态文件 | CLI 打印 overwrite/new/敏感全名单；sensitive 补 tasks.json/*_state.json/paper_trading |
| M11 | 中 | 签名密钥弱/预埋被接受、无大小上限，Windows 无 ACL | 拒低熵密钥、限 16KiB 读；Windows ACL 未强制如实标注 acl_warning（见残余） |
| M12 | 中 | 空源备份照常成功并轮转删旧备份；创建侧无大小上限 | 空源拒绝且不轮转不建目录；创建侧条目/总字节上限与恢复侧一致 |
| 低危 | 低 | 加密 tmp 可预测跟随链接、arcname 保留名/超深/kind 不一致、manifest 对账缺失、collect 加密误标、overview 字段过宽、kvRows raw 通道、注入 token 弱、回显终端注入 | 逐项修复：O_EXCL 唯一 tmp、保留名/深度/组件/kind 校验、file_count 对账（verify 标注、恢复拒绝）、魔数判定、SQL 截断、删 raw 通道、token 熵等价口径、回显净化 |

### B 路 quant / agent_goals / skills（高危 3 + 中危 10 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | 技能状态/catalog tmp 名可预测，预置 symlink 截断任意文件 | 唯一随机 tmp+O_CREAT\|O_EXCL\|O_NOFOLLOW+0600+fsync 后 replace；技能/状态/安装包单次围栏限长读 |
| H2 | 高 | 量化衰减/组合 O(n·w) 算法 DoS，CLI 上限校验前生成/加载大输入 | --candles/--files/--equities 上限且校验在生成/加载前；rolling/趋势/MR 全改 O(n) 前缀和滑动窗口+运算预算拒绝 |
| H3 | 高 | 终身预算迁移回填覆盖显式低上限，旧行 NaN 打崩全库、Infinity 放大到硬顶 | 只回填 NULL 列；非法旧行 fail-closed 最小额度、超大 clamp、坏 status 记 failed；default_lifetime_budget 自身校验 |
| M1 | 中 | 单步成本可大幅超支，垃圾成本只记最低价 | 记账封顶剩余额度并停机；非法/NaN/负数成本按全额预算记账 |
| M2 | 中 | 执行后记账前崩溃不计终身用量；recover 可与活 runner 双跑 | 执行前落 intent 步记录（崩溃也计数）后更新同行；运行租约+状态条件更新+心跳，recover 标记 interrupted |
| M3 | 中 | 目标 DB 行无条件信任，篡改上限/状态/成本行直接生效 | 读行 clamp 硬顶+status 白名单+计数校验；非法成本行按全额计；update 状态机（completed 不可复活） |
| M4 | 中 | 终身预算只绑单个 goal_id，克隆目标重置额度 | 同 title+description 家族共享终身用量（上限取最小），耗尽后克隆拒绝；全局目标/步数/成本上限 |
| M5 | 中 | 目标一步放大为技能 8 步只记 1 份预算 | executor 回报实际技能步数（step_units 落库），按实扣步数与成本 |
| M6 | 中 | 技能启用不绑内容，换包升级继承启用、预置 enabled 迎候未来技能 | 启用绑定内容哈希，内容/风险变化自动失效；保存清理不存在的记录；旧 list 形式下次保存绑定（见残余） |
| M7 | 中 | 技能状态并发丢更新，默认禁用/disable 可被覆盖 | 跨进程文件锁内读-改-写（状态与 catalog，固定加锁顺序） |
| M8 | 中 | 长驻控制台技能门快照过期，disable 后仍可执行；SkillRunner 不查门 | 每次匹配前全量重读技能+状态复验，坏包 fail-closed；SkillRunner 注入启用判定复验+工具白名单复验 |
| M9 | 中 | 趋势信号稀疏桶/长间隙伪完整、过期敞口 carry-forward | 桶内时间戳连续间距校验，稀疏/间隙桶丢弃；信号最大存活一个周期；跨间隙收益不计 |
| M10 | 中 | 极端有限输入产生 inf/NaN/未捕获异常，JSON 非法 | 派生量有限性校验/封顶；candle ts 须 int 拒 bool、价格有界；CLI allow_nan=False，异常转拒绝码 2 |
| 低危 | 低 | 被禁 elevated 被 standard 劫持、catalog 谎报、install 保留名假成功、skill_enabled 未传 fail-open、名称终端注入、risk-budget 别名/杠杆/舍入、验收条目与查询无界 | 逐项修复：被禁匹配优先拦截、catalog 交叉校验、保留名拒绝+失败回滚、未传恒 False、控制字符拒绝、名称归一去重+杠杆默认拒绝+向下舍入、条目限长+查询限量 |

### C 路 federation 审计链 / knowledge / retrieval（高危 2 + 中危 6 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | NULL 哈希回填洗白：audit-verify 本身把伪造/篡改行编入链尾销毁证据 | ensure 只在链列新建时一次性回填；已有链列 NULL 行不回填、verify 报 issue、record 拒绝追加；list/verify/status 真只读不建库 |
| H2 | 高 | 审计链无锚点无密钥：尾删、删库、整链重算均不可检出 | 联邦链头检查点（rows+head_seq+head_hash）HMAC 签名存 DB 外文件+独立密钥（O_EXCL/0600/低熵拒绝）；record 前后校验检查点；尾删/删库/重算/NULL 插入均失败；有行无检查点报 issue，下次 record 迁移建检查点；其他链 docstring 口径修正 |
| M1 | 中 | identity 先落盘后审计，审计失败留无留痕身份且重试不补 | 先审计后落盘；已有身份无审计行补记，补记失败 fail-closed |
| M2 | 中 | 审计预览可入敏感原文与伪造日志行（换行 namespace） | detail 先限长 2KB；预览剥控制字符，只保留白名单结构化令牌且 value 格式校验，reason 原文不入链 |
| M3 | 中 | 知识版本来源可跨类型接管，旧版回退无单调性校验 | 唯一键/分组含 source_type（旧库迁移）；回退切换要求 fetched_at 不早于当前版或显式 allow_rollback |
| M4 | 中 | content_hash 从不复验，摘要/标题篡改由引用哈希背书 | provenance_hash 覆盖 title/source/type/summary/content_hash；读时全文复算，不符标 verified=False，引用标注未验证 |
| M5 | 中 | 标注集/add-file 硬链接绕过+TOCTOU+无界读 | 单次 fd 限长读（O_NOFOLLOW+fstat，256KB/512KB），硬链接拒绝 |
| M6 | 中 | 检索评估对真实记忆非只读（purge+刷访问计数）且索引反复重建 | 只读召回模式（不 purge 不计访问），评估强制只读代理，索引缓存复用 |
| 低危 | 低 | verify 坏行崩溃、chain_seq 无唯一约束、history 截断漏当前版、EvalCase 直构造绕过、只读命令构造副作用、decay 静默截断/预览泄漏、坏时间戳 fail-open、标题终端注入、超长截断哈希、SQLite URI 注入面 | 逐项修复：坏行报 issue、唯一索引、history 分页+当前版必含、直构造复验+ranking 封顶、惰性构造、truncated 标志+预览净化+坏时间戳标记、控制字符拒绝、超长拒绝入库、as_uri 拼接 |

## 二、残余风险（未修复，注明原因）

| 编号 | 严重度 | 风险 | 现状 / 后续 |
|---|---|---|---|
| F01（余） | 高 | 联邦无非对称签名，对端身份不可核验 | 同 R3：已 fail-closed 到人工确认；接任何传输前 Ed25519+公钥钉住（需 Cameron 批准） |
| C-H2（余） | 中 | 审计 DB+检查点+密钥三者同删不可检出；record 提交后检查点写入前崩溃留不一致 | 靠文件权限/备份策略；不一致后续 fail-closed 需人工处置，不自动洗白。备份须连同检查点+密钥一起 |
| A-M11（余） | 中 | Windows 签名密钥/检查点密钥 DACL 未强制（0600 在 Windows 无效） | 已明示 acl_warning；靠 data 目录 ACL，后续可做 icacls 收紧 |
| B-M6（余） | 中 | 旧格式未绑定 enabled 在下一次状态保存前仍放行 | 迁移口径防误杀已启用技能；保存后绑定哈希。能写状态文件者本就能直接 enable |
| B-M2（余） | 中 | 单步执行超 recover stale 阈值仍可能短暂重叠执行 | 租约保证不互相覆盖状态；心跳只在步间刷新 |
| 通用 | 中 | Windows 无 O_NOFOLLOW，链接竞态靠预检+随机名+身份/哈希复核收窄 | 非原子消除；主平台同用户威胁模型下接受并注明 |
| R2/R3 余 | 中 | now 注入、junction TOCTOU（通用）、diff 中部、token 分权、namespace 写授权、沙箱 Windows 限额、web DNS TOCTOU、OCR 引擎无超时、回环冒充 | 同 R3；开启对应功能/接真实模型前处理 |

## 三、PASS：复查无问题的主要面

- local_assistant 默认 Mock 不连接、主输入定界、输出白名单净化、
  审查仅 advisory 不覆盖平台审计、降级标注与退出码 3。
- 备份 HMAC 覆盖 manifest 全字段、密钥不入包、强制验签 fail-closed、
  Encrypt-then-MAC、PBKDF2 600k、zip 条目/arcname 校验主干。
- 控制台仅绑 127.0.0.1、Host 白名单、token 常数时间、CSRF/Origin、
  安全响应头、esc() 全覆盖未发现 XSS、审批哈希绑定一次性执行。
- 技能风险分级不可自报、能力/工具白名单、名称正则防别名绕过、
  显式禁用优先、坏状态 fail-closed。
- 量化无未来泄漏主干、袖套权重和 ≤1、建议只降不升、模拟标注齐全、
  无网络/凭据/OKX 导入。
- 联邦默认 untrusted、记忆默认 deny、委托永不 acceptable；
  知识检索默认只看当前版、FTS/LIKE 无注入、全程参数化 SQL；
  decay_report 本体纯 SELECT 只建议不删除。

## 四、验证

- 回归测试新增 61 例：test_security_audit_r4_a 15、
  test_security_audit_r4_b 23、test_security_audit_r4_c 23。
- Linux 全量：1837 → 1898 tests，failures=6 / errors=99 /
  skipped=10 与基线完全一致（失败全在既有 Windows 依赖区
  guardian/windows/isolated_worker/tool_gateway），零新增相关失败；
  compileall 通过。Windows 复验预期 1898/1898，由父 agent 执行。
- 行为变化：源目录为 symlink/junction 时备份报错；损坏/超大 JSON
  不入包；空源备份报错不轮转；技能内容改动后须重新 enable；
  同名同描述目标共享终身额度；单步超支/非法成本停机；
  量化 CLI 输入上限与杠杆默认拒绝；联邦审计新增检查点文件
  （旧库首次 verify 报有行无检查点，下次 record 迁移）；
  知识同 source 不同 source_type 各自成版、旧 fetched_at 不回滚、
  超 10 万字拒绝入库；评估不再改变记忆访问计数。
