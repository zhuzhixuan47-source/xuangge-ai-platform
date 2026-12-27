# 轩哥AI智能体平台 · 架构文档

> 当前版本 1.0.0（正式版，2026-12-27 发布；Windows 复验 2353 passed、9 skipped，验收 42/42）。本地优先、零成本、离线默认运行。
> 使用说明见 [USER_MANUAL.md](USER_MANUAL.md)，公开接口见
> [API_REFERENCE.md](API_REFERENCE.md)，版本升级见
> [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md)。

## 设计原则

1. **总经理协调、审计员独立复核**：总经理负责拆解、调度与交付；
   审计员只读给出 PASS/FAIL/NOT TESTED，永不充当执行器。
2. **默认失败关闭**：权限不明、能力未启用、校验失败、结果未知时
   停止或隔离；UNKNOWN 绝不自动重放。
3. **模型输出不构成授权**：规划、对话、审查、语音、OCR、联邦委托
   都只是建议或不可信输入，执行必须再过能力、票据、审批与审计门。
4. **零成本离线默认**：Mock 模型、本地数据、标准库实现；真实远程
   模型、网页抓取、代码沙箱、联邦传输、实盘与生产服务分别显式
   批准后才可开启，v1.0 发布不自动开启任何一项。
5. **可审计、可恢复**：关键决策写审计哈希链；备份签名、恢复验签、
   恢复前自动备份；数据迁移加列回填、旧数据不伪造历史。

## 分层

### 交互层

- 对话 CLI（`tools/agent_chat.py`）：自然语言路由、多轮上下文、
  澄清反问、复合指令、技能/目标/队列/规则入口。
- 本地 Web 控制台（`tools/console.py`）：仅绑定 `127.0.0.1`，
  token 鉴权、CSRF/Host/Origin 防护、零外部资源；操作复用既有
  安全门，不新增写路径。
- 静态仪表盘与报告导出：只读聚合真实运行数据，逐源降级标注。
- 多模态准备：语音只解析外部 ASR 转写、TTS 只生成播报稿、图片
  只解析元数据、本地 OCR 默认禁用；输入永不构成授权。

### 编排层

- 角色注册表与专长路由：工程、量化、情报、电脑自动化、商业运营
  等角色按能力派单，未启用角色只规划不执行。
- DAG 调度与协作流水线：依赖、重试、跳过传播；研究→执行→审计
  三段传递产出并逐段验收。
- 自主目标：自分解、自检、策略阶梯重试、经验模板复用；单次与
  终身步数/成本预算双上限，克隆家族共享终身额度。
- 任务队列、定时调度与自动化规则：优先级、原子认领、stale 回收
  不重放；规则动作白名单、冷却/日限、规则链有界防环。
- 专家竞标、冲突仲裁、团队绩效均为离线模拟，只建议不改权限。

### 安全层

- 能力白名单与风险分级：只读工具一次性票据、隔离子进程、成本门；
  写文件走审批门，始终允许仅限项目内小文本并全审计。
- 技能/插件门：清单严格校验、处理器受信注册表、默认禁用口径；
  高风险技能显式启用且绑定内容哈希，内容变化自动失效。
- 审计哈希链：工具、协调、写审批、控制台、联邦决策等链防篡改；
  联邦链另有 DB 外 HMAC 检查点锚点，尾删/删库/重算可检出。
- Guardian 安全底座：授权票据、握手、隔离分发、故障矩阵与
  UNKNOWN 对账离线契约；H2-D 隔离 Windows 验收已完成，
  生产 Listener/SCM 未启动，安装/启动须 Cameron 单独批准。
- 联邦骨架：实例身份、能力广告、委托/回执、信任分级、记忆共享
  默认拒绝；Ed25519 非对称签名与公钥钉住为离线骨架，验签通过
  受理上限仍为人工确认，真实传输未批准。
- 凭据只走环境变量或本机密钥文件，状态工具只报存在性不报值；
  备份硬排除密钥，签名密钥/检查点密钥/加密口令须另行保管。

### 记忆与知识层

- 长期记忆：SQLite 存储、命名空间隔离（共享区与角色私有区）、
  重要性半衰期衰减与访问加成、整理只建议不删除。
- 知识库：全文/语义/混合检索带引用，文档版本链与哈希溯源，
  默认只看当前版、历史版显式包含；检索质量有标注基准评估。
- 数据管道：CSV/JSON 清洗、质量评分门、落知识库/报告均受控；
  文档解析与数据分析只读、路径围栏。

### 工具层

- 只读工具：项目结构、文件读取、搜索/grep、Git 状态、系统信息、
  文档解析、数据分析、知识检索。
- 受控工具：报告生成、备份、队列/规则动作等均走白名单与审批门；
  代码沙箱与网页抓取默认禁用、显式开启且有界。
- 模型适配：多 provider 配置、路由/故障切换、成本预算、结构化
  输出校验；远程传输硬禁用。Ollama 仅回环且默认不连接，显式
  `--enable-local` 才连本机，输出净化且仅作建议。
- 量化研究：纸面交易、回测、组合、风险预算、失效检测、模拟盘
  回放与熔断演练全部纯模拟；OKX 只读骨架传输禁用，无实盘。

### 存储层

全部运行数据在项目 `data/`（SQLite + JSON），核心代码与文档在
`src/`、`tools/`、`docs/`，技能/插件/流水线清单为 JSON。
主要数据包括任务与审计、记忆、知识库、目标、队列、规则、告警、
联邦审计链与检查点、备份与报告。发布包只含核心代码与文档，
不含 `data/` 与任何密钥。数据库演进以加列迁移和只读降级为主，
兼容口径见 [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md)。

## 数据流

```text
用户目标
  -> 对话/NLU 路由与澄清
  -> 总经理拆解、角色派单、能力校验
  -> 安全门（票据/审批/预算/审计）
  -> 隔离执行只读或受控工具
  -> 审计员独立复核 PASS/FAIL
  -> 记忆沉淀、告警、仪表盘/控制台聚合
```

失败、超时或结果未知时记录状态并告警；可重试任务必须幂等或有
去重键，未知结果保持隔离等待人工处置，绝不自动重放。

## 模块地图

公开模块、类与函数由源码自动生成，见
[API_REFERENCE.md](API_REFERENCE.md)（`tools/docs_check.py`
校验新鲜度）。按职责粗分：

| 职责 | 代表模块 |
|---|---|
| 编排协作 | agent_core、agent_chat、collaboration、team_orchestration、agent_goals、agent_autonomy |
| 安全审计 | agent_runtime、observability、federation、asymmetric_signing、production_readiness |
| 记忆知识 | knowledge_base、semantic_search、retrieval_eval、data_pipeline、document_tools |
| 自动化运维 | agent_scheduler、automation_rules、automation_deepening、doctor、acceptance、integration_drill |
| 界面可视化 | local_console、dashboard、visualization、report_export |
| 模型多模态 | ollama_local、local_assistant、multimodal |
| 量化模拟 | paper_trading、paper_lab、quant_research、strategy_lab、candle_data |
| 发布文档 | release_package、data_backup、documentation |

Guardian/Windows 底座模块数量较多且多为离线契约，细节见
`docs/H2C_*.md`、`docs/H2D_ACCEPTANCE_R1.md` 与
`docs/PRODUCTION_READINESS.md`；安全审计结论见
`docs/SECURITY_AUDIT_R1.md` 至 `docs/SECURITY_AUDIT_R7.md`。

## 未开启与残余

生产 Listener/SCM、真实远程模型、联邦真实互联、OKX 实盘、
市场自动下载/安装均未开启，各自需要 Cameron 单独批准。
已知残余包括 Windows 密钥 DACL 未强制、纯 Python Ed25519
非恒定时间、检查点三件套同删不可检出、播报脱敏模式匹配局限；
完整口径见最新安全审计报告与
[V1_LAUNCH_CHECKLIST.md](V1_LAUNCH_CHECKLIST.md)（草案，
不构成上线批准）。
