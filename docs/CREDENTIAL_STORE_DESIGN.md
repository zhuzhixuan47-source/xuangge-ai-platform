# 凭据存储设计基线（第二阶段 2.2）

状态：仅完成接口契约与离线 Mock 测试；没有 Windows Credential Manager / DPAPI 后端。

## 目标与边界

- 真实凭据读取、创建、修改、删除全部保持关闭。
- 任何真实后端必须由受信任的服务端组合根注入；普通 Agent、模型输出和外部请求不能选择凭据名称或后端。
- 凭据不进入源码、任务数据、共享记忆、审计正文、异常消息、Notion 或模型提示。
- 不提供“列出全部凭据”接口；调用方只能按固定逻辑名称访问。
- 后端不可用、身份不匹配、权限不明或数据损坏时必须 fail closed，不回退到明文文件或环境变量。

## Windows 后端候选

### Windows Credential Manager（Generic Credential）

适合按当前 Windows 用户身份管理少量应用级凭据。平台只需保存稳定的逻辑 target 名称，底层凭据由 Windows 凭据管理机制管理。实现前仍需验证目标身份、远程会话/服务身份行为、目标命名冲突、轮换与删除语义；不能假定交互式 Administrator 与未来服务 SID 是同一个安全主体。

### DPAPI（优先 CurrentUser 范围评估）

适合应用自行管理加密 blob 与元数据的场景。CurrentUser 范围将解密能力绑定到用户上下文，但应用必须自行设计文件 ACL、原子写入、版本迁移、轮换、备份恢复和防止密文被替换的完整性策略。LocalMachine 范围会扩大同机可解密主体，除非另有严格 ACL，不作为默认选择。

## 当前推荐路径

1. 第一版真实后端优先评估 Windows Credential Manager Generic Credential，限定当前用户范围。
2. 在 Guardian / 服务化身份确定前，不把当前 Desktop Commander Administrator 身份写死为未来生产身份。
3. 如果最终以独立 Windows 服务 SID 运行，再按服务身份重新评估 Credential Manager 与 DPAPI CurrentUser；不得把用户配置文件密钥直接复制给服务。
4. 保留 DisabledCredentialStore 为默认注入；没有明确配置和启用开关时，任何读取/写入/删除均失败。
5. 真实后端上线前增加身份绑定、ACL、轮换、删除、备份恢复、异常脱敏、并发访问和故障注入测试；不允许测试使用真实 API Key。

## 已实现的离线契约

- 逻辑名称限定为 ASCII 小写标识符，可使用点、短横线和下划线分段；禁止路径、空白、控制字符和 Unicode 混淆。
- Secret 字符串限制为 1–16,384 字符，拒绝 NUL 与纯空白；错误不回显输入。
- DisabledCredentialStore 仍是默认实现，所有有效请求都明确拒绝。
- 测试 Fake 仅存在于测试模块，覆盖创建、读取、轮换、删除、无记录、非法输入和并发写入；不作为生产后端。

## 未完成

- 未实现 Windows Credential Manager 或 DPAPI。
- 未读取现有凭据，未创建、修改或删除系统凭据。
- 未配置环境变量、真实 API、网络传输或费用。
- 未将凭据接口接入 OpenAI adapter；真实模型调用仍不可达。
