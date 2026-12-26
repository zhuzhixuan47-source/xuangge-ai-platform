# 安全审计 R2（新模块复核 + R1 残留风险修复）

日期：2026-12-26。基线：Windows 1513/1513。
威胁模型同 R1：不可信清单/备份/DB 数据、本地网页攻击者、
被篡改的本地状态、畸形输入。本轮不启动 Listener/SCM、
不发真实请求、不降低任何安全门槛。

审计分三路只读独立复核：A 手机控制台/调度挂载，
B 协作流水线/语义检索/namespace，C R1 第 2 节残留风险逐项。
注：B 路复现时误触发报告自动批准，在 staging 生成了
`data/reports/platform_report.md`，已删除，未同步。

## 一、FAIL：真实问题（本轮已修复，tests/test_security_audit_r2.py 16 例）

| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| S2-A01/A-06 | 高 | 手机端审批盲批：不展示 diff，决定不绑定内容；diff 截断只留头部 | 审批区展示 diff（转义）+ content_sha256 + 截断警告；decide 必须回传 expected_content_sha256，gate 事务内比对，不符拒绝并审计；diff 改头尾展示+全量哈希入审计 |
| S2-A07 | 中 | 心跳伪造行（`zzzz`/未来时间）掩盖停滞告警 | 按解析时间排序，垃圾/未来行忽略，全无效 fail-closed 停滞；source/status 读时白名单，detail 去控制字符，schema 缺列停滞 |
| B2-01 | 高 | 语义检索 DoS：2000 篇×2 万字重建索引数十秒/近 GB | 语料 500 篇、单篇 4000 字、总字符 100 万、特征 800/篇、词表 6 万上限（高 df 保留） |
| B2-02 | 中高 | 流水线审计 FAIL 前已沉淀经验/复盘记忆 | composite `store_experience=False`，流水线审计 PASS 后才沉淀；直构造模板复验不变量；markers 裸字符串拒绝 |
| B2-03 | 中 | audit_review 可伪造 PASS（capability 不验）；审计员 mode 不验 | review 验 capability∈{task.review,memory.read} 且非审计员自派；协调器验审计员 policy+task.review；registry 硬绑定 safety_supervisor 必须 policy |
| B2-04 | 中 | hybrid 默认全区召回，角色私有记忆串入对话/CLI | hybrid 默认 namespace=shared |
| B2-05 | 中 | 深嵌套 tags_json RecursionError 拖垮召回/语义；importance 篡改碾压排序 | 捕 RecursionError；tags 条数/长度上限；importance 读时 [0,1] 复验；created_at 类型校验；KB 标题/来源/tags SQL 截断 |
| B2-06 | 中 | KB 来源/时间注入，未来文档挤出语料，去重覆盖摘要毒化 | fetched_at ISO 解析+未来拒绝；web 来源须 URL、拒控制字符；去重只刷新时间不覆盖标题/摘要 |
| B2-07 | 中低 | pipelines/ 不在自动批准硬下限，模板可被自动改写 | pipelines/ 加入 AUTO_DENIED_PREFIXES |
| S2-A02/B-06 | 中 | 控制台无限速/无并发上限，审计放大 DoS | 鉴权失败 30/分钟限流 429 且跳过审计写入；并发信号量 32；正确 token 不受失败计数影响 |
| S2-A03 | 中 | query token 对所有 GET 有效 | query token 仅限首页 `/`，API 必须 header |
| S2-A04 | 中 | 请求走私面：拒绝不排空 body、CL/CT 宽松 | 拒绝关连接；CL 严格数字；CT media type 精确；Transfer-Encoding 拒绝；孤代理 400 |
| S2-A05 | 中 | allow_reuse_address Windows 同端口劫持 | allow_reuse_address=False |
| S2-A06 | 中 | 计划任务 `-Execute 'py'` PATH/工作目录劫持；USERNAME 可伪造；-Force 静默覆盖 | 绝对解释器路径+脚本绝对路径；Principal 取 WindowsIdentity；同名异定义拒绝覆盖 |
| S2-A08 | 中 | 脚本生成可预测 tmp 符号链接覆盖任意文件 | O_EXCL 唯一 tmp、fsync、target/data_dir 链接拒绝 |
| S2-A09 | 低中 | 规则包同名异义静默跳过、竞态崩溃 | 同名比对 event/action 不一致报 mismatched；竞态捕获复查跳过 |
| A-05 | 中 | 写执行先记 executed 后写文件，失败误报且不可重试 | 两段终态 executing→(写+fsync+回读哈希)→executed，失败 execute_failed+审计，绝不自动重放；写前紧邻复验目标 |
| A-07 | 中 | 网关不查 agent mode，policy 角色误配能力可直达执行 | issue/invoke 均拒非 orchestrator/specialist；Agent 构造验 mode 白名单 |
| A-08（部分） | 中 | 网关拒绝路径无审计 | 拒绝 best-effort 落 denied 行入哈希链，审计失败不改变拒绝结果 |
| B-07 | 中 | 目标并发双跑；NaN 成本卡 running；单步成本无界 | 原子 claim_run（状态条件 UPDATE）；非有限/超预算单步成本按超限停；cumulative_cost_usd 累计记账 |
| B-02（部分） | 高 | 备份恢复仅 --force，无覆盖清单二次确认 | plan_restore 覆盖/新增/不变+敏感清单+manifest 摘要；CLI 先预览（退出码 2 未执行），--confirm 确认码复验防换包 |
| B-08（部分） | 中 | 密钥排除仅文件名，JSON 内真 key 明文入包 | 密钥名正则扩围（api_key/auth/session/id_rsa 等）；JSON 密钥值扫描排除（*_env 豁免）；manifest 标注 encryption=none 明文警告 |
| B-05（部分） | 中 | 技能未知字段静默忽略（`enabled:false` 无效）、单字触发 | 未知字段拒绝、触发词 ≥2 字、step 字段白名单 |

## 二、风险：残余风险（未修复，注明原因）

| 编号 | 严重度 | 风险 | 现状 / 后续 |
|---|---|---|---|
| B-02（余） | 高 | 备份无签名，伪造包确认后仍可接管 config/skills/状态库 | 清单+确认码只保证知情同意，不认证来源；签名需密钥管理决策（Cameron） |
| B-08（余） | 中 | 备份未加密，DB 内记忆/审批明文 | manifest 明示；加密需口令 UX 决策 |
| B-05（余） | 中 | 技能自动加载无启用门 | 默认值（内置预置启用与否）是行为决策，待 Cameron 拍板；本轮只封未知字段/单字触发 |
| B-07（余） | 中 | 目标预算每轮重置可重跑 | 累计记账已备；终身预算语义待 Cameron 决策 |
| A-09/B2-13 | 中 | now 参数可注入（票据/审批/记忆 purge） | 生产调用方不传；时钟注入改造波及面大，列下一轮 |
| A-05（余） | 中 | 写执行父目录 junction TOCTOU 窗口 | 写前复验缩小窗口；目录句柄钉住需 Windows 专项 |
| A-06（余） | 中 | diff 头尾展示中部仍可藏内容 | 截断警告+哈希绑定；全文分页列下一轮 |
| A-08（余） | 中 | 工具完成状态不在哈希链内 | 改链字段使历史行失效，须链版本迁移 |
| S2-A03（余） | 中 | token 全权不过期、sessionStorage | query 收窄+限流已做；一次性 bootstrap/分权列下一轮 |
| B2-10 | 中低 | namespace 无写授权，任意调用方可写任意角色区 | 靠受信代码传参；接真实模型前做角色绑定 |
| A-13/A-14/A-17 | 中 | 沙箱 Windows 限额、web DNS TOCTOU、paper 风控复用 | 同 R1，开启对应功能前必须处理 |

## 三、PASS：复查无问题的主要面

- 控制台绑定/Host/Origin/CSRF、XSS 转义、CSP、64KB body、
  审批 gate 事务竞态（见 A 路报告）。
- 脚本注入：_ps_quote 单引号翻倍、interval 严格校验、
  生成不执行、Limited+Interactive、IgnoreNew。
- 未启用角色不执行、能力不符 blocked 不换角色、模板
  三段顺序/审计角色/未知字段 fail-closed、namespace
  指定时隔离成立、FTS 参数化无语法逃逸。
- SQL 全部参数化；心跳写入白名单+保留上限；
  规则包经 add_rule 全校验。

## 四、验证

- 新增回归 tests/test_security_audit_r2.py 16 例全过；
  既有测试适配：test_local_console 审批决定带哈希、
  test_data_backup 恢复预览退出码。
- Linux 全量与 compileall 结果见本轮交付报告
  （零新增相关失败为门槛）；Windows 复验由父 agent 执行。
