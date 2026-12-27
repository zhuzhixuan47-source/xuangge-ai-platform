# 安全审计 R7（v0.8 收官/v0.9 新模块复核）

日期：2026-12-26。基线：Linux 2184 tests（Windows 复验待连接恢复）。
范围：paper_lab（模拟盘回放/稳健性/熔断演练）、multimodal 深化
（VoiceSession/截图流水线/SpeechQueue）、v0.8 收官与 v0.9 集成面
（acceptance/doctor/文档口径），三路独立只读审计（A paper_lab，
B multimodal deepening，C 集成面），关键假设均以隔离探针实证。
威胁模型：不可信 K 线文件/转写/OCR 文本、畸形与极端输入、资源
耗尽、终端注入、状态机竞态、验收/doctor 口径谎报。本轮不启动
Listener/SCM、不发真实请求、不降低任何安全门槛。模拟盘永不接
实盘，语音/OCR 永不构成授权。

## 一、FAIL：真实问题（本轮已修复）

### A 路 paper_lab（中危 5 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | 工作量预算被二次项绕过：每根全量扫描 audit、snapshot 全量遍历、MA/Breakout 窗口切片，合法输入跑数分钟 | audit 增量游标、snapshot 增量前缀统计、MA 双滑动窗口运行和、Breakout 单调队列（均 O(1)/根且语义等价）；grid 工作预算 5M、窗口参数上限 100000。100k 根实测约 1.6–2.3s |
| M2 | 中 | CLI `--candles` 无上限先生成后校验，可先吃满内存 | 生成前校验 1..100000，样本生成同上限，超限退出码 2 |
| M3 | 中 | K 线 `inst_id`/symbol/未知 params 键终端注入（ESC 清屏+伪造行）；load_candles 裸 open 跟随链接、FIFO 挂死 | inst_id/bar/symbol 白名单；CLI 渲染剥离控制/bidi/零宽、JSON 转义危险字符；未知键 repr 截断；单次围栏限长读拒 FIFO/链接/非普通文件 |
| M4 | 中 | RiskLimits inf 上限架空风控、NaN/负费率崩溃或手续费变收入、极端价格 equity 溢出 traceback、JSON 可产 NaN | 全字段有限+区间校验（费率/mmr [0,1)、滑点 [0,10000)、上限有限）；价格量级围栏、溢出转业务错误；CLI json allow_nan=False |
| M5 | 中 | robustness 无有效邻居文本渲染 None 崩溃；畸形 K 线文件 IndexError/CandleDataError traceback，退出码与 drill FAIL 不可区分 | 渲染 None 显示占位；load_candles 畸形统一 CandleDataError、CLI 捕获退出码 2 |
| 低危 | 低 | symbol 静默零交易、drill 放宽限额未披露、末帧与 final 不一致未标注、seek 无进展死循环、params 外部篡改、类型错误不归一、robust 不要求基准盈利 | symbol 前置校验；parameters 披露 limits_relaxed 与实际 caps；末帧 pre_final_close 标注；seek 无进展保护+candles tuple+params 深拷贝；类型归一；基准非盈利 verdict 压 watch+flag |

### B 路 multimodal deepening（高危 1 + 中危 8 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | 播报稿脱敏绕过：`password is X`/`api key is X`、Authorization Basic、Bearer:、全角/西里尔同形、全角手机号、小写/PGP 私钥头、空格 JWT/身份证、[at] 邮箱、验证码均原样进播报稿与 CLI | 脱敏前 NFKC+同形映射；赋值支持 is/空格形、Authorization 整值、Bearer 冒号形、私钥头大小写不敏感含 PGP、空格分组与 OTP 规则 |
| M1 | 中 | 语音 dispatch_ready 过宽：闲聊/确认词即派发就绪，带 path 目录枚举/system_info/git_status 无需确认 | dispatch_ready 仅白名单无参只读；带 path 与系统/git 工具纳入敏感需确认；非 awaiting 的确认/取消词走澄清 |
| M2 | 中 | 注入的空 SpeechQueue 被 `or` 静默丢弃，容量配置失效 | is not None 判定保留注入队列 |
| M3 | 中 | finish/interrupt 不校验会话状态，播报与会话状态脱节、enqueue 返回误判开播条目 | 非 speaking 拒绝/状态同步；返回条目标注实际开播 |
| M4 | 中 | 打断回队满员先摘 current 再抛错，条目永久丢失、会话卡 speaking | 先查容量再摘，失败保持原状 |
| M5 | 中 | enqueue 不判超时复活过期会话，speaking 永不超时 | 各入口先 tick；新增 speaking 超时 |
| M6 | 中 | 失败调用毒化逻辑时钟；超大整数裸 OverflowError traceback | 校验通过后才推进时钟；逻辑时间限幅转业务错误 |
| M7 | 中 | dedupe 低优先级抑制 critical 告警；current TTL 永不释放 dedupe | 紧急入队升级替换；current 过期释放占位 |
| M8 | 中 | OCR 截断空文本时 metadata_only 掩盖尾部未判定；截图问题交易意图被掩盖 | truncated 强制 needs_confirmation+gate 标注；交易意图报 planned_only |
| 低危 | 低 | 确认词过宽、校验前副作用、bidi 回显、CLI 输入无 cap、max_turns 终身计数、snapshot 浅拷贝、mock OCR 未标注演示 | confirmed 带 requires_external_approval+摘要绑定；feed 先验后动状态；echo 剥 bidi/零宽；CLI cap+出错输出已完成 turns；turns 按激活计；深拷贝；mock 标注演示、--ocr 明示默认禁用 |

### C 路 集成面（高危 1 + 中危 6 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | v0.9 未纳入验收/doctor：删 paper_lab.py 或篡改语音确认派发，验收仍 36/36 PASS（假 PASS 实证） | paper_lab 真实探针并入量化步、多模态深化探针并入多模态步（保持 36 项）；doctor 新增 paper_lab 检查+深化探针；REQUIRED_TOOLS 补 strategy_lab/scheduler_setup。版本/基线统一留 v0.9 收官轮 |
| M1 | 中 | 验收 PASS 掩盖 doctor 磁盘 fail，终行无 caveat | 豁免写入 caveats/exemptions，verdict 降 PASS_WITH_WARNINGS，detail/终行/JSON 逐项披露 |
| M2 | 中 | 文档一致性假 PASS：子命令拼写/项数/基线漂移全漏过 | check_docs 校验手册项数=36、AST 解析 quickstart catalog 子命令须完整出现在手册（基线数字留收官） |
| M3 | 中 | doctor「严格只读」不成立：WAL 库新建并残留 -wal/-shm sidecar | 前后快照检测新 sidecar 并 warn 报告（不删除防并发），文案口径诚实化 |
| M4 | 中 | doctor 安全门 ok 过宽：写策略大幅偏离、凭据齐备、高风险技能/插件已启用均 ok | 偏离基线/凭据存在（只报名字）/高风险已启用/插件已启用一律 warn 列明 |
| M5 | 中 | R6 终端注入/FIFO 残余被新 dashboard/robustness --file 放大 | 见 A 路 M3（inst_id 白名单+围栏读+渲染卫生） |
| M6 | 中 | 审计口径步以报告文本冒充修复验证，doctor 子串可伪造 | 措辞改「报告记录…只核结构未重跑」；doctor 复用结构化校验 |
| 低危 | 低 | mock OCR 未标注、交易意图掩盖、确认词弱、drill 放宽未披露、quickstart critical 退出 0、手册索引过期 | 分别见 B 路低危/A 路低危；quickstart critical 退出码 1；手册索引指最新审计 |

## 二、查过且无问题（要点）
- paper_lab 无网络/OKX/key/文件 kill-switch 面；drill 强平优先
  诚实 FAIL；帧数有界；robustness 无效邻居如实报告不钳制。
- 语音确认不置 dispatch_ready、写/交易/报告/敏感只读必经待确认；
  截图 dispatch_ready 恒 False、OCR 默认禁用引擎零调用、OCR
  execute 必需二次确认；队列优先级/FIFO/溢出方向正确。
- 隔离验收不污染源树；市场/规则链/日历步为真实行为校验；
  新代码不消费离线清单、不接联邦传输。

## 三、残余风险
- 版本口径仍 0.8.0/基线 2150 与实际代码不一致，发布包以旧版本
  号含未收官功能——须 v0.9 收官轮统一版本/基线/README/CHANGELOG
  后才能宣称收官；本轮已把 v0.9 行为纳入验收/doctor 真实探针。
- 播报脱敏为模式匹配，新型凭据写法仍可能漏检；播报稿不得作为
  密钥外发的唯一防线。确认词仍偏宽，靠 requires_external_approval
  与无下游消费兜底，未来消费者不得把语音确认当审批。
- Windows 无 O_NOFOLLOW，围栏靠 reparse+身份复核收窄竞态；
  doctor WAL sidecar 只报告不清理。联邦传输、生产 Listener/SCM、
  真实远程模型、实盘仍未批准。

## 四、回归
新增回归 77 例：test_security_audit_r7_a 27、r7_b 30、r7_c 20
（subprocess encoding=utf-8、sqlite closing）。行为变化：非法
RiskLimits/symbol/窗口/grid 超预算/K 线畸形与链接拒绝；语音
dispatch_ready 收窄、敏感工具需确认；验收 verdict 可为
PASS_WITH_WARNINGS（豁免披露）；doctor warn 口径变严、WAL
sidecar 报告；quickstart 健康 critical 退出码 1。Linux 全量见
AGENT_RUNTIME 本轮记录（基线失败口径不变、零新增相关失败），
Windows 复验待连接恢复。
