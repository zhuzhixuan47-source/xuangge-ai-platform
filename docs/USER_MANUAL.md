# 轩哥AI智能体平台 · 用户手册

> 给 Cameron 的使用手册：不用懂代码，照着命令就能自己玩起来。
> 平台默认**零成本、离线**运行：不发真实模型请求、不花钱、不接真实交易。
> 第一次用，先跑一键引导：`py tools\quickstart.py`

---

## 1. 快速开始（5 分钟上手）

在项目目录打开 PowerShell / CMD，依次试：

```powershell
py tools\quickstart.py            # 一键体检 + 健康分 + 演示一轮任务 + 命令速查
py tools\agent_chat.py            # 进入对话，直接用中文下任务
py tools\dashboard.py             # 生成仪表盘，然后浏览器打开 data\dashboard.html
py tools\console.py               # 本地 Web 控制台，浏览器打开打印的带 token 地址
```

对话里可以这样说（自然语言，不用记命令）：

- 「查看项目结构」「读取 README.md」「解析刚才那个文件」（记得上文）
- 「先查看项目结构，再查看系统信息」（复合指令自动拆分）
- 「做一次项目巡检」「搜索包含 Guardian 的文件」「查看 git 状态」
- 「生成报告」「根据知识库，写操作怎么审批」
- 口语也行：「帮我瞅瞅项目结构咋样」「查查包含 Guardian 的文件」；
  错别字也能懂：「巡捡一下」「审记一下系同信息」。
- 带时间/优先级：「明天上午9点紧急查看项目结构」（入队到点执行）、
  「每天9点查看项目结构」「每2小时查看系统信息」（定时巡检）、
  「紧急排队查看系统信息」「查看最近5条任务」。
- 多件事一句话：「查看项目结构和系统信息」
  「查看项目结构之后根据刚才的结果生成报告」（按顺序拆步执行）。
- 缺参数时它会反问你（比如只说「读取文件」），不会乱猜；说「算了」取消。
- 说「不要生成报告，查看 git 状态」只执行后半句。

对话内命令（斜杠开头）：`/help` 看全部，常用的有 `/status` 状态、
`/skills` 技能、`/queue` 队列、`/health` 健康、`/alerts` 告警、
`/approvals` 待审批、`/memory` 记忆、`/knowledge` 知识库、
`/evaluate` 能力评估、`/backup` 备份、`/rules` 自动化规则、
`/context` 对话上下文、`/new` 新会话、`/exit` 退出。

一键引导退出码：环境必需项缺失或平台健康 critical 时非零，脚本/计划任务可据此感知失败，不要把 critical 当成功。

一次性任务不用进交互：`py tools\agent_chat.py 查看项目结构`。
加 `--json` 输出机器可读结果；`--session <名字>` 区分不同会话上下文。

## 2. 对话入口（agent_chat）

- 入口：`py tools\agent_chat.py`（交互）或后面直接跟任务（一次性）。
- 背后是多智能体协作：**总经理**拆任务调度，**研发工程**等角色执行，
  **审计员**只读复核给 PASS/FAIL，结果沉淀进长期记忆，下次能召回。
- 每轮任务都过安全门：只读工具一次性票据 + 审计记录 + 成本门；
  写文件意图会被拦截转审批（见第 11 节），不会直接改你的文件。
- 可选开关（默认关，需你显式加）：`--enable-web-fetch` 允许抓取
  白名单网页、`--enable-code-sandbox` 允许沙箱跑代码/测试、
  `--no-session-executor` 只出计划不执行。
- 本地模型（默认关）：`py tools\agent_chat.py --enable-local`
  才连本机 Ollama 做对话/总结/审查建议，每轮回复标注模型来源
  （本地模型或 Mock 降级）；对话里 `/model` 看当前来源、
  `/ask <问题>` 自由对话、`/review <文本>` 审查建议。模型输出
  仅为建议，永不构成授权、不覆盖审计员结论。

## 3. 本地 Web 控制台（console）

```powershell
py tools\console.py               # 随机端口；也可 --port 8766 指定
```

- 启动后打印一个带 token 的地址，复制到浏览器打开（**不要分享这个地址**）。
- 页面是科技感指挥舱：健康分、告警、待审批、最近任务、目标、记忆、
  技能、插件一屏看全，30 秒自动刷新。
- 能在页面里发对话、确认告警、批准/拒绝写请求（批准要二次确认，
  且批准只是决定，真正落盘仍由智能体工具一次性完成）。
- 对话页有快捷指令（巡检/健康/周报/状态）一点即发，结果卡片化
  显示并带打字机效果；工作台区块可折叠、可搜索过滤；消息页告警
  可「全部确认」或「仅确认 critical」（二次确认）；「我的」页可切换
  深色/浅色主题和字体大小，偏好只存本机浏览器。
- 手机端体验（v0.4）：首页有常用任务一键入口（巡检/健康/周报/
  状态/结构/系统/审批/图表）；点最近任务、工作台任务/队列「详情」
  或审批卡「详情」会弹出底部详情抽屉（任务摘要/产出预览、审批
  diff 与哈希，全部只读转义展示，审批决定仍走二次确认+哈希校验）；
  首屏加载有骨架屏，状态 30 秒自动刷新且后台暂停、失败退避重试，
  工作台顶部有实时刷新状态指示。
- 只绑定 `127.0.0.1`，外网和局域网都进不来；无 token 一律拒绝。
  它**不是**生产服务，不自启，`Ctrl+C` 即停。
- 「我的」页与对话卡片显示当前模型来源；`--enable-local` 启动
  才用本机 Ollama 总结产出，默认 Mock 并如实标注。


### 日常实用化：快捷模板与晨间简报（daily，v1.1）

```powershell
py tools\daily.py templates                 # 快捷任务模板库列表
py tools\daily.py templates --category 日常 # 按分类过滤
py tools\daily.py template code_search --param keyword=route_task
py tools\daily.py template weekly_report --param days=14
py tools\daily.py template-add --id my_check --title 我的巡检 --prompt "巡检 {scope}" --param scope:全部
py tools\daily.py template-remove my_check  # 删除自定义模板
py tools\daily.py briefing                  # 晨间简报（Markdown）
py tools\daily.py briefing --json           # 结构化简报
py tools\daily.py briefing --save           # 落盘 data\reports\morning-briefing-日期.md
```

- **快捷任务模板库**：内置 14 个常用模板（晨间简报/项目巡检/
  健康检查/状态总览/周报/目录结构/代码搜索/文档摘要/知识库
  检索/目标进展/队列状态/待审批清单/备份状态/生成报告），
  一键参数化渲染任务文本并给出路由预览（会走哪个工具、
  是否需审批）。模板**只渲染不派发**：执行仍交对话入口，
  写意图/报告走审批门。参数严格校验（类型/范围/选项、
  路径拒绝绝对路径/`..`/密钥类文件、未知/缺必填拒绝，
  退出码 2）。自定义模板用 `template-add` 添加（占位符
  `{name}`，`--param name:默认值`，无默认值=必填），存
  `data\task_templates.json`，内置模板不可删/不可冒充。
  控制台「发布任务」页有模板列表，点一下填入对话框
  （默认值已填、必填留 `{name}` 待改），不自动发送。
- **晨间简报**：离线只读聚合健康分/问题、未确认告警、
  待审批、队列、自主目标、今日/昨日任务、调度心跳与
  今日建议，输出 Markdown 或 `--json` 结构化数据；
  控制台首页有同口径简报卡。数据源三态诚实标注：
  `ok` 有数据、`uninitialized` 尚无记录（空状态明说
  「暂无」）、`unavailable` 数据损坏/不可读（数值显示
  `-`/None，不拿 0 或示例数据冒充）。简报不确认告警、
  不做审批决定、不推进队列/目标。
- **首页数据真实化（v1.1 复核）**：今日完成/进行中/
  长期记忆等数字全部真实聚合；数据源不可读时显示 `-`
  并标注 `unavailable`，尚无记录时为 0 并标注
  `uninitialized`，最近任务/目标/记忆空状态区分
  「暂无」与「不可读」。

## 4. 仪表盘（dashboard）

「数据图表 CHARTS」区看近 14 天按日完成量柱状、任务成功率环形、工具调用分布、近 7 天×24 小时活动热力、记忆增长曲线、协作（智能体任务量与审计裁决）、绩效（每日成功率）、预算（目标终身预算利用率）与趋势异常标注（中位数/MAD 稳健口径，只标注不处置）；控制台工作台有同样的图表卡，手机端首页运行状态下有近 14 天每日完成迷你趋势。数据全部真实聚合，某个数据源缺失时对应图表自动降级为空。报告可离线导出：`py tools\report_export.py both` 生成自包含 HTML（可打印）+ PDF 指标摘要骨架到 `data\reports\`。

```powershell
py tools\dashboard.py             # 生成 data\dashboard.html
```

- 自包含静态 HTML（无外部资源，离线可开），深空指挥舱风格。
- 内容：平台状态灯、健康与告警、任务成功率、目标、技能、插件、
  队列、规则、知识库、备份、性能基准、策略回测（模拟，非实盘）。
- 数据缺失或损坏时对应区块降级显示，不会整页崩。

## 5. 技能（skills）

技能是预置的多步只读流程，触发词命中自动执行：

```powershell
py tools\skills.py list                       # 看有哪些技能+启用状态
py tools\skills.py show project_inspection    # 看技能详情
py tools\skills.py run project_inspection     # 直接跑项目巡检
py tools\skills.py catalog                    # 技能目录（分类/版本/评分）
py tools\skills.py search 巡检                 # 目录检索
py tools\skills.py install-local <包.json>     # 本地包校验后入库
py tools\skills.py enable <名称>               # 显式启用高风险/新装技能
py tools\skills.py disable <名称>              # 禁用技能
```

内置八个：`project_inspection` 项目巡检报告、`code_review` 代码审查（只读）、
`document_summary` 文档摘要、`log_troubleshooting` 日志排查、
`config_audit` 配置审计、`data_quality_check` 数据质量检查、
`weekly_report` 周报生成、`dependency_health_check` 依赖健康检查。
对话里说「做一次项目巡检」也会触发；「生成周报」等高风险技能
须先显式启用（见下）。
技能目录在 `skills/catalog.json`（分类/版本/评分索引，与已装技能
严格交叉校验，漂移报错）。技能只能声明只读能力，写/交易能力在
加载与安装时就被拒绝。**启用门（风险分级）**：含内容读取步骤
（读文件/grep/解析文档，产出文件内容）的技能为高风险
（elevated，如周报/代码审查/文档摘要等七个），**默认禁用**，
`py tools\skills.py enable <名称>` 显式启用后才可触发/执行；
仅元数据步骤的 `project_inspection` 为标准风险，默认启用。
`install-local` 新装技能一律默认禁用。未启用时对话会拦截并提示
启用命令；状态存 `data/skill_state.json`，显式禁用优先。

### 多智能体协作（collaboration）

任务按领域自动派给专长角色：工程类给研发工程、行情/回测给量化研究、
新闻情报给全球情报、营销文案给商业运营、桌面操作给电脑自动化。
未启用的专业智能体只给研究规划、不执行；审计员只读复核。

```powershell
py tools\collaboration.py roles                # 团队名册/专长/记忆区
py tools\collaboration.py route 分析 BTC 行情   # 派单预览（不执行）
py tools\collaboration.py pipeline 查看项目结构 # 研究→执行→审计流水线
py tools\collaboration.py memory               # 各角色记忆区统计
py tools\collaboration.py bid 查看项目结构      # 专家竞标模拟（适配/负载/成功率评分）
py tools\collaboration.py assign-batch --sample # 批量竞标负载均衡模拟
py tools\collaboration.py arbitrate --sample    # 冲突仲裁模拟（审计员裁决）
py tools\collaboration.py performance --sample  # 团队绩效评估与角色优化建议
```

竞标/仲裁/绩效均为离线模拟：中标不构成执行授权，未启用角色只能
plan-only 中标，满载任务排队不超载派单；仲裁安全优先（写/交易
主张否决并升级 Cameron），平局升级人工不强行裁决；绩效建议只供
决策，不自动启用角色或改权限。

对话里 `/roles` 看团队、`/collab <任务>` 走三段流水线。各角色有独立
记忆区（经验互不串入），共享区全员可召回。

## 6. 自主目标（goals）

给智能体一个目标 + 验收标准，它自己拆步、执行、审计验收：

```powershell
py tools\goals.py create --title 项目巡检 --description "查看项目结构；查看系统信息" --accept src --accept 系统
py tools\goals.py list
py tools\goals.py run <goal_id>
py tools\goals.py status <goal_id>
py tools\goals.py plan <goal_id>
py tools\goals.py templates
```

- 有步数和模拟成本双预算硬上限，超了自动停并报告，不会无限跑。
- **终身预算**：单次预算之外另有跨运行累计上限（默认单次预算
  10 倍，硬顶 500 步 / 50 USD；create 时可用
  `--lifetime-max-steps/--lifetime-max-cost` 指定）。重跑不重置
  累计用量，终身预算耗尽后拒绝再跑，须
  `run <goal_id> --lifetime-max-steps N` 显式调高才可继续
  （调单次预算不自动放大终身预算）；`list/status` 显示终身用量。
- 验收标记没在产出里出现 = 验收失败，不算完成、不沉淀记忆。
- 进程被杀遗留的 running 目标：`py tools\goals.py recover` 回收标记，
  结果未知绝不自动重放。
- 自主性深化（run 默认开启，`--no-autonomy` 关闭）：复杂目标自动拆
  子目标树（顺序组串行、枚举组并行，叶子带依赖），步数/成本预算按
  复杂度分配到叶子，验收标准分派到相关叶子；`plan` 可先预览不执行。
- 每步产出自检打分（完整性+一致性）：低分自动换策略重试
  （细化表述→换方式，有界且照常扣预算），仍不达标则失败上报；
  被安全门拦截的步骤不自检重试、绝不洗白。
- 经验复用：目标完成且审计 PASS 后成功路径沉淀为模板
  （`templates` 查看）；相似新目标自动复用历史成功路径
  （预算/验收按新目标重算，含写/交易意图的模板拒绝复用）。

## 7. 任务队列（queue）

任务排队、按优先级执行，适合攒一批活慢慢干：

```powershell
py tools\queue.py submit 查看项目结构 --priority 10
py tools\queue.py list
py tools\queue.py tick --once     # 单步消费一个任务（不常驻）
py tools\queue.py status <id>     # 查结果
py tools\queue.py cancel <id>     # 取消还没跑的任务
```

对话里对应 `/queue submit <任务>`、`/queue tick`。
执行仍走全部安全门，队列不构成授权；失败自动进告警中心。
配合定时调度 tick（第 12 节）就能异步排队干活。

## 8. 自动化规则（rules）

IFTTT 式「当 <事件> 则 <动作>」，默认无规则、零自动执行：

```powershell
py tools\rules.py add --name 每日备份 --event schedule --daily-at 03:00 --action create_backup
py tools\rules.py add --name 告警巡检 --event alert_raised --severity critical --action enqueue_task --payload 查看项目结构
py tools\rules.py list
py tools\rules.py tick            # 单步评估全部启用规则
py tools\rules.py disable <id或名称>
py tools\rules.py add --name 备份后报告 --event rule_executed --source-rule 每日备份 --action generate_report
py tools\rules.py chains          # 规则链静态分析（边/环/最长链）
py tools\rules.py calendar --days 7        # 定时任务+定时规则日历投影
py tools\rules.py effectiveness --days 30  # 触发/成功/节省时间估算
```

- 事件：告警产生、任务失败、健康分低于阈值、定时、队列空闲、
  调度停滞、规则执行（规则链：`--source-rule <上游名/id>` 指定
  上游，省略为任意其他规则，`--chain-status failed` 可在上游
  失败时触发）。
- 规则链有界防环：链以 chain_id 传播、同链同一规则只执行一次、
  链深上限 5，成环/超深跳过并留痕（`skipped_chain_cycle/depth`）；
  链中每条规则仍过冷却/每日上限/动作白名单，链不构成授权。
  `chains` 只读分析边/环/最长链/通配与缺失上游警告。
- `calendar` 把定时任务与定时规则投影成未来 1..31 天按日分组
  的日历数据（禁用项标明、超限截断明示、只读不建库）；实际
  执行仍取决于 tick 是否被周期调用。
- `effectiveness` 汇总近 1..365 天规则触发/成功率/跳过/链统计
  与定时任务运行，节省时间为透明假设估算（每类动作人工耗时
  分钟表、失败扣处理耗时），不是实测。
- 动作白名单：入队任务、生成报告（走审批门）、一键备份、发通知告警。
  写文件/交易/shell 等越权动作添加时就被拒绝。
- 有冷却（默认 1 小时）和每日上限防风暴；规则自己产生的告警/失败
  不会再触发自己。挂计划任务周期跑 `tick` 即自动化。

## 9. 插件（plugins）

```powershell
py tools\plugins.py list                    # 默认全部禁用
py tools\plugins.py catalog                 # 插件目录（分类/评分/依赖）
py tools\plugins.py search 数学              # 按名称/分类/工具检索目录
py tools\plugins.py usage                   # 今日用量与配额
py tools\plugins.py enable text_tools       # 显式启用示例插件
py tools\plugins.py enable text_analysis    # 依赖 text_tools，先启用它
py tools\plugins.py enable format_tools
py tools\plugins.py enable math_tools
py tools\agent_chat.py 字数统计：你好世界 hello
py tools\agent_chat.py 提取关键词：智能体平台 智能体平台
py tools\agent_chat.py 情感分析：平台稳定可靠，非常满意
py tools\agent_chat.py 文本摘要：第一句。第二句。第三句。
py tools\agent_chat.py 计算：1+2*3
py tools\agent_chat.py 数值统计：1,2,3,4
py tools\plugins.py disable text_tools
```

内置插件 4 个：`text_tools` 文本处理（字数统计/关键词）、
`format_tools` 数据格式转换（JSON/YAML/CSV 互转，对话示例
「格式转换 json转yaml：{"a": 1}」）、`text_analysis` 文本分析增强
（情感分析/抽取式摘要，依赖 `text_tools`）、`math_tools` 数学计算
（表达式安全求值/数值统计）。目录 `plugins/catalog.json` 带分类与
评分，与清单严格交叉校验防漂移；依赖未启用时插件不能启用，被
依赖的插件不能先禁用。沙箱配额：单插件每日默认 200 次调用 /
100 万输出字符，超限在发票据前拦截，用量记
`data/plugin_usage.json`（只记聚合计数），`usage` 命令查看。

- 插件只能声明只读能力（`project.read`/`memory.read`/`task.summarize`/
  `text.process`），不能伪装内置工具，处理器必须是平台内置受信注册表，
  清单不能声明任意代码路径——插件扩展工具定义，不扩代码执行面。
- 启用后执行仍走票据 + 审计哈希链 + 隔离子进程。

### 插件与技能市场（marketplace，本地离线）

```powershell
py tools\marketplace.py inventory                    # 已装 12 包版本/启用状态
py tools\marketplace.py check-updates                # 对离线清单查更新（不自动更新）
py tools\marketplace.py check-updates --manifest <离线清单.json>
py tools\marketplace.py matrix                       # 依赖/平台兼容性矩阵
py tools\marketplace.py resolve text_analysis>=1.0.0,<2.0.0   # 依赖版本求解
py tools\marketplace.py usage                        # 插件/技能本地使用统计
py tools\marketplace.py recommend --query 文本       # 本地推荐（不自动启用）
```

离线更新清单默认读 `data\marketplace_updates.json`（本地 JSON，
严格校验：未知字段/重复/超限拒绝；不存在时按已装同版本样本
口径）。`check-updates` 逐包判定可更新（patch/minor/major，
major 标破坏性）/已最新/清单未收录/平台不兼容/依赖冲突，
并给出依赖计划；**永不自动下载、安装或启用**，手动取得新包
后技能须重新 `enable`（内容哈希绑定）。`resolve` 对版本区间
约束（`>=min,<max`）回溯求解选最高可行版本，无解给出冲突
原因（退出码 1）；`matrix` 逐格标注依赖满足/缺失/过旧/过新
与平台兼容。`usage` 聚合插件用量与技能运行成功率（待优化
标记）；`recommend` 按评分/常用分类/未启用/可用更新/同类替代
确定性打分并说明理由，只推荐。

## 10. 健康、告警与评估

```powershell
py tools\health.py                # 健康分（100 分制）+ 问题清单
py tools\health.py alerts         # 告警中心
py tools\health.py ack <alert_id> # 确认告警
py tools\health.py verify-chains  # 审计哈希链校验（防篡改）
py tools\evaluate.py              # 任务成功率/审计通过率/技能表现
py tools\evaluate.py --reviews    # 最近任务复盘
py tools\platform_status.py       # 平台状态自检
py tools\doctor.py                # 一键自检：环境/配置/数据/安全门（只读）
py tools\export_package.py        # 导出可移植包到 data\releases\
py tools\benchmark.py --quick     # 性能基准（隔离数据）
py tools\acceptance.py            # 全平台整合验收（隔离沙箱，逐项 PASS/FAIL）
py tools\integration_drill.py all # v1.0 全平台整合演练（端到端+故障恢复+清单草案）
py tools\docs_check.py check       # 文档完整性校验（手册示例/链接/架构/API/迁移）
py tools\docs_check.py generate-api # 由源码重新生成 API 参考
```

健康检查覆盖磁盘、配置、数据库完整性、审计哈希链、记忆/知识库、
未确认告警；问题自动入告警中心。审计记录带哈希链，事后篡改会被发现。

`doctor` 是一键全检（只读：不写数据库内容、不改配置；唯一例外是
SQLite 以只读方式打开 WAL 模式库时可能新建并遗留 `-wal`/`-shm`
sidecar 文件，doctor 会检测报告本次自检期间新出现的 sidecar，
但不会删除——手动删 sidecar 可能丢未 checkpoint 数据或干扰并发
进程，停掉平台进程后由 SQLite 正常关闭处理）：版本号一致、配置
可解析、数据库完整性、安全门状态（网页抓取/沙箱/模型传输是否
禁用、Ollama 本地模型默认禁用、多模态 OCR 默认禁用、
联邦骨架离线默认不信任、本地模型对话默认 Mock 降级、
备份签名与加密默认关、控制台手机端体验零外部资源、
量化组合纯模拟、目标终身预算硬顶、技能风险门高风险默认禁用、
联邦审计链检查点、知识文档版本、检索评估与记忆衰减、
安全审计 R4 残余口径、生产就绪准备、非对称签名与公钥钉住、
性能与可靠性 R2、协作竞标与仲裁离线模拟、可视化报告内存渲染、
安全审计 R5 残余口径、自动化日历与效果只读复验、
插件与技能市场本地离线、自动化规则链有界防环、
安全审计 R4/R5/R6/R7/R8/R9 报告记录（doctor 只核报告结构、未重跑审计）、
全平台整合演练清单草案（全部 pending、不构成上线批准）、
文档完整性（手册示例/链接/架构/API 新鲜度/迁移只读校验）、
多模态深化（语音确认不授权/确认超时丢弃、截图 OCR 禁用零调用、
播报队列脱敏）、模拟盘实验室 paper_lab（回放 seek/帧上限、
robustness 工作量、drill 五场景，合成纸面账户）、
日常实用化（快捷模板只渲染不派发/晨间简报只读三态）、
本地模型实用化（体检/四模板/用量只读检查，未测真实 Ollama
环境；两项核验失败记 fail 不只 warn），
每项警告/失败都带修复建议。以下状态会记 warn 并列明（只报存在
不报值）：写策略偏离基线（单文件 >64KB、>20 次/小时或
denied 为空且已启用）、真实凭据环境变量已设置、高风险技能
已启用、插件已启用——确认是你的显式决定即可，不用时按修复
建议关闭。
`--json` 机器可读，`--strict` 警告也算失败。

发布打包：`py tools\export_package.py` 把核心代码打成可移植 zip
到 `data\releases\`（不含运行数据与任何密钥，包内附逐文件
sha256 清单），`py tools\export_package.py verify <zip>` 校验；
发布前逐项过 `docs/RELEASE_CHECKLIST.md`，版本记录看 `CHANGELOG.md`。
整合验收 `py tools\acceptance.py` 模拟一天使用（巡检/对话/技能/目标/
队列/规则/报告/备份/健康/控制台聚合/doctor/文档一致性，
另含 v0.3 的 Ollama 默认禁用/多模态安全口径/联邦默认不信任、
v0.4 的本地模型对话默认 Mock 降级/备份签名与加密口径/
控制台手机端体验/量化组合纯模拟、v0.5 的目标终身预算/
技能风险门/联邦审计链/知识文档版本溯源/检索评估与记忆衰减/
安全审计 R4 口径、v0.6 的生产就绪准备（不启动生产）/
非对称签名与公钥钉住/性能与可靠性 R2，以及 v0.7 的
协作竞标与仲裁（离线模拟）/可视化报告（离线渲染）/
安全审计 R5 口径，以及 v0.8 的插件与技能市场（本地离线）/
自动化规则链（有界防环）/安全审计 R6 口径，以及 v0.9 的
量化模拟实验室（paper_lab 回放 seek 精确/帧上限、robustness
工作量拒绝、drill 五场景）、多模态深化（语音确认不授权/
确认超时丢弃、截图 OCR 禁用零调用且不派发、播报队列脱敏）、
安全审计 R7 口径，以及 v1.0 的全平台整合演练（隔离离线
端到端+故障恢复真实演练、清单草案不构成上线批准）、文档完整性
（只读校验）、安全审计 R8 口径，以及 v1.1 的日常实用化（模板/简报）、
本地模型实用化（体检/模板/用量）、安全审计 R9 口径只读检查。
审计步只核报告结构记录、未重跑审计。共 45 项），
默认在隔离
沙箱运行不污染真实 `data/`，逐项 PASS/FAIL；隔离模式下
`--data-dir` 会被忽略并在报告中明示。宿主磁盘空间 fail 属
运行环境豁免：不计入判定，但结论降为 `PASS_WITH_WARNINGS`
且 JSON `caveats` 与终行逐项披露豁免项，绝不静默豁免。
`--json` 机器可读，
`--in-place` 才在真实根运行（留下正常运行痕迹）。
智能体每次任务自动复盘，同类任务老失败会自动加验证步骤、允许重试。

v1.0 整合演练：`py tools\integration_drill.py all` 在隔离沙箱
离线跑端到端场景（对话→自主目标→多智能体协作→报告→签名备份→
健康/审计链/控制台聚合，写意图拦截与未启用角色只规划照常验证）
与故障恢复演练（队列/目标崩溃回收绝不自动重放、备份篡改与审计链
篡改检出、损坏数据库 fail-closed、篡改备份拒绝恢复、签名备份
回滚至原哈希），并校验 v1.0 上线清单草案
`docs/V1_LAUNCH_CHECKLIST.md`（`checklist` 子命令，`--markdown`
输出草案全文）。清单只是草案、不构成上线批准：全部条目 pending、
永不自动执行，生产 Listener/SCM、真实远程模型、联邦互联、OKX
实盘各自仍须单独批准。演练不污染真实 `data/`，不启动
Listener/SCM，不发网络请求；`e2e|fault` 可单跑，`--json` 机器可读，
FAIL 退出码 1。

## 11. 审批与写文件（approvals）

智能体想写文件，必须先提交写请求，你批准了才落盘：

```powershell
py tools\approvals.py list            # 待审批请求（含 diff 预览）
py tools\approvals.py show <id>       # 看详情和 diff
py tools\approvals.py approve <id>    # 批准
py tools\approvals.py reject <id>     # 拒绝
py tools\approvals.py policy show     # 始终允许策略
py tools\approvals.py policy off      # 一键关闭始终允许
py tools\approvals.py audit <id>      # 查某请求的审计链
```

- **始终允许**（你已开启）：项目内文本文件 ≤64KB、排除 `config/`、
  代码与技能/插件目录、状态文件时自动批准；每小时 20 次上限，
  超限转人工。`.env`/密钥/隐藏/系统路径永远拒绝。
- 请求有过期时间（默认 1 小时）；目标文件在提交后被改过则拒绝执行
  （防偷换）；批准后只执行一次，全程审计。
- Web 控制台里也能批准/拒绝（二次确认）。

## 12. 定时调度（scheduler）

```powershell
py tools\agent_scheduler.py list
py tools\agent_scheduler.py init-default   # 每日 09:00 巡检 + 每小时系统信息
py tools\agent_scheduler.py tick --once    # 单步：规则→定时任务→队列任务
py tools\agent_scheduler.py alerts
```

平台自身不常驻：把 `tick --once` 挂到 Windows 计划任务周期运行，
就实现无人值守巡检 + 规则自动化 + 队列消费。定时任务只允许只读工具，
失败自动告警。注意：是否挂计划任务由你决定，平台不会自己改系统设置。

一键挂载准备（只生成脚本，不直接安装）：

```powershell
py tools\scheduler_setup.py scripts   # 生成 data\install_scheduler_task.ps1
                                       # 与 data\uninstall_scheduler_task.ps1
# 审阅脚本后自己运行（当前用户身份，不需要管理员）：
powershell -ExecutionPolicy Bypass -File data\install_scheduler_task.ps1
py tools\scheduler_setup.py status    # 调度心跳：上次/下次 tick
py tools\scheduler_setup.py check-stale  # 长时间未 tick 进告警中心
py tools\scheduler_setup.py rule-pack    # 显式添加默认巡检规则包（幂等）
```

挂载后每 5 分钟 tick 一次并落心跳，仪表盘/控制台「调度健康」区与
健康检查都能看到上次/下次 tick；停滞超 30 分钟告警。默认规则包 =
每日 03:00 备份 + critical 告警自动巡检 + 队列空闲报告，同名规则
已存在时跳过不覆盖。卸载运行 `data\uninstall_scheduler_task.ps1`。

## 13. 备份与恢复（backup）

```powershell
py tools\backup.py create         # 一键备份到 data\backups\（HMAC 签名，保留最近 7 份）
py tools\backup.py create --encrypt  # 口令加密导出（默认关，显式开启）
py tools\backup.py list
py tools\backup.py verify <zip>   # 清单哈希 + 强制验签
py tools\backup.py drill <zip>    # 恢复演练：解压校验，不碰现网数据
py tools\backup.py restore <zip>             # 恢复预览清单（未执行）
py tools\backup.py restore <zip> --force --confirm <确认码>  # 真实恢复
py tools\backup.py cleanup        # 数据清理计划（dry-run，只看不删）
```

- 备份含关键数据库、配置、技能、插件清单；`.env`/密钥/token 硬排除，
  绝不入包。包内清单逐文件记 sha256 且带 HMAC-SHA256 签名，篡改
  （含重算清单哈希）恢复前强制验签拒绝。签名密钥只存本机
  `data\.backup-signing-key.json`、绝不入包；换机恢复须一并保管该
  文件，丢失则旧签名备份不可验。旧版无签名备份恢复须显式加
  `--allow-unsigned-legacy` 知情放行。
- 加密导出默认关：`create --encrypt` 后口令经环境变量
  `XG_BACKUP_PASSPHRASE` 或交互输入（绝不走命令行参数），生成
  `.zip.enc`；校验/演练/恢复同样给口令，错误口令直接拒绝。
  口令丢失不可恢复，请另行保管。
- 真实恢复先预览覆盖/新增/敏感文件清单，再 `--force --confirm <确认码>` 执行；未加密备份按明文保管。恢复前自动备份当前数据可回滚；
  恢复前先停平台进程，避免运行中换库。
- 清理默认只出计划；旧审计只导出归档不删行（删行会断哈希链）。

## 14. 知识库与文档

```powershell
py tools\knowledge.py list
py tools\knowledge.py search <词> --semantic（语义混合召回）/ related <doc_id>（相关推荐）；普通检索 py tools\knowledge.py search 审批
py tools\knowledge.py history <doc_id>   # 版本链溯源（旧→新）
py tools\knowledge.py show <doc_id>      # 版本/内容哈希/取代链详情
py tools\knowledge.py memory-decay       # 记忆衰减整理建议（只建议不删除）
py tools\knowledge.py eval --sample      # 检索质量基准 Recall@K/MRR/nDCG
py tools\knowledge.py add-file docs\AGENT_RUNTIME.md
py tools\documents.py parse docs\AGENT_RUNTIME.md   # 文档大纲/结构
py tools\documents.py analyze <csv> --column <列>   # CSV 统计/趋势/异常
py tools\agent_chat.py 生成报告                      # 汇总报告经审批门落盘
py tools\data_pipeline.py quality data\imports\input.csv   # 清洗+质量评分（不写入）
py tools\data_pipeline.py run data\imports\input.csv --load-knowledge --report
py tools\data_pipeline.py templates --install        # 定时只读检查规则
```

对话里问「根据知识库，……」会带引用回答（本地检索，不联网）。

文档版本与引用溯源：同一来源内容变化时自动生成新版本
（v1→v2…，旧版保留不删），同内容再次入库视为回退/确认、
该版重新成为当前版。检索默认只看当前版，引用标注带版本号
与内容哈希短码；看历史版加 `--include-history`，完整版本链
用 `history <doc_id>`，单文档详情用 `show <doc_id>`。

记忆重要性衰减：久未访问的记忆召回权重按半衰期（默认 90 天）
渐降、常被召回的衰减更慢，原始重要性永不改写、不自动删除。
`memory-decay` 出整理建议（归档候选/重复/已过期/无标签/
高重要性久未验证），只建议、处置须人工决定。

检索质量评估：`eval --sample` 用内置合成语料+标注查询对比
关键词/语义/混合三模式的 Recall@K、Precision@K、MRR、nDCG；
`eval --cases <仓库内标注集.json>` 可对真实知识库/记忆评估
（标注引用格式 `knowledge:<doc_id>` / `memory:<memory_id>`，
可选分级相关度）。指标是本地标注集口径，非线上效果保证。

数据管道（ETL）：项目内 CSV/JSON 校验→清洗（空值归一、类型推断
或 `--schema-json` 强制转换、去重、必填剔除）→转换
（`--select/--rename/--sort-by/--limit`）→质量评分
（完整性 40% + 一致性 35% + 异常率 25%，默认门槛 70，
`--min-quality` 可调）。低于门槛整批拒绝、不落知识库不写报告；
通过后 `--load-knowledge` 落知识库、`--report` 报告经写审批门
落 `data/reports/`。`templates --install` 只装每日只读解析检查+
队列空闲提醒规则，自动加载仍需人工运行 `run`。
网页抓取默认禁用：`py tools\knowledge.py fetch <URL> --enable` 需显式
启用且只允许白名单域名（HTTPS、SSRF 防护）。

## 15. 模型与交易（现状说明）

```powershell
py tools\model.py status          # provider/路由/预算/key 存在性（不发请求）
py tools\model.py estimate --task-type planning --text "巡检项目"
py tools\model.py route-test      # Mock 故障注入验证路由切换
py tools\model.py ollama-status   # 本地模型状态（默认不连接，降级 Mock）
py tools\model.py ollama-plan --goal "巡检项目"  # 本地模型规划（默认 Mock）
py tools\model.py ollama-chat --text "你好"  # 本地模型对话（默认 Mock）
py tools\model.py ollama-summarize --text "产出…"  # 总结（默认 Mock 抽取式）
py tools\model.py ollama-review --text "产出…"  # 审查建议（不覆盖审计）
py tools\model.py ollama-doctor   # Ollama 一键体检（未装给手动指引，不自动安装/下载）
py tools\model.py ollama-doctor --enable-local  # 显式探测回环连通与模型
py tools\model.py ollama-template --template summarize --text "长文本…"  # 摘要模板（默认 Mock）
py tools\model.py ollama-template --template rewrite --text "原文" --tone 正式
py tools\model.py ollama-template --template classify --text "帮我巡检" --labels 任务,其他
py tools\model.py ollama-template --template code-explain --text "def f(): pass"
py tools\model.py ollama-usage    # 用量/质量反馈统计（只记元数据不记原文）
py tools\model.py ollama-feedback --id 1 --rating 5 --note "不错"
py tools\multimodal.py status     # 语音/多模态状态（OCR 默认禁用）
py tools\multimodal.py voice "轩哥，巡检一下项目"  # 语音转写解析
py tools\multimodal.py speak --status completed --summary "巡检完成"
py tools\multimodal.py image data\imports\shot.png  # 图片元数据
py tools\multimodal.py session "轩哥巡检一下项目" "轩哥把文件删掉" "取消"  # 语音会话模拟
py tools\multimodal.py screenshot data\imports\shot.png  # 截图流水线（OCR 默认禁用）
py tools\multimodal.py speech-queue --item low:周报好了 --item critical:磁盘告警  # 播报队列
py tools\federation.py status     # 协作网络骨架状态（离线、默认不信任）
py tools\federation.py identity --init  # 生成本机实例身份（密钥只存本机）
py tools\federation.py advertise  # 本地签名能力广告（不发送）
py tools\federation.py audit-list    # 联邦决策审计链记录
py tools\federation.py audit-verify  # 校验联邦审计哈希链
py tools\federation.py signing-key --init  # 生成本机 Ed25519 密钥
py tools\federation.py pin-list      # 查看钉住的对端公钥
py tools\federation.py pin-add --instance xg-... --public-key <hex>
py tools\federation.py delegate --to xg-... --task "巡检" --accept 报告 --asymmetric
```

- 真实模型接入已备好多 provider 配置、任务路由、故障切换、成本预估与
  预算门、Prompt 模板、结构化输出校验；但**远程传输层硬禁用**，开启需要
  你单独批准 + 设置环境变量 key（永不在聊天里发 key）。
- 本地大模型（Ollama，零 API 费用）：传输层仅允许本机
  `127.0.0.1:11434` 回环，**默认禁用、连回环也不连**，规划自动降级
  Mock；显式加 `--enable-local` 才连接你电脑上的 Ollama 探测/规划
  （需先自行安装 Ollama 并拉取模型，如 `ollama pull llama3.1`）。
  本地模型只建议计划步骤，输出经结构校验后仅作标注，永不构成授权、
  不能换工具或绕过审批门；无 Ollama 时优雅降级 Mock。
- 本地模型实用化（v1.1）：`ollama-doctor` 一键体检（PATH 检测
  安装、回环端点、显式 `--enable-local` 才探测连通与模型是否
  拉取），未装/未拉模型只给手动指引（自行到 ollama.com 安装、
  手动 `ollama pull`），**平台绝不自动安装、不下载模型**；
  `ollama-template` 四个任务模板（摘要/改写/分类/代码解释），
  默认 Mock 确定性降级并标注来源（改写 Mock 诚实返回原文、
  分类 Mock 关键词打分、代码解释 Mock 只做 AST 静态解析不
  执行代码），显式启用才用本地模型，失败自动回退；
  模板用量记入 `data/local_model_usage.sqlite3`（只记模板/
  来源/字数/耗时元数据，**不存原文**，`--no-record` 可关），
  `ollama-usage` 看统计与降级率，`ollama-feedback` 打 1–5 分
  记质量反馈。体检未就绪/模板降级退出码 3。
- 本地模型接入对话（v0.4）：`--enable-local` 后对话 `/ask`、任务
  产出自动总结、`/review` 审查建议可走本地模型，聊天与控制台
  每轮标注来源（本地模型/Mock 降级）；输出净化与结构校验同
  R3 口径，审查结论仅为建议不覆盖审计员 PASS/FAIL。降级时
  CLI 退出码 3（`--allow-degraded` 改回 0）。
- 语音与多模态（本地准备层）：语音只解析外部 ASR 转写文本
  （唤醒词/语气词/同音误识清洗后走同一路由，写/交易/报告需
  二次确认，不录音、不接语音服务）；`speak` 只生成 TTS 播报稿
  （去代码/链接/路径/审计 ID，分段停顿，不合成语音）；图片只
  解析元数据（PNG/JPEG/GIF/WebP/BMP 格式尺寸，不解码像素、
  不回显 EXIF 隐私与文本块值）；本地 OCR 仅骨架且**默认禁用**，
  启用须注入本地引擎（不联网、不下载模型），截图文字经同一
  安全门判定，永不构成授权。
- 协作网络（多实例/联邦骨架，离线）：实例身份与本地签名能力广告
  （只声明可委托只读能力，密钥只存本机 `data/federation/`、切勿外发）；
  任务委托信封/验收回执协议骨架，外部实例**默认不信任**（委托一律
  拒绝，known 仅只读摘要且需本地确认，trusted 也只限只读白名单，
  写/交易/代码永不委托）；跨实例记忆**默认不共享**，显式白名单
  （实例+命名空间+分类+过期）才导出，疑似密钥条目剔除。委托/
  共享等决策写入 `data/federation_audit.sqlite3` 哈希链留痕
  （`audit-list` 查看、`audit-verify` 校验，任务原文/记忆内容/
  密钥永不入链；链头检查点 `federation_audit.checkpoint.json`
  + 密钥文件与库同在 `data/`，备份须一并保管，尾删/删库/重算
  可检出）。非对称签名骨架（v0.6）：Ed25519 纯标准库实现，
  `signing-key --init` 生成本机密钥（种子只存本机、切勿外发，
  公钥可给对端）；对端公钥须 `pin-add` 本地显式钉住才核验
  身份，自报公钥不构成信任，已钉住实例缺失/伪造签名一律
  拒绝（防降级）；轮换须旧钥+新钥双签证明（`rotation-proof`
  + `pin-rotate`，旧钥 retiring 过渡），`pin-revoke` 立即
  撤销。验签通过受理上限仍为人工确认——不启动网络服务、
  不发请求，真实互联须你单独批准。
- OKX 只读连接器与纸面交易/回测是骨架与模拟：无真实 key、无实盘，
  策略未经实盘验证。路径：只读 → 模拟 → 小额实盘（需你明确批准、
  风险限额、熔断开关，永不开启提币权限）。
- 策略实验室（模拟）：`py tools\strategy_lab.py grid --sample`
  做参数网格与样本内/样本外过拟合检测；`replay --sample --save`
  逐根回放并把持仓/权益曲线落表，仪表盘 STRATEGY LAB 区可看；
  `risk --sample` 看最大回撤归因、连亏分析与只降不升的模拟仓位建议；
  `py tools\strategy_lab.py dashboard --sample --frame-every 25` 离线数据逐根回放仪表
  （帧快照、权益/价格曲线、回撤/日亏/保证金告警，非实时行情）；
  `py tools\strategy_lab.py robustness --sample` 参数邻域稳健性扫描（逐参数 ±10%/±20% 扰动
  + 费用滑点成本压力，判 plateau 还是尖峰，禁止据此挑参上实盘）；
  `py tools\strategy_lab.py drill` 风控熔断演练（合成价格路径验证日亏熔断/kill switch/
  挂单拦截/次日重置/强平保护，逐场景 PASS/FAIL，不碰真实账户）。
  样本外最高参数仅供探索，不能据此选参；全部非投资建议。
- 历史 K 线与回测报告（模拟）：`py tools\fetch_candles.py --inst BTC-USDT-SWAP --bar 1H --pages 4`
  从 OKX 公开行情接口拉历史 K 线到 `data/candles/`（无 key、
  不碰账户，但会发网络请求，须你显式运行）；离线对比用
  `py tools\backtest_report.py --sample`（合成数据）或
  `py tools\backtest_report.py --file data\candles\BTC-USDT-SWAP_1H.json`
  做 MA/RSI/突破与买入持有对比及参数敏感性，全部模拟、
  非投资建议。
- 量化研究（模拟）：`py tools\quant_research.py portfolio --sample`
  做 BTC+ETH 多品种组合回测（等权/风险平价、波动率目标仓位、
  凯利上限、回撤熔断、月度收益/滚动夏普/相关性矩阵）；
  `resample --sample` 多周期重采样（1H→4H/1D）；
  `sizing` 算波动率目标与凯利仓位上限；
  `py tools\quant_research.py combo --sample` 多周期策略组合回测（4H 趋势袖套+1H 均值回归
  袖套，权重和 ≤1、余量现金，完整桶才生效防重绘，含袖套贡献与
  失效检测）；`risk-budget --equity 10000 --allocations
  trend:0.6:0.5,meanrev:0.4:0.3 --target-vol 0.2` 风险预算与
  仓位建议（风险贡献、日亏/回撤预算拆分，建议只降不升）；
  `py tools\quant_research.py decay --sample` 策略失效检测（滚动夏普/收益衰减/回撤告警，
  只告警供人工复核、不自动动作）。全部本地模拟、非实盘、
  非投资建议。

## 16. 命令速查表

| 想干什么 | 命令 |
|---|---|
| 新手引导/体检 | `py tools\quickstart.py` |
| 对话下任务 | `py tools\agent_chat.py [任务]` |
| Web 控制台 | `py tools\console.py` |
| 仪表盘 | `py tools\dashboard.py` → 打开 `data\dashboard.html` |
| 仪表盘报告导出 | `py tools\report_export.py both` → `data\reports\`（HTML+PDF） |
| 技能 | `py tools\skills.py list\|show\|run\|catalog\|search\|install-local\|enable\|disable` |
| 多智能体协作 | `py tools\collaboration.py roles\|route\|pipeline\|memory\|bid\|assign-batch\|arbitrate\|performance` |
| 自主目标 | `py tools\goals.py create\|list\|run\|status\|recover\|plan\|templates` |
| 任务队列 | `py tools\queue.py submit\|list\|status\|cancel\|tick` |
| 自动化规则 | `py tools\rules.py list\|add\|enable\|disable\|remove\|tick\|chains\|calendar\|effectiveness` |
| 插件 | `py tools\plugins.py list\|catalog\|search\|usage\|show\|enable\|disable` |
| 市场 | `py tools\marketplace.py inventory\|check-updates\|matrix\|resolve\|usage\|recommend` |
| 健康/告警 | `py tools\health.py [alerts\|ack <id>\|verify-chains]` |
| 审批 | `py tools\approvals.py list\|show\|approve\|reject\|policy` |
| 备份 | `py tools\backup.py create\|list\|verify\|drill\|restore\|cleanup` |
| 定时调度 | `py tools\agent_scheduler.py list\|init-default\|tick --once` |
| 调度挂载 | `py tools\scheduler_setup.py scripts\|status\|check-stale\|rule-pack` |
| 知识库 | `py tools\knowledge.py list\|search\|history\|show\|memory-decay\|eval\|add-file\|fetch` |
| 文档/数据 | `py tools\documents.py parse\|analyze\|report` |
| 数据管道 | `py tools\data_pipeline.py quality\|run\|templates` |
| 评估/复盘 | `py tools\evaluate.py [--reviews]` |
| 平台状态 | `py tools\platform_status.py` |
| 一键自检 | `py tools\doctor.py [--json\|--strict\|--production-readiness]` |
| 生产就绪准备 | `py tools\production_readiness.py checklist\|scripts\|unknown-scan\|unknown-validate\|readiness`（只生成/只读，不启动生产） |
| 导出发布包 | `py tools\export_package.py [verify <zip>]` |
| 模型状态 | `py tools\model.py status\|estimate\|route-test\|ollama-status\|ollama-plan\|ollama-chat\|ollama-summarize\|ollama-review\|ollama-doctor\|ollama-template\|ollama-usage\|ollama-feedback` |
| 语音/多模态 | `py tools\multimodal.py status\|voice\|speak\|image\|session\|screenshot\|speech-queue` |
| 协作网络 | `py tools\federation.py status\|identity\|advertise\|delegate\|share-check\|audit-list\|audit-verify\|signing-key\|pin-list\|pin-add\|pin-revoke\|rotation-proof\|pin-rotate` |
| 策略实验室 | `py tools\strategy_lab.py grid\|replay\|risk\|dashboard\|robustness --sample`；`drill` 熔断演练 |
| 量化研究 | `py tools\quant_research.py portfolio\|resample\|sizing\|combo\|risk-budget\|decay --sample` |
| 性能基准 | `py tools\benchmark.py --quick` |
| 整合验收 | `py tools\acceptance.py [--json\|--in-place]` |
| 整合演练 | `py tools\integration_drill.py all\|e2e\|fault\|checklist [--json]`（隔离离线，清单为草案） |
| 文档校验 | `py tools\docs_check.py check\|generate-api [--json]` |
| 历史 K 线 | `py tools\fetch_candles.py [--inst BTC-USDT-SWAP --bar 1H --pages 4]`（公开行情，显式运行才联网） |
| 回测报告 | `py tools\backtest_report.py --sample\|--file <K线.json>`（模拟） |
| H2-D 验收探针 | `py tools\h2d_acceptance.py`（隔离资源，不装服务；见下） |
| 跑全部测试 | `set PYTHONPATH=src&& py -m unittest discover -s tests` |

## 17. 安全边界（铁律）

- **默认零成本离线**：Mock 模型，不发真实请求、不产生 API 费用。
- **不启动生产服务**：Guardian Listener / Windows SCM 服务未启动，
  启动需你单独明确批准；本地控制台只是手动运行的本机页面。
  上线准备（清单/演练脚本/UNKNOWN 处置/就绪聚合）见
  `docs/PRODUCTION_READINESS.md` 与
  `py tools\production_readiness.py readiness`，只生成/只读，
  安装脚本默认 dry-run。
- **模型输出不构成授权**：再聪明的回复也不能绕过能力边界、审批门、
  票据与审计；审计员只读复核，不能当执行器。
- **写文件走审批门**：始终允许仅限项目内小文本（见第 11 节），
  密钥/隐藏/系统路径永远拒绝，每次写入有审计哈希链。
- **凭据只走环境变量**：key 永不写进代码/配置/聊天；状态工具只报
  「存在/不存在」，不显示值。备份硬排除密钥类文件。
- **交易分阶段**：只读 → 模拟 → 小额实盘（明确批准+限额+熔断），
  永不开启提币权限；回测结果不构成投资建议。
- **未知不重放**：进程崩溃/结果未知时标记待审计，绝不自动重跑，
  防止重复执行造成二次伤害。
- 已知残余风险见最新审计报告 `docs/SECURITY_AUDIT_R9.md`（上一轮 `docs/SECURITY_AUDIT_R8.md`，更早轮次 `docs/SECURITY_AUDIT_R7.md` 等 R1–R7 同目录），接真实模型/开启沙箱/
  网页抓取/实盘前须处理对应项。

## 18. 常见问题

- **中文乱码？** 所有 CLI 已强制 UTF-8 输出；若终端仍乱码，
  先执行 `chcp 65001` 再跑命令。
- **健康分不是 100？** `py tools\health.py` 看哪项扣分；
  常见是未确认告警（`alerts` 查看、`ack` 确认）或数据库未初始化
  （跑一次对话任务即生成）。
- **任务被拦截？** 多半是写意图或未启用能力：看回复里的原因，
  写文件去审批（第 11 节），插件先 `enable`，网页/沙箱加显式开关。
- **想停掉自动化？** `py tools\rules.py disable <名称>`、
  `py tools\approvals.py policy off`、插件 `disable`，都是即时生效。
- **数据在哪？** 全部在项目 `data\` 目录（SQLite + JSON），
  备份在 `data\backups\`，报告在 `data\reports\`。

## 19. 架构、API 与迁移文档

- 架构总览：`docs/ARCHITECTURE.md`（分层、安全门、数据流、模块地图）。
- API 参考：`docs/API_REFERENCE.md` 由源码自动生成，
  `py tools\docs_check.py generate-api` 重新生成；
  `py tools\docs_check.py check` 校验手册每条命令示例的工具/
  子命令/选项真实存在、文档链接、架构口径、API 新鲜度与
  迁移指南覆盖，发布前应跑一遍。
- 迁移/升级：`docs/MIGRATION_GUIDE.md` 说明 0.2→0.9 逐版
  数据兼容与行为变化（备份签名、技能重新 enable、终身预算、
  联邦检查点、知识版本等）及回滚流程；升级前先备份并另行
  保管签名密钥/检查点/口令，保留 `data/`，升级后跑
  doctor + acceptance + docs_check 验证。
- H2-D 隔离验收探针：`py tools\h2d_acceptance.py` 只用随机命名
  的临时管道/目录做真实 Windows 隔离验收，不注册/启动服务、
  不碰生产管道与数据；非 Windows 环境相关项报 NOT TESTED。
  它是验收探针而非日常工具，生产 Listener/SCM 仍须单独批准。
