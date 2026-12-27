# 安全审计 R9（v1.1 日常/本地模型实用化审计）

日期：2026-12-27。基线：Linux 2382 tests、Windows 2382 OK、
整合验收 42/42（v1.1 前两轮后）。
范围：daily_utility（快捷模板/晨间简报）、local_model_utility
（Ollama 体检/任务模板/用量反馈）、集成面（acceptance 探针/
documentation 能力宣称/quickstart catalog/doctor/控制台 KPI），
三路独立只读审计（A daily_utility，B local_model_utility，
C 集成面），关键假设均以隔离探针实证。威胁模型：仓库内被
植入文件/符号链接、不可信库行与模板参数、畸形与极端输入、
终端/Markdown 注入、简报与验收口径谎报。本轮零成本，不启动
Listener/SCM、不发真实请求、不接真实 key/实盘、不推 GitHub
（待推清单见本轮交付记录）。

## 一、FAIL：真实问题（本轮已修复）

### A 路 daily_utility（中危 6 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | 简报假零/少报：告警/审批/调度不可读填 0 标 ok，30 条只报 20 | collect_alerts/pending_approvals 计数 COUNT(*) 与 recent 分离、截断 truncated 明示、不可读数值 None+unavailable；调度不可读明示 unavailable 不伪装 never；控制台 KPI/home 同修（C-M1） |
| M2 | 中 | 简报聚合未脱敏：告警/审批/任务/目标/队列文本原样进 Markdown/JSON/落盘 | 聚合层统一密钥/绝对路径脱敏（status/severity/verdict 同口径），CLI 落盘/输出前再扫 |
| M3 | 中 | Markdown/终端注入：status 等字段未转义，ANSI/伪标题/script/追踪图链接保留 | 所有插值过 _md_escape 并转义 []()!#*_~ 等，ANSI 先剥，CLI 打印过 sanitize |
| M4 | 中 | 模板参数劫持路由：占位符二次展开、requires_approval 不覆盖 code.run/web.fetch、keyword 可塞 URL/指令 | 单遍渲染+参数禁花括号，requires_approval 覆盖全部非纯只读路由，keyword/text 禁 URL 与指令前缀 |
| M5 | 中 | 路径黑名单绕过：签名密钥/auth/.git/wallet/.npmrc/*.pfx/ADS 冒号/盘符段全通过 | 组件级判定：隐藏组件、密钥 token、危险后缀、ADS 全段冒号、Windows 保留名/非法字符拒绝 |
| M6 | 中 | 模板文件先全量读再查大小、深嵌套 JSON RecursionError 崩 CLI | stat 先查大小+限长读，RecursionError 转 DailyUtilityError |
| 低危 | 低 | 链接 DB/data_dir、tmp 可预测、status 撑爆、ro 无 timeout、description 校验口径 | 链接拒绝、tmp 唯一名、status 归并限长封顶、ro timeout=2、description/label/choices 同口径校验 |

### B 路 local_model_utility（中危 4 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | Mock code-explain 深层表达式 MemoryError 未捕获崩进程（含降级路径） | 捕 SyntaxError/MemoryError/RecursionError/ValueError 返回解析失败文案 |
| M2 | 中 | 标签/语气在定界块外拼提示词且不脱敏：二阶注入+密钥回显 | 先 redact 再校验，标签/语气进定界 JSON 数据区，分类回显过 redact |
| M3 | 中 | 用量库路径围栏：父目录链接放行、给任意既有库加表、只读 stats 也写盘、非库文件 traceback | 父链逐级拒链接、既有库表结构指纹校验、stats mode=ro 不建表不建目录、CLI 捕 sqlite3.Error 退出码 2 |
| M4 | 中 | 脱敏盲区：password is …、Authorization: Basic … 不脱敏 | redact_secrets 补 is/equals 分隔与 Basic/Digest 形态+回归测试 |
| 低危 | 低 | 超长参数、记录失败吞回复、体检文案矛盾、未分类标注 | 参数先限长、record_error 不吞回复、ready 须 PATH+可达+模型三齐、未分类明示候选外 |

### C 路 集成面（高危 2 + 中危 4 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | 探针只测子集：daily 探针只查内置>=12 不核简报数字/custom_error/自定义模板，local 探针只测体检+classify 却宣称四模板，篡改后验收+doctor 仍 PASS | 探针补种子库简报数字逐项对账、custom_error is None、内置精确 14、四模板各一例 Mock 断言、用量临时库记一条+反馈+原文不入库；结论措辞与实测一致并明示未测真实 Ollama |
| H2 | 高 | docs_check 能力宣称零校验：删两新模块+重生成 API 后全绿而 CLI 已崩 | documentation 补 REQUIRED_MODULES 静态映射：模块文件+CLI 入口存在、API_REFERENCE 含两模块节，生成器缺模块计结构化问题 |
| M2 | 中 | quickstart catalog/手册参数层不校验：catalog 改 --bogus-opt 仍全绿 | catalog 命令复用手册示例校验（选项+子命令+choices），手册补 choices 值与 daily 模板 id 枚举校验 |
| M3 | 中 | 参考式链接与 a href 不提取，链接围栏可绕过 | 提取参考式定义与 href/src 同围栏校验（脚注不误报） |
| M4 | 中 | API_REFERENCE 生成泄密：docstring/注解低熵密钥原样抄入 | 脱敏补通用 password/api_key/secret/token 赋值与 is/Basic 形态，生成后扫描命中拒绝落盘 |
| M5 | 中 | doctor 漏检：两新检查失败只 warn 且验收不进 caveats，不查 tools 文件/自定义模板损坏/用量库损坏，detail 未声明未测真实 Ollama | 两检查升 fail、必需路径补 daily/model 入口与两模块、custom_error 与用量库只读检查、detail 明示未测真实环境；验收 doctor warn 进 caveats 降 PASS_WITH_WARNINGS |
| 低危 | 低 | KPI goals 总数封顶 10、模板失败前端不诚实、KPI 假零 | goals_total COUNT(*) 真总数、模板失败明示不可用、KPI/home 不可读显示 - |

## 二、查过且无问题（要点）
- 模板只渲染不派发（dispatch_ready 恒 False）、报告/写意图
  审批门、自定义模板原子写与内置不可冒充口径成立。
- 本地模型默认 Mock 不连回环、分类标签越界回退、用量只记
  元数据不记原文（本轮探针实测入库字节无原文/密钥）。
- SQL 全参数绑定、sqlite closing、CLI UTF-8 stdio、文档
  静态 AST 不执行被检代码。

## 三、残余风险
- 脱敏为模式匹配：低熵/变形密钥、非标准路径形态仍可能
  漏检，简报/生成文档脱敏不是完备保证；手册 choices 校验
  对动态声明靠静态映射（model --template、daily --risk），
  新增动态 choices 须同步映射，自由文本参数值不校验。
- 用量库父链拒链接在 Windows junction/reparse 语义下为
  代码推断+Linux 实证，须 Windows 全量复验确认不误伤
  正常 TEMP/用户目录；真实 Ollama 环境未测（体检/模板
  真模型路径仅假 transport 实证）。
- 历轮残余口径如实保留：standard 技能默认启用待 Cameron
  拍板、Ed25519 非恒定时间、检查点同删、Windows 密钥
  DACL 未强制、离线清单无签名、web DNS TOCTOU、now 参数
  注入、审计链覆盖范围明示等，见 SECURITY_AUDIT_R8 残余。
- 联邦传输、生产 Listener/SCM、真实远程模型、OKX 实盘
  仍未批准；本轮不自动开启任何一项，GitHub 待推不构成
  发布。

## 四、回归
新增回归 45 例：test_security_audit_r9_a 17、r9_b 17、
r9_c 11（subprocess encoding=utf-8、sqlite closing、
symlink Windows skip）。行为变化：简报/告警/审批不可读
数值 None 不编造、计数与 recent 分离截断明示、模板参数
禁花括号/URL/指令前缀且非只读路由标需审批、路径组件级
黑名单、标签/语气定界 JSON、用量库指纹围栏与只读 stats、
探针种子对账与四模板实测、docs 必需模块/catalog/choices/
参考链接校验、doctor 两检查升 fail。Linux 全量与 Windows
复验数字见 docs/AGENT_RUNTIME.md 本轮记录（基线
failures=6/errors=99/skipped=10 口径、零新增相关失败）。
