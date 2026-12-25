# 安全加固审计 R1（审计员视角全面复查）

日期：2026-12-25。基线：Windows 1338/1338；Linux 1338（failures=6 / errors=99 /
skipped=10，均为既有 Windows 依赖失败）。
威胁模型：不可信清单/技能/备份/DB 数据、本地网页攻击者、被篡改的本地状态、
畸形输入。正常单用户手工 CLI 输入视为已授权。
本轮不启动 Listener/SCM、不发真实请求、不降低任何安全门槛。

审计分三路：A 工具/能力/审批，B 插件/规则/控制台/技能/调度/目标/对话，
C 输入解析健壮性与注入面。发现分级：FAIL（真实问题，本轮已修复）、
风险（残余风险，未修复或部分缓解，注明原因）、PASS（复查无问题）。

## 一、FAIL：真实问题（本轮已修复，均有回归测试）

### A 组（工具/审批）— tests/test_security_audit_a.py（29 例）

| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| A-01 | 高 | 始终允许可写 `.py`/`src/`/`skills/`/`data/` 状态文件；`config/` 排除大小写敏感，Windows 下 `Config/` 可绕过改策略本身 | auto-approve 硬下限：拒 `.py`、拒 `src/ tools/ tests/ skills/ plugins/ config/` 前缀、`data/` 仅 `data/reports/*.md`；按解析后相对路径、大小写不敏感判定；范围外转人工（不硬拒） |
| A-03/B-09 | 高 | tool_id/capability/risk 与 handler 无绑定，危险 handler 可伪装只读插件工具 | 建立绑定表：插件只能绑已审查 BUILTIN handler 且 capability/schema 精确匹配、risk 必须 read_only；网关工厂校验全部内置配对；闭环运行时复验实际 handler |
| A-04 | 高 | `project.write_text` 的 approval_db 参数任意指定 sqlite，旧/污染队列可执行 | handler 只接受规范 `data/approvals.sqlite3`（链接/reparse/解析不等即拒）；execute 前校验 content_sha256 与 content 一致 |
| A-16 | 中 | paper `reduce_only` 标签可开仓/翻仓，绕过 kill/熔断/保证金 | 按实际持仓判定，reduce_only 不得开仓/翻仓/超量；挂单触发复验持仓与风控；非 bool 拒绝 |
| A-18 | 低 | `enabled: "false"` 字符串被 bool() 转成启用 | registry enabled 严格 JSON bool，非 bool fail-closed；policy 仅 `explicit_approval is True` 算批准 |
| A-10/A-11 | 中 | 只读工具可读 `secrets.json`/`credentials.json`/`token.txt`；extended walk 跟随子目录 junction 读根外 | 类密钥文件名组件级拒绝读/列，grep/search 跳过；walk 剪除 symlink/junction 子目录与链接文件 |
| A-14/A-15 | 中 | web_fetch `allowed_domains=[]` 回退默认域名；继承环境代理使 SSRF 校验失效；OKX 重定向带凭据头、无界响应 | 空集即空集（损坏配置收紧为空+禁用）；web/OKX 禁环境代理；OKX 不跟随重定向、响应 1MiB 有界、复验 https+官方域名 |
| A-02 | 高 | 沙箱 allowlist 含 operator/string，间接属性访问绕 AST 检查；audit hook 不拦删除/重命名 | 移除 operator/string，封 attrgetter/itemgetter/methodcaller/Formatter/get_field 等；audit hook 拦 os.remove/rename/replace/rmdir/mkdir/symlink/truncate/chmod/kill/putenv/posix_spawn/ctypes.* |

### B 组（调度/规则/技能/对话）— tests/test_security_audit_b.py（25 例）

| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| B-01 | 高 | 调度 tick 不复验 DB 定义，篡改 interval=0 可无限 tick，写工具直达 runner | tick 认领前全字段复验（工具 allowlist/间隔下限/类型/arguments 界限）；篡改定义不执行、记失败+告警并禁用该 job；单 tick 上限 100 |
| B-04 | 中 | 规则 enqueue_task 自由文本可路由到报告写入/代码/抓取；task_failed 自循环 | payload 拒绝报告/代码/测试/抓取路由关键词；chat 失败只认 source='chat'，规则自产 queue 失败不自循环 |
| B-10/C-10 | 低 | 规则 tick 丢弃规范化参数、_detect 异常拖垮整格 | 使用规范化返回值执行；_detect 兜底记 detect_failed 不拖垮 tick；executions limit 类型校验 |
| C-01 | 中高 | 技能占位符放大 DoS（2000 占位符×100k 参数→2 亿字符）；param 非 str 崩溃 | param 类型/长度 ≤1000、arguments 总长/占位符数上限、render 输出上限 |
| C-04 | 中高 | 深层 JSON 使技能/插件加载 RecursionError 崩溃对话启动；load_enabled 无上限 | 转 SkillError/PluginError；load_enabled 大小/条数上限；技能 symlink 拒绝、文件数上限 |
| C-07 | 中 | conversation 状态类型混淆崩溃；re.sub 替换串注入（`\g<0>` 展开）；session_id 尾随换行绕过；last_goal 无限递归 | from_state 全字段校验降级；函数替换字面文本；fullmatch；递归深度上限 8 |
| C-05 | 中 | _PATH_RE 二次方回溯（4000 字符 0.21s，单消息可达 ~1s CPU） | 有界线性正则（目录 ≤8 层、段 ≤64）；route_task/handle_text 非 str 抛 ValueError |
| C-07b | 中 | automation slug/daily_at/report_path 正则 `$` 尾随换行绕过 | 改 fullmatch |

### C 组（仪表盘/文档/provider/备份/控制台/记忆）— tests/test_security_audit_c.py（22 例）

| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| B-03 | 中 | 仪表盘数值字段未转义，存储型 XSS（benchmark/goal 字符串脚本原样输出）；无 CSP；_pct 重复定义口径错误 | 数值统一强制转换降级；CSP meta；_pct_points/_pct_frac 拆分 |
| C-02/A-12 | 中高 | submit_report 审批校验前先 mkdir，`../` 可在根外建目录 | mkdir 前校验 output_path 范围，范围外不建目录 |
| C-06 | 中 | document 深 JSON RecursionError、CSV fmean OverflowError 崩溃 | shape 深度上限；缩放安全统计兜底 |
| C-03/C-12 | 中高 | provider 响应无界读、畸形响应多类未捕获崩溃、repr 漏 environ 密钥、key CRLF 头注入 | 2MB 有界读、_parse 全类型校验转领域错误、输出上限、repr 排除 environ/transport、key 控制字符拒绝 |
| C-08 | 中 | task_intake 非 ASCII 签名 TypeError 未认证崩溃；secret=int 变零字节弱密钥 | 签名形状先验；headers 兜底；secret 严格 str/bytes |
| C-09/C-11 | 中 | 记忆一条坏 tags 行全灭召回；LIKE 通配符查询注入；知识库类型混淆崩溃、LIKE 全表扫描 | 坏行跳过；LIKE 转义；参数类型校验；LIKE 扫描上限 |
| B-14 | 低 | 控制台非 ASCII token 500；审计 endpoint 未截断；无 socket 超时 | bytes 常数时间比较返 401；endpoint 截断 200；30s 超时 |
| B-02/B-08/B-15（部分） | 高/中 | 备份 arcname Windows 别名（尾点/尾空格/ADS 冒号/大小写碰撞）；父目录 junction 写出平台外；zip bomb 无上限；cleanup 负保留期删全部 | arcname 逐组件拒绝别名与碰撞；父目录链链接检查；条目数/总解压字节/manifest 上限+流式哈希；负保留期拒绝 |

### 模糊测试 — tests/test_fuzz_inputs.py（6 例，种子固定）

对话路由（600 随机文本+ReDoS 形状+超大输入）、清单加载（120 随机/深嵌套
文件×技能/插件）、规则参数（400 随机 JSON 值）、conversation 状态
（300 随机状态+指代消解）、文档解析（300 随机/溢出/深嵌套）：
畸形输入只允许领域错误（ValueError 子类）或优雅降级，
AttributeError/TypeError/KeyError/IndexError/RecursionError/
OverflowError 等崩溃类型一律判失败。全部通过。

## 二、风险：残余风险（未修复，注明缓解与后续条件）

| 编号 | 严重度 | 风险 | 现状缓解 / 后续 |
|---|---|---|---|
| B-02（余） | 高 | 备份无签名，合法构造的 zip 恢复可覆盖 config/skills/plugins/状态库（完整状态接管） | 真实恢复需 force 且先 pre-restore 备份；别名/链接/zip bomb 已封。后续：恢复前展示将覆盖的配置清单二次确认或签名，需 Cameron 决策恢复体验 |
| A-05 | 中 | 写执行 TOCTOU（父目录换 junction）+ 先记 executed 后写文件，写失败审计误报 | base-hash + 一次性 claim 已有。后续：写后确认再记终态、目录句柄钉住 |
| A-06 | 中 | 人工批准 diff 预览截断 8000 字符，大文件尾部可藏内容 | 内容上限 256KB。后续：批准界面分页看全文/哈希核对 |
| A-07/A-19 | 中 | 网关不查 agent mode（policy 角色直调）、agents 快照不随运行期收权更新 | 闭环层先拦；直调网关需受信代码。后续：网关层 mode 校验+快照刷新 |
| A-08 | 中 | 工具拒绝路径无审计；完成状态不在哈希链内 | 审计先行、链校验已有。后续：拒绝落审计、完成状态入链 |
| A-09 | 中 | now 参数可注入使过期票据复活/绕速率窗口 | 生产调用方不传。后续：API 层钳制 now 不早于真实时钟容差 |
| A-13/A-20 | 中 | 沙箱 Windows 无 rlimit、父进程无界缓冲、test_run/worker 模块影子 | 三层默认关闭；AST+audit hook 已加强。开启沙箱前应补 Windows Job 资源限额与 -I 隔离 |
| A-14（余） | 中 | web.fetch DNS TOCTOU、URL 查询串外泄到 allowlist 域名 | 默认关闭、allowlist+逐跳复验。开启前评估查询串长度/内容限制 |
| A-17 | 中 | paper 挂单不占额度、kill 可被交易者解除、状态文件可伪造 | 模拟盘无真实资金；状态文件已不在 auto-approve 范围。实盘复用前必须修复 |
| B-05 | 中 | 技能自动加载无启用门，宽触发词可劫持任务读项目文件 | 步骤限只读 allowlist、类密钥文件已拒、参数已限长。后续：技能显式启用状态 |
| B-06 | 中 | 控制台 token 经 URL 传递、不过期、无限流 | 绑 127.0.0.1、Host 白名单、CSRF 头、CSP；已加 socket 超时。后续：仅 header 传 token+限流 |
| B-07 | 中 | 目标预算每轮重置可无限重跑、并发 run 双跑、单步成本可超预算 | 步数/成本硬顶、验收门。后续：累计账本+原子认领 |
| B-08（余） | 中 | 备份密钥排除仅看文件名，zip 未加密 | 常见密钥名排除。后续：备份加密或更严排除名单，提醒备份按明文保管 |
| B-11/B-13 | 低 | 复合指令前置分支吞写/交易意图；记忆可被任务文本污染（未来模型提示注入面）；审计 PASS 证明力弱 | 最终仍受工具门限制；记忆沉淀带来源。接真实模型前做不可信内容标注 |
| C-13~C-18（余） | 低 | 个别入口非 str 崩溃、清单文件数/重复键、CLI 深 JSON、SQLite URI 未转义、终端日志注入 | 主要入口已修；其余为本地 CLI 面，影响有限，逐步收敛 |

## 三、PASS：复查无问题的主要面

- 票据：一次性、参数摘要绑定、过期、撤销后拒绝、伪造拒绝。
- 风险分级保留：simulated/write_approved/sandboxed 仅限指定 tool+capability。
- 写门：pending/rejected/expired/stale-base 不执行、速率超限转人工、
  策略缺失=关/损坏=报错。
- 路径：`../`、绝对路径、隐藏组件、`.env`、`secrets/`、尾随点/空格别名、
  最终组件符号链接均拒。
- 默认关闭：web/sandbox 配置 enabled:false 且损坏 fail-closed；OKX handler
  恒 not_enabled；危险工具未显式 enable 不注册。
- web 静态 SSRF：仅 https/443、无 userinfo/IP 字面量、allowlist 精确匹配、
  DNS 公网校验、重定向逐跳复验、响应大小/类型上限。
- OKX：GET-only allowlist、参数白名单、非 GET 拒绝、凭据仅环境变量且脱敏。
- paper：无网络/无真实下单路径、正常路径风控生效、账户名防逃逸。
- 插件清单：能力白名单、仅 read_only、handler 仅内置文本工具、schema 精确
  匹配、保留命名空间拒绝、未知字段拒绝、symlink 拒绝、默认禁用。
- 控制台：硬绑 127.0.0.1、Host 白名单、随机 token 常数时间比较、POST 需
  token+CSRF 头+Origin 同源、64KB body 上限、审批二次确认、CSP 头、页面转义。
- 规则白名单：事件/动作白名单、未知字段拒绝、报告路径限定、notify 不得
  伪造 critical、tick 前复验、冷却/每日上限。
- SQL 注入：全部参数化绑定；FTS 查询 token 化+引号+参数化，无语法逃逸。
- 命令注入：无 shell=True/os.system；git_status 固定 argv。
- credential_store：fullmatch、错误不回显、Disabled fail-closed。
- task_intake 主体：16KB 上限、重复键检测、字段白名单、HMAC+nonce+时间窗。
- 审计哈希链：篡改/删除/插入/重排可检（完成状态字段除外，见 A-08）。
- Guardian 基础面（前轮 G-01..G-11/P0-F/P0-G/H2-D）本轮未发现回退。

## 四、验证

- 新增回归+模糊：82 例全过（security_audit_a 29 + b 25 + c 22 + fuzz 6）。
- 既有测试一处适配：test_tool_expansion_approval 改用规范审批队列路径
  （A-04 修复的直接后果，不留测试后门）。
- Linux 全量与 compileall 结果见本轮交付报告（零新增相关失败为门槛）。
- Windows 复验由父 agent 在 Cameron 电脑执行。
