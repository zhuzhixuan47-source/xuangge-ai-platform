# 安全审计 R8（v1.0 准备全平台终审）

日期：2026-12-26。基线：Linux 2284 tests（Windows 复验待连接恢复）。
范围：integration_drill（全平台整合演练）、documentation（文档
完整性校验/API 生成）、全平台残余复核（R1–R7 残余逐项状态 +
跨模块口径一致性），三路独立只读审计（A integration_drill，
B documentation，C 全平台残余），关键假设均以隔离探针实证。
威胁模型：仓库内被植入文件/符号链接/junction、不可信文档与
源码、畸形与极端输入、资源耗尽、终端注入、验收/演练/文档
校验口径谎报。本轮不启动 Listener/SCM、不发真实请求、不降低
任何安全门槛。演练与验收的隔离声明必须实测成立，清单草案
不构成上线批准。

## 一、FAIL：真实问题（本轮已修复）

### A 路 integration_drill（高危 2 + 中危 7 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | 沙箱拷贝跟随符号链接/junction 且无大小/数量上限：链接解引用使技能/插件链接检查失效，指向 /dev/zero 无界写满磁盘（acceptance 共用同一搭建函数） | 源目录与每文件 lstat 拒绝链接/junction/reparse、只普通文件、单文件/总量/数量上限、有界流拷贝 open 后 fstat 复核、超限 fail-closed |
| H2 | 高 | 工具执行绑定真实项目根而非沙箱根：演练/验收技能可读真实 data/ 与真实 config，「不触碰真实 data/」不成立，safety 为写死常量 | project_root 参数化透传 gateway→executor→worker env（XG_PROJECT_READ_ROOT，构造方给值不继承 ambient），handlers 按该根读；哨兵实测真实根不可见 |
| M1 | 中 | setup/种子失败抛 traceback、无报告、路径泄漏、聚合短路 | setup 进 FAIL 报告、聚合三部分隔离、CLI 兜底退出码 1 脱敏不抛堆栈 |
| M2 | 中 | detail 脱敏不完整：父目录/源根路径、密钥原文、Bidi 可直达报告 | 剥 bidi/零宽、密钥样式打码、多路径变体替换、先脱敏后截断 |
| M3 | 中 | 无整体超时/资源预算、整包 read_bytes、文档无界读跟随链接、磁盘 fail 静默排除仍 PASS | 整体 deadline 段间检查、有界流式读写拒链接、磁盘 fail 进 caveat 并降 PASS_WITH_WARNINGS |
| M4 | 中 | 真实 config 原样拷入、安全姿态靠下游默认值、safety 不察觉漂移 | 显式关 web/code/本地模型；沙箱副本收紧 provider transport 与 auto_approve 上限，不动真实 config |
| M5 | 中 | 清单校验器非全函数（不可哈希类型崩溃）、render 未转义可注入伪造批准条目 | 全字段类型/长度/items 上限、validate 永不抛、render 转义 |
| M6 | 中 | 「失败即护栏生效」证据弱化：回滚任何异常算拒绝、空段 PASS、健康 warn 忽略 | 只认 BackupError+验签类原因、空段 FAIL、warn 进 caveat |
| M7 | 中 | 临时目录清理失败掩盖结果并残留含 config/密钥副本 | ignore_cleanup_errors + 清理残留进 caveat 不掩盖 verdict |
| 低危 | 低 | 库 API 路径围栏、CLI --json/--markdown 冲突、format 未清洗、测试覆盖缺口 | CLI 兜底与清洗补齐；库 API 仍限受信调用方（残余） |

### B 路 documentation（高危 3 + 中危 8 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | _read 无类型/围栏/实读上限：FIFO 挂死、/dev/zero OOM 崩 CLI、符号链接越界读（doctor 同型） | 围栏限长读：逐级 lstat 拒链接/junction、拒非普通文件、O_NOFOLLOW/O_NONBLOCK+fstat 身份复核、分块实读上限、诊断分型 |
| H2 | 高 | 链接正则二次方 ReDoS（128k 全 [ 输入 15.5s，4MiB 文档外推数小时） | 线性扫描提取、文本/目标长度与每文档链接数上限 |
| H3 | 高 | API 生成不转义不脱敏：docstring HTML/JS 注入、签名默认值密钥原样抄入生成文档随仓库发布 | 默认值一律渲染 =…、docstring HTML 转义中和反引号/链接/标签、密钥样式脱敏、模块名转义 |
| M1 | 中 | 坏模块 fail-open：语法错误/超限/非 UTF-8 模块 generate 后 check 仍 ok | 生成器结构化问题计入 check problems，generate-api 退出 1 |
| M2 | 中 | 手册示例多路绕过：python/正斜杠/双空格不提取、截断吞选项、短选项不查、free-form 跳过、字面量兜底放行、choices 值冒充子命令 | 提取认 py/python/两种斜杠/多空格/同行多条、截断只认空格+#、短选项校验、health/docs_check 真校验、删字面量兜底只认声明 |
| M3 | 中 | 链接围栏缺失：绝对路径/file:/目录/穿越只做 exists 探测成 oracle，UNC 可触发 SMB 网络探测 | URL 解码、拒绝对/盘符/UNC/非白名单 scheme、规范化强制 root 内、目标普通文件、锚点校验 |
| M4 | 中 | 内容口径子串「念咒」通过；README/CHANGELOG 空白仍全绿 | README/CHANGELOG 非空+版本一致并入 check（标记章节化列残余） |
| M5 | 中 | write_api_reference TOCTOU + Windows junction 绕过 | 先生成临写前复检父目录链接/junction 与 resolve 根内、写后校验 |
| M6 | 中 | generate-api --root 写错路径也成功并建目录树 | root 不存在/无包/零模块报错不建树 |
| M7 | 中 | problems 终端注入与密钥回显；文档无密钥扫描 | problems 清洗限长、query 脱敏、高置信密钥扫描只报位置 |
| M8 | 中 | problems/模块/示例总量无上限可撑爆输出 | 展示上限+总数、文件数/总字节预算 |
| 低危 | 低 | 落盘权限 0600、无目录 fsync、BOM/CRLF 等价措辞、诊断无行号、CLI 崩溃面 | 权限恢复 644、诊断分型；其余列残余 |

### C 路 全平台残余（高危 2 + 中危 7 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| H1 | 高 | 发布包 secrets_included=false 可为假：.py/.md 内密钥值不扫描；sidecar 跟随符号链接覆写、tmp 名可预测 | 文本高置信密钥形态扫描命中排除并计数（真实树 512 文件零误报）、sidecar/tmp O_EXCL 唯一名+拒链接 |
| H2 | 高 | write_approval 祖先链接别名：批准 docs/sub/note.md 实际写进 config/sub/，硬下限被别名架空 | 逐级祖先拒链接/junction/reparse、execute 复核解析相对路径与提交一致否则拒绝+审计 |
| M1 | 中 | SQLite 只读 URI 未转义 16 处：路径含 # 静默读错 decoy 库、? 注入参数 | 全仓改 as_uri 转义（含 agent_chat 最后一处） |
| M4 | 中 | code_sandbox disabled 配置与无配置都直接执行，与默认禁用口径相反 | 默认 enabled=False 且函数内强制校验，not_enabled 返回 |
| M5 | 中 | 子进程输出父进程无界缓冲（code_sandbox） | 双管道流式限长读、超硬上限 kill、output_limit_exceeded 标注 |
| M6 | 中 | production_started 未实测却在 doctor/acceptance/drill 被断言为实查 | 消费方改未实测口径（unknown_not_measured） |
| M7 | 中 | 审计链覆盖不一致（goal/rule/intake 不在链内）文案过宽；_clean 副本不剥 bidi | 覆盖范围明示 coverage_note（不改哈希字段防破链）；清洗统一剥 bidi/零宽 |
| M8 | 中 | verify_package zip bomb 无界读入内存 | 先查条目大小上限、流式哈希、重复条目拒绝、包内密钥复查 |
| M9 | 中 | v1.0 新模块未纳入验收真实探针（R7 H1 模式）：篡改 drill verdict 验收不发现 | 验收并入 drill 独立探针（坏清单须被检出、草案口径、文档对照） |
| 低危 | 低 | 清单字段未校验、h2d 无 UTF-8、allow_nan 口径、命令行长度、文件占用文案、agent_goals 巨型列、沙箱拷贝（同 A-H1）、provider enabled 误读 | h2d UTF-8 修复、清单校验见 A-M5、沙箱见 A-H1；其余列残余 |

## 二、历轮残余状态（要点）
- 已关闭：联邦非对称签名骨架（传输仍未批准）、联邦审计链、
  备份签名、终身预算、README 基线一致。
- 部分关闭：备份加密默认关、技能门（standard 内置与 JSON 直投
  standard 技能默认启用待 Cameron 拍板、旧格式未绑定 enabled
  放行）、diff 截断、console token、沙箱 Windows 限额、
  production_started 口径（本轮消费方已改未实测）。
- 仍存在但口径如实：Ed25519 非恒定时间、检查点三件套同删、
  Windows 密钥 DACL 未强制、离线清单无签名、effectiveness
  无哈希链、Ollama 回环冒充、OCR 引擎同步无超时、now 参数
  注入、审计链 status 字段不在哈希内、namespace 无写授权、
  web DNS TOCTOU、paper kill 可解除、确认词偏宽、播报脱敏
  模式匹配局限（本轮补 secret key/mnemonic/pin 三类）。
- 版本口径：0.9.0/基线 2284 一致；v1.0 准备功能随 0.9.0 包
  导出靠 CHANGELOG「未发布」节披露，v1.0 收官轮统一。

## 三、查过且无问题（要点）
- drill/CLI 零 subprocess 与命令注入面，清单 command 永不执行；
  备份层验签后恢复、密钥排除 fail-closed；SQL 全参数绑定。
- documentation 静态 AST 不执行被检代码；check 无业务写副作用；
  acceptance 集成 fail-closed。
- sqlite closing、UTF-8（h2d 本轮补齐）、密钥不入链/不入包
  白名单、默认禁用口径（web/sandbox/OCR/联邦/实盘未开启）。

## 四、残余风险
- Windows 实机未验：junction/reparse、UNC 探测、TEMP ACL、
  AV 锁文件、8.3 短名均为代码推断+Linux 实证，须连接恢复后
  在 Cameron PC 复验全量。
- 密钥形态扫描为高置信模式：短于阈值/低熵密钥仍可能漏检，
  secrets_included=false 不是完备保证；文档标记章节化、
  参考式链接校验未做。
- extended/readonly 子进程输出无界缓冲、agent_goals 巨型列、
  allow_nan 口径、文件占用文案等低危未全修；库 API 路径
  围栏限受信调用方。
- 联邦传输、生产 Listener/SCM、真实远程模型、OKX 实盘仍未
  批准；v1.0 发布不自动开启任何一项。

## 五、回归
新增回归 69 例：test_security_audit_r8_a 26、r8_b 26、r8_c 17
（subprocess encoding=utf-8、sqlite closing、symlink Windows
skip、FIFO 仅 POSIX）。行为变化：沙箱拷贝拒链接/超限、工具
只读沙箱根、演练 verdict 可为 PASS_WITH_WARNINGS、清单校验
更严、文档校验计数口径变化（示例 205/选项 85/子命令 271）、
API 签名默认值渲染 =…、发布包密钥文本排除、写批准祖先链接
拒绝、沙箱默认不执行、URI 转义。Linux 全量见 AGENT_RUNTIME
本轮记录（基线失败口径不变、零新增相关失败），Windows 复验
待连接恢复。
