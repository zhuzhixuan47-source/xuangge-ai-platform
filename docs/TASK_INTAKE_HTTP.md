# Task Intake HTTP Adapter｜安全边界与运行说明

日期：2026-12-18
状态：WSGI 适配器已实现并离线测试；未挂载到服务器、未启动监听器、未开放网络端口。

## 实现范围

- 模块：`src/xg_platform/task_intake_http.py`
- 测试：`tests/test_task_intake_http.py`
- 入口：`POST /api/v1/task-proposals`
- 适配器只把 HTTP 请求转换为现有 `TaskIntakeService.submit()` 调用；接收成功仍只是持久化进入 `accepted_for_review`，不会执行任务。
- 适配器不创建 socket、不启动 WSGI server、不调用 subprocess，也不自动挂载到任何应用。

## 传输层拒绝规则

- 默认只允许真实连接对端地址 `127.0.0.1` 和 `::1`；不信任 `X-Forwarded-For` 等客户端可控头。
- 只允许精确路径和 POST 方法；其他路径 404、其他方法 405。
- 只接受 `application/json` 或 `application/json; charset=utf-8`。
- 要求合法 `Content-Length`；缺失返回 411，格式非法返回 400，超过 16 KiB 在读取请求体前返回 413。
- 拒绝 Transfer-Encoding 和非 identity Content-Encoding；不接受压缩请求体或 chunked 请求体。
- 只读取声明长度的字节数；请求体短读或读取异常均拒绝。
- 响应设置 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`，不回显请求正文。
- 传输层滑动窗口限流默认每个对端地址 60 秒最多 30 次，客户端状态上限 1024；超过返回 429。该限流是单进程内存状态，不是跨进程/跨机器的全局限流。

## HMAC 密钥注入接口

`load_keyring_from_environment()` 从调用方明确传入的环境映射（默认 `os.environ`）加载密钥：

- `XG_TASK_INTAKE_KEY_IDS`：逗号分隔的 key id。
- `XG_TASK_INTAKE_HMAC_KEY_<ID>`：对应 HMAC secret，UTF-8 至少 32 字节。
- key id 仅允许 1–64 位字母、数字、下划线和连字符；支持同时加载多个 key id 以便轮换。
- 缺失、重复、非法 ID 或弱密钥均 fail closed；异常不包含密钥内容。

重要限制：目前没有设置任何真实环境变量或密钥。环境变量加载器只是注入接口，不等同于 Windows Credential Manager/DPAPI，也没有解决进程环境继承与主机管理员权限问题。真实部署前必须完成受保护的 OS 凭据存储实现与 ACL/轮换验收；不得把密钥写入源码、Notion、Make 场景正文或日志。

## WSGI 服务器必须额外保证的事项

WSGI 应用无法独立控制底层 HTTP 服务器读取请求头/请求体的行为。未来即使部署，也必须选择并配置经过审查的 WSGI server / reverse proxy，并至少保证：

1. 限制请求行和请求头总大小、头部数量及读取超时。
2. 在进入 WSGI environ 前拒绝重复或冲突的关键请求头，尤其是 Content-Length、Transfer-Encoding、Content-Type 和认证头。
3. 拒绝 Content-Length 与 Transfer-Encoding 冲突，防止请求走私；本适配器本身拒绝 WSGI environ 中出现的 Transfer-Encoding。
4. REMOTE_ADDR 必须由可信服务器写入并代表实际 socket 对端；不得直接信任转发头。
5. 生产多 worker / 多实例时，在可信入口增加共享限流；不能依赖此进程内限流抵御分布式流量。
6. 生产入口必须使用 TLS，并限制可访问网络范围；不允许直接暴露任意本地服务。

## 当前不可用能力与禁止事项

- 当前没有 WSGI server 配置或启动脚本；未绑定任何 IP/端口。
- 默认 loopback peer policy 无法让云端 Make 直接访问本机；不能把 `127.0.0.1` 端点描述成 Make 可达。
- 尚未选择安全网络路径、部署位置、TLS 证书和 OS 凭据存储。
- 不得为联调擅自开放公网端口、设置反向隧道、修改防火墙或启用 Make 场景。
- 不得把接收任务提案解释为任务执行授权；后续仍需平台审批队列与权限检查。

## 离线验证

`tests/test_task_intake_http.py` 覆盖合法请求、错误路径/方法、非 loopback 对端、伪造转发头、Content-Type、Content-Length、超大请求体预拒绝、Transfer-Encoding、Content-Encoding、短读、认证拒绝、限流、限流窗口回收、客户端容量上限和多 key 轮换配置。

当前专项测试：23 项通过。完整平台回归测试：175/175 通过；`compileall` 通过。
