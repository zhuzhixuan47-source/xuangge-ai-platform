# 安全审计 R3（v0.3 新模块复核 + R2 残留复核）

日期：2026-12-26。基线：Windows 1712/1712。
范围：ollama_local / multimodal / federation 三个 v0.3 新模块，
三路独立只读审计；威胁模型：本地恶意进程冒充回环服务、
不可信截图/语音/OCR 文本、外部实例伪造、畸形输入、资源耗尽。
本轮不启动 Listener/SCM、不发真实请求、不降低任何安全门槛。

## 一、FAIL：真实问题（本轮已修复）

### A 路 Ollama（中危 4 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | 回环无身份验证，本地进程抢占 11434 冒充 Ollama 截获提示/伪造计划 | 恒标注 identity_verified=False + 警告（status/probe/plan/CLI）；对端复验 127.0.0.1、拒重定向/代理、回包白名单，冒充最多影响建议文本 |
| M2 | 中 | 超时为单次 socket 超时，慢速滴漏可无限拖住规划 | 总截止时限：分块读+剩余时间压 socket 超时+deadline guard 关断；Content-Length 不符报错；顺带修传输 path 缺 /v1 |
| M3 | 中 | 模型验收/标题含控制字符二阶注入 | sanitize_untrusted_text 剥控制/ANSI/bidi/零宽；goal 前置校验+不可信定界；净化后为空整份拒绝降级 |
| M4 | 中 | 回包 model/models 控制字符终端注入 | 回包字段白名单；model 与请求比对；不安全 id 整个降级不回显 |
| 低危 | 低 | role/finish_reason 不验、修复重试回喂恶意键名、传输层不复验、CLI 降级退出码 0、截断无标志 | 逐项修复：role=assistant、finish_reason 白名单、错误模板不回键名、传输断言、降级退出码 3、截断标志全覆盖、planner 锁 |

### B 路 multimodal（中危 6 + 低危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| M1 | 中 | OCR/语音不可信文本无确认劫持只读工具（read_text/grep） | OCR 触发 execute 一律需确认；语音敏感工具需确认；写意图归一判定（零宽/繁简/紧凑形）三通道一致 |
| M2 | 中 | 播报稿密钥/PII 脱敏不完整 | 扩围脱敏（sk-/Bearer/JWT/密码/邮箱/手机/IP/敏感文件名/file:// 等）；未闭合围栏整段略去；行内代码不保留；greeting 同清洗限长 |
| M3 | 中 | 像素炸弹无总像素/帧数上限 | 总像素 ≤1 亿、帧数 ≤512、像素×帧 ≤2 亿，真帧解析计数 |
| M4 | 中 | 路径 TOCTOU + CLI 二次无围栏重读 | 单次围栏读 read_image_file（openat/O_NOFOLLOW/fstat/限长读），CLI 复用同一字节 |
| M5 | 中 | PNG 文本键名携带密钥/ANSI 回显 | 键名可打印白名单+密钥词丢弃 |
| M6 | 中 | 播报/OCR 输入输出无界 | 入参限长后清洗、OCR 输出硬上限、Mock 限长 |
| 低危 | 低 | polyglot/重复 IHDR/无 CRC、EXIF 标记不全、UNC、OCR 截断掩盖写意图、类型校验、原文回显注入 | 严格结构校验、EXIF 补全、路径形态拒绝、全文本先查写意图、类型校验、回显去控制字符 |

### C 路 federation（高危 4 + 中危）
| 编号 | 严重度 | 问题 | 修复 |
|---|---|---|---|
| F01/F02 | 高 | 委托受理不验签，冒充 trusted 得 acceptable；HMAC 无法核验对端 | fail-closed 降级：evaluate 永不 acceptable，known/trusted 只到 needs_confirmation 且标注 signature_verified=False |
| F03 | 高 | 无签名 verify_* 返回 ok=True；回执绑定校验缺失 | 无有效自验签名 ok=False；回执补 from/to/status/audit/schema/签名者绑定 |
| F04 | 高 | 记忆密钥过滤可绕过、category 不过滤 | 凭据格式扩围+归一化扫描；category 扫描+敏感类默认剔除；整包复扫命中拒绝 |
| F05 | 中 | 重放/永不过期/issued 不查 | issued 窗口、TTL 60s–7d、ID/nonce 格式、可选已见登记防重放 |
| F06 | 中 | 广告安全门只验两项、未知字段放行 | 五门全验、严格 schema 拒未知字段 |
| F07 | 中 | 直构造信任提升/子串匹配 | __post_init__ 全量校验、事后篡改 fail-closed、精确匹配 |
| F08 | 中 | 身份落盘 tmp 链接/权限 | O_EXCL 唯一 tmp+0600+fsync+链接拒绝+默认不覆盖；load 限大小/权限 |
| F09 | 中 | 弱密钥可爆破 | secret ≥32 字节+低熵拒绝 |
| F10 | 中 | 共享包无过期无验包 | share_id+expires_at+verify_share_package |
| F12 | 中 | 控制字符 UI/日志欺骗 | 文本字段拒 Cc/Cf/Cs |

## 二、残余风险（未修复，注明原因）

| 编号 | 严重度 | 风险 | 现状 / 后续 |
|---|---|---|---|
| F01（余） | 高 | 无非对称签名，对端身份根本不可核验 | 已 fail-closed 到人工确认；接任何传输前必须 Ed25519+公钥钉住（需 Cameron 批准接网） |
| F11 | 中 | federation 信任变更/委托判定/记忆导出无审计链 | 接传输前接入哈希链审计 |
| F12（余） | 中 | 能力与任务内容不绑定，trusted 只读任务文本可含提示注入 | 下游安全门兜底；接真实模型前做任务内容策略 |
| A-M1（余） | 中 | 回环冒充无法根治（明文 HTTP 无认证） | 已明示未验证；敏感上下文永不进本地模型提示 |
| B-M6（余） | 中 | OCR 引擎同步调用无超时，挂死阻塞 | 引擎契约声明；子进程隔离列后续 |
| R2 残留 | 高/中 | 备份无签名/未加密、技能内置默认启用、目标终身预算 | 待 Cameron 决策（同 R2，无变化） |
| R2 残留 | 中 | now 注入、junction TOCTOU、diff 中部、哈希链字段、token 分权、namespace 写授权、沙箱 Windows 限额、web DNS TOCTOU | 同 R2；开启对应功能/接真实模型前处理 |

注：B-05 技能启用门已部分落地（新装默认禁用、坏状态 fail-closed），
但内置默认启用、JSON 直投 skills/ 目录绕过新装禁用，仍待 Cameron 拍板。

## 三、PASS：复查无问题的主要面

- Ollama 默认禁用真不连接、回环常量寻址、禁代理拒重定向、
  模型永不构成授权、无凭据面。
- multimodal 三模态统一安全门、OCR 默认禁用零执行、
  图片解析有界、路径围栏主干、零成本不联网属实。
- federation 默认 untrusted、记忆默认 deny、写/交易/代码
  永不委托、身份文件不入备份包。

## 四、验证

- 回归测试：test_ollama_local 35、test_multimodal 44、
  test_federation 26 例全过（含本轮新增）。
- Linux 全量与 compileall 结果见本轮交付报告
  （零新增相关失败为门槛）；Windows 复验由父 agent 执行。
- 行为变化：ollama CLI 降级退出码 0→3（--allow-degraded 可恢复）；
  federation 旧信封/回执/共享包格式被新校验拒绝（骨架无持久化工件）；
  严格图片结构校验拒绝带尾随数据的 polyglot 文件。
