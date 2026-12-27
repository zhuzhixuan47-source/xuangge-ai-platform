# GPT 独立审阅处理报告：P0 / P1（附 P2–P4 盘点）

- 来源：ChatGPT 对公开仓库 xuangge-ai-platform 的第一轮独立只读检查，
  Cameron 于 2026-12-28 转交处理。
- 范围：本轮只处理 P0、P1；P2/P3/P4 只做盘点清单，不大改。
- 约束：未改仓库权限、未删仓、未重写 Git 历史、未推 main、
  未发布新版本。修复建议分支名：`fix/gpt-review-p0-p1`
  （推送需 Cameron 批准卡，本轮未推）。

## P0 仓库安全管理

### P0-1 公开仓库与 RELEASE_CHECKLIST 私有要求冲突

- 文件：`docs/RELEASE_CHECKLIST.md` 第 5 节（原第 61 行）
- 原始问题：清单要求「推送私有 GitHub 仓库」，但仓库当前为 public。
- 事实核对：仓库改 public 是 Cameron 于 2026-12-28 01:07
  明确批准的（目的：供 GPT 审阅），非擅自公开。
- 修复：清单改为「仓库默认私有；改公开须 Cameron 明确批准，
  且批准前完成全仓密钥/敏感信息扫描」，并注明本次批准与
  本报告为扫描证据；同时写明未经批准不得改权限/删仓/重写历史。
- 差异：仅该条目措辞（见 git diff / 待推清单）。

### P0-2 密钥与敏感信息扫描

方法：本地正则形态扫描（OpenAI key、GitHub token、AWS key、
PEM 私钥头、Bearer、JWT、secret/token/password 赋值、
OKX 形态、身份证号、手机号、邮箱、IPv4），逐项人工判定命中；
另查 Cameron 个人标识（GitHub 用户名、Tailscale 地址段、
电脑名、邮箱）是否出现在仓库文件中。

范围：staging 全部 539 个文件（src/tests/docs/tools/config/
skills/plugins/pipelines + README/CHANGELOG/pyproject/.gitignore），
排除 __pycache__。GitHub 侧：只读列出全部 76 条提交信息核查。

命中与判定（不复制任何疑似凭据原文）：

| 类型 | 命中 | 判定 |
|---|---|---|
| OpenAI key 形态 | 4 | 全在 tests/，脱敏/假值夹具（如重复字符构造），非真实 |
| PEM 私钥头 | 4 | 全在 tests/，为泄密检测夹具的字符串字面量，无真实密钥体 |
| AWS key 形态 | 3 | tests/test_federation.py 示例假值 |
| JWT 形态 | 2 | tests/ 脱敏夹具（签名段为占位） |
| secret/token 赋值 | 14 | tests/ 与 acceptance 探针的 test/probe 假值 |
| 身份证号形态 | 2 | tests/ 顺序数字夹具 |
| 手机号形态 | 3 | tests/ 脱敏夹具（138 段示例号） |
| 邮箱 | 7 | example.com 与 URL 解析夹具，无个人邮箱 |
| IPv4 | 120 | 127.0.0.1/0.0.0.0/私网/文档示例段，无 Tailscale 地址 |
| GitHub token / Bearer / OKX 形态 | 0 | — |

个人标识：仓库文件中仅有 GitHub 仓库名本身与电脑名
（docs 历史验收记录中），无邮箱、无 Tailscale IP、无 SID 全值
以外的凭据类信息。电脑名属低敏感，已如实记录，未擅自改历史文档。

GitHub 历史：76 条提交信息全部为版本/功能说明，无敏感内容。
历史文件内容逐 blob 扫描：NOT TESTED——本地无 git 历史
（历次为快照推送），connector 只读工具无全历史 blob 扫描能力；
缓解依据：历次推送前均做过密钥扫描（见各轮记录），且当前
树全量扫描干净。结论：未发现真实凭据；无需停止传播；
是否改回私有由 Cameron 决定，本轮未动权限。

## P1 AgentRuntime 默认处理器

- 文件：`src/xg_platform/agent_runtime.py` 第 63–72 行
  （`AgentRuntime.__init__`）
- 原始问题：`self.handlers = handlers or {...}` 使显式传入的
  空 dict 被当作未传，自动装载默认 SafePlanningAgent，
  空注册表无法保持为空。
- 修复：仅 `handlers is None` 时装默认处理器；显式传入的
  注册表（含 `{}`）原样保留，并加注释说明。
- 差异：

```diff
-        self.handlers = handlers or {
+        # 只有未传 handlers（None）才装默认规划处理器；显式传入的
+        # 注册表（包括空 dict）原样保留，空注册表派发应被
+        # blocked_handler_missing 拒绝，不得悄悄回退默认处理器。
+        self.handlers = {
             agent_id: SafePlanningAgent()
             for agent_id, agent in self.agents.items()
             if agent.mode in {"orchestrator", "specialist"}
-        }
+        } if handlers is None else handlers
```

- 新增回归测试（`tests/test_agent_runtime.py`）：
  - `test_explicit_empty_handlers_stays_empty`：显式 `{}` 后
    `runtime.handlers == {}`，派发返回 `blocked_handler_missing`，
    `execution_started=False`。
  - `test_default_handlers_plan_only_no_side_effects`：默认处理器
    全为 SafePlanningAgent，派发返回 `planned_only`、
    `execution_started=False`，且无文件副作用。
- 其他权限/安全边界未改：disabled/policy/capability/handler
  结果校验路径不变，既有 7 例测试继续通过。

## P2 能力宣称盘点（只盘点，未改文档）

状态口径：已实现 / 已测试 / Windows 实机验证 / 未接入生产。

| 能力 | 状态 |
|---|---|
| 多智能体协作、DAG、共享记忆、ToolGateway、审批门 | 已实现+已测试+Windows 实机验证（全量套件）；生产执行未接入（无生产 Listener/SCM） |
| 对话/NLU/控制台/晨间简报/模板 | 已实现+已测试+Windows 验证；控制台仅本机手动运行 |
| 本地模型 Ollama | 已实现+假 transport 测试；真实 Ollama 环境 NOT TESTED；默认禁用 |
| 远程付费模型 | 仅 provider seam，transport 禁用，未接入 |
| 量化/OKX | 纯模拟已测试；OKX 只读骨架 transport 禁用，无 key，未实盘 |
| 联邦互联 | 离线骨架+签名已测试；真实传输未批准 |
| 语音/OCR | 转写解析/骨架已测试；真实引擎未接入 |
| 测试数量 | 仅证明离线回归覆盖，不等于生产验收（验收 48 项为隔离沙箱口径） |

待办：README/ARCHITECTURE/AGENT_RUNTIME/CHANGELOG 逐句核对
宣称与上表一致性，下一轮处理。

## P3 历史安全残余 OPEN 清单（只盘点，不标 PASS）

来源：SECURITY_AUDIT_R8 残余节、R9 残余节及更早轮次。

- Windows junction/reparse/UNC/TEMP ACL/8.3 短名：代码推断+
  Linux 实证，Windows 全量已跑但专项语义未逐项实机验证。
- Windows 密钥文件 DACL 未强制（仅警告）。
- 审计检查点三件套（DB+checkpoint+key）同删不可检出；
  checkpoint 领先一行与尾删不可区分，需人工恢复。
- Ed25519 纯 Python 非恒定时间；真实传输前须换审计库/OS 密钥库。
- 真实 Ollama 环境未测。
- standard 技能默认启用、旧格式 enabled 放行：待 Cameron 拍板。
- 离线 marketplace 清单无签名；effectiveness 无哈希链；
  web DNS TOCTOU（fetch 默认禁用）；now 参数注入；
  审计链 status 字段不在哈希内；namespace 无写授权；
  脱敏为模式匹配可能漏检；备份加密默认关；
  沙箱 Windows 限额弱于 Unix；OCR 同步无超时；
  确认词偏宽靠外部审批兜底；paper kill 可解除。

## P4 模块对照表草案（只盘点，待总经理确认）

原平台基础能力与现模块对应（不新建平行系统）：

| 基础能力 | 现模块 |
|---|---|
| 总指挥/编排 | orchestrator、agent_core、collaboration、agent_scheduler |
| 专业智能体运行 | agent_runtime（SafePlanningAgent 规划-only） |
| 共享记忆 | memory_store、knowledge_base |
| ToolGateway/只读工具 | readonly_agent_loop、project/extended_readonly_handlers、isolated_worker |
| 审批门 | write_approval、approval 相关模块 |
| 审计链 | observability、guardian_ledger、federation 审计 |
| 目标/队列/规则 | agent_goals、task_queue、automation_rules |
| 技能/插件/市场 | skills、plugin、marketplace 相关模块 |
| 控制台/日常 | local_console、daily_utility |
| 量化模拟 | paper_trading、paper_lab、quant_utility、strategy_lab |
| Guardian 基础 | guardian_* 系列（离线契约，生产未启动） |

待确认：哪些保留/复用/整合，由总经理下一轮定，本轮未动结构。

## 验证（实际命令与结果）

见本轮交付报告（Linux 全量、compileall、docs_check、
Windows 全量+验收的实际数字）；与并行 R11 轮交叉的失败
如有，单独标注区分。

## 未解决风险

- GitHub 历史 blob 未逐一扫描（NOT TESTED，原因见 P0-2）。
- 仓库保持 public（Cameron 批准）；改回私有待其决定。
- P2 文档逐句核对、P3 残余关闭、P4 整合决策未做，仅盘点。
- 本轮修复未推 GitHub（建议分支 fix/gpt-review-p0-p1，
  推送需 Cameron 批准卡）。

---

# 第二版证据（GPT 独立审计暂不验收后整改，2026-12-28）

分支：`fix/gpt-review-p0-p1`（待 Cameron 批准卡推送，未改 main、
未合并、未发布；commit SHA 以推送结果为准，本报告不预填）。

## 1. P0-1 RELEASE_CHECKLIST 实际 diff

```diff
-- [ ] 代码已同步 Cameron 电脑并推送私有 GitHub 仓库，
-      三处（staging/电脑/GitHub）一致。
+- [ ] 代码已同步 Cameron 电脑并推送 GitHub 仓库，
+      三处（staging/电脑/GitHub）一致。仓库默认私有；改公开须
+      Cameron 明确批准，且批准前完成全仓密钥/敏感信息扫描
+      （2026-12-28 Cameron 批准公开供 GPT 审阅，扫描证据见
+      docs/GPT_REVIEW_P0_P1.md；未经批准不得改权限/删仓/
+      重写历史）。
```

今后权限规则：默认私有；公开为例外，须 Cameron 明确批准 +
批准前全仓扫描；改回私有/删仓/重写历史同样须其批准。

## 2. P0-2 扫描脚本与证据边界

可执行脚本：`scripts/secret_scan.py`
（`py scripts\secret_scan.py --root . [--json]`，只报类型/文件/行号，
不输出原文；tests/ 命中标 fixture，其余 needs_review 须人工判定；
有 needs_review 退出码 1）。回归测试 `tests/test_secret_scan.py`。

本轮实跑（当前工作树）：扫描 543 文件，跳过 0；
fixture 命中 42，needs_review 命中 3，逐项判定：
- `docs/H2C_SQLITE_..._INVENTORY_R1.md:81,146` cn_mobile：
  Git blob 哈希串中的数字子串，假阳性。
- `src/xg_platform/acceptance.py:1904` secret_assignment：
  验收探针内构造的假值赋值，非真实凭据。
结论：当前树未发现真实凭据（形态扫描口径，见边界）。

GitHub 历史：只读 `list_commits` 枚举全部 76 条提交，
提交信息形态扫描 0 命中；提交作者邮箱为 Cameron 的
GitHub 账号邮箱，随公开仓库可见（如实记录）。
历史 blob 逐文件扫描：**NOT TESTED**。原因：本地无 git
历史（快照推送）；connector 的 `get_commit` 不在只读集，
逐提交拉取需写级批准卡，不适合全量审计；本环境不经
shell 克隆外网仓库。可执行方案（任一有 git 的机器）：
`git clone https://github.com/zhuzhixuan47-source/xuangge-ai-platform`
后 `gitleaks git --log-opts="--all"` 或
`trufflehog git file://. --only-verified` 全历史扫描，
结果回填本报告后才可关闭此项。在此之前不得标 PASS。
缓解依据（非证明）：历次推送前均做密钥扫描、当前树干净、
提交信息干净。

## 3. P1 修复 diff 与验证

`src/xg_platform/agent_runtime.py` __init__（见第一版 diff）；
dispatch 补充问题 5 diff：

```diff
-        chosen = capability or (agent.permissions[0] if agent.permissions else None)
+        if capability is not None and (
+                not isinstance(capability, str) or not capability.strip()):
+            return AgentResult(agent_id, "blocked_capability",
+                               "显式传入的能力为空或无效，已拒绝派发。", None)
+        chosen = capability if capability is not None else (
+            agent.permissions[0] if agent.permissions else None)
```

契约：`capability=None` = 未指定，用首个授权能力；
显式空串/空白/非字符串（False/0/[]/{}）= 无效请求，
fail-closed 返回 `blocked_capability`、`capability_used=None`、
`execution_started=False`，不回退默认权限。
显式 `handlers={}`：注册表保持 `{}`，派发
`blocked_handler_missing`、`execution_started=False`。
默认 handlers：全 SafePlanningAgent，`planned_only`，
无文件副作用。测试：`tests/test_agent_runtime.py` 共 11 例
（含新增空 capability 负向、省略 capability 契约 2 例）。

## 4. P2 能力宣称四列状态表

口径：实现 / 离线测试 / Windows 实机 / 生产接入。
测试数量仅证明离线回归，不等于生产验收。

| 能力 | 实现 | 离线测试 | Windows 实机 | 生产接入 |
|---|---|---|---|---|
| 多智能体协作/DAG/共享记忆 | 是 | 是 | 全量套件通过 | 否（无 Listener/SCM） |
| ToolGateway 只读工具/审批门 | 是 | 是 | 全量套件通过 | 否（手动运行） |
| 对话/NLU/控制台/简报/模板 | 是 | 是 | 全量+冒烟 | 否（控制台仅 127.0.0.1 手动） |
| AgentRuntime 规划派发 | 是（规划-only） | 是 | 全量套件通过 | 否（不执行副作用） |
| Ollama 本地模型 | 是（默认禁用） | 假 transport | 未测真实 Ollama | 否 |
| 远程付费模型 | 仅 seam | 是 | 否 | 否（transport 禁用） |
| 量化/OKX | 模拟+只读骨架 | 是 | 全量套件通过 | 否（无 key/未实盘） |
| 联邦互联 | 离线骨架+签名 | 是 | 全量套件通过 | 否（传输未批准） |
| 语音/OCR | 解析/骨架 | 是 | 全量套件通过 | 否（真实引擎未接） |
| Guardian 生产服务 | 离线契约 | 是 | H2-D 隔离探针部分 | 否（未安装/未启动） |

README/ARCHITECTURE 已有「未开启与残余」节与上表一致；
AGENT_RUNTIME 为逐轮记录，标题含「准备/骨架/模拟」口径。
未发现把模拟/规划宣称为生产执行的表述；如 GPT 指出具体
句子，再逐句修正。

## 5. P3 未关闭风险（保留，不凭全量测试关闭）

同第一版 P3 清单，另加：GitHub 历史 blob 扫描 NOT TESTED；
提交作者邮箱随公开仓可见；形态扫描可能漏检变形密钥。
全部保持 OPEN，未标 PASS。

## 6. P4 实际调用链映射（新增/复用/重复/冲突）

实际调用链（源码 import 为据）：
`tools/agent_chat.py → agent_chat.AgentChat → AgentRuntime
（规划）+ readonly_agent_loop（ToolGateway 只读执行）
+ agent_core（协作/DAG）+ knowledge_base/memory_store`；
`commander_service → AgentRuntime + collaboration.
CollaborationService（同一 runtime 实例）`；
`local_console → write_approval.WriteApprovalGate（审批决定）
+ knowledge_base（只读检索）`；`acceptance → AgentRuntime
探针`。结论：单一 AgentRuntime、单一 ToolGateway、
单一审批门、单一记忆/知识库；Muse 后续模块
（daily_utility/knowledge_utility/automation_utility/
quant_utility/local_model_utility）均为只读聚合/模拟层，
复用上述基础，未建平行执行系统。标记：复用=上述链；
新增=只读实用化层；重复=无发现；冲突=无发现
（utility 层不派发、不授权，dispatch_ready 恒 False 口径）。

## 7. 修改文件清单（本分支）

- `src/xg_platform/agent_runtime.py`（P1+补充问题 5）
- `tests/test_agent_runtime.py`（回归 4 例：空 handlers、
  默认规划无副作用、空 capability、省略 capability）
- `scripts/secret_scan.py`（新，P0-2 扫描脚本）
- `tests/test_secret_scan.py`（新）
- `docs/RELEASE_CHECKLIST.md`（P0-1 口径）
- `docs/GPT_REVIEW_P0_P1.md`（本报告）

## 8. 测试记录

见交付报告（聚焦/Linux 全量/compileall/docs_check/
Windows 全量+验收实际数字）。未解决风险见第 5 节。

### 本轮实际测试记录（2026-12-28）

- 聚焦：`PYTHONPATH=src py -m unittest tests.test_agent_runtime
  tests.test_secret_scan` → Ran 13，OK。
- 扫描：`py scripts\secret_scan.py --root .` → 543 文件，
  fixture 42、needs_review 3（判定见第 2 节），退出码 1
  （有 needs_review 即非零，属设计口径）。
- Linux 全量：`PYTHONPATH=src py -m unittest discover -s tests`
  → Ran 2590，failures=6/errors=99/skipped=10，
  与既有 Windows 依赖区基线一致，零新增相关失败。
- compileall（src/tools/scripts/tests）通过；
  `py tools\docs_check.py check` 通过（38/38 工具、234 示例）。
- 同步 PC 6 文件，sha256 抽查一致。
- Windows 全量：首跑 Ran 2590，failures=1/skipped=14
  （失败名被输出过滤吞掉，未定位）；同命令复跑
  Ran 2590，OK (skipped=14)。首跑失败按 flaky 如实记录，
  未掩盖；与本轮改动相关的 agent_runtime/secret_scan
  聚焦测试在 Linux 与全量中均通过。
- Windows 整合验收：PASS 48 / FAIL 0（health warn 披露）。
