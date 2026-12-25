# Make 任务提案接收接口契约 v1

状态：平台核心接收逻辑与 WSGI HTTP 适配器已实现并离线测试；适配器尚未挂载到服务器、未启动监听器、未部署，Make 联调尚未启用。Make 场景继续保持关闭。详见 `docs/TASK_INTAKE_HTTP.md`。

## 责任边界
- 平台主线负责人：聊天11，负责接收逻辑、认证、安全校验、持久幂等、审计和审批队列。
- Make 辅助线负责人：用户/辅助聊天，负责现有场景的字段映射、认证头传递、幂等和错误分支。
- 禁止重建场景、重复发送接收测试或直接调用本地执行器。
- 接收成功只表示持久化进入待审核，不授予执行权限。

## HTTP 契约（WSGI 适配器已实现；运行时未启用）
- Method: POST
- Path: /api/v1/task-proposals
- Content-Type: application/json
- Schema version: "1"
- Body（严格字段集合，不接受额外字段）：
  {
    "schema_version": "1",
    "task_id": "stable-unique-id",
    "task_type": "read_project | offline_test | create_backup | edit_project",
    "message": "task description",
    "source": "make",
    "requested_at": "2026-12-18T12:00:00+08:00"
  }

## Authentication
Required headers:
- X-XG-Key-Id: configured key identifier
- X-XG-Timestamp: 10-digit Unix timestamp
- X-XG-Nonce: unique 16-128 character [A-Za-z0-9_-] token
- X-XG-Signature: sha256=<hex HMAC-SHA256>

Signature input bytes:
  ASCII(timestamp) + "." + ASCII(nonce) + "." + raw_HTTP_body

HMAC key is at least 32 bytes and injected into the platform process from an approved secret store/configuration path. It must not be placed in Notion, Make scenario text, source code, task body, or logs. Key rotation uses a new key id; old keys are revoked separately.

Timestamp window: +/- 300 seconds. Nonces are persisted and single-use per key id. Body limit: 16 KiB. Message limit: 4,000 characters.

## Validation and idempotency
- Exact required fields; duplicate JSON keys rejected.
- task_id: 1-128 chars, letters/digits/dot/underscore/colon/hyphen.
- task_type allowlist: read_project, offline_test, create_backup, edit_project. These are proposals only; no execution occurs.
- source allowlist: make.
- requested_at must be ISO-8601 with timezone.
- task_id is the persistent idempotency key. Same id + same payload returns duplicate; same id + different payload returns conflict.
- Auth, schema, policy, nonce, or storage failures are rejected; never silently queued.
- Authenticated requests are audited with key id, request identifiers where safely parseable, payload digest, authentication result, validation result, and outcome; unauthenticated traffic is not written to the audit DB to avoid an unauthenticated write/DoS path.

## Responses
- 202: {"status":"accepted_for_review","task_id":"...","execution_started":false}
- 200: {"status":"duplicate","task_id":"..."}
- 400/401/409/413/422/503: {"status":"rejected","reason":"..."}
Only 202 means the proposal was durably stored in the review inbox. No response means no success assumption; caller should retry with the same task_id and a fresh nonce/signature.

## Implementation boundary
The core service and a WSGI adapter are implemented, but the adapter is not mounted and no socket/server is started. The adapter defaults to loopback peers only, applies in-process rate limiting, requires bounded Content-Length, rejects Transfer-Encoding and unsupported content encodings, and enforces JSON content type. `load_keyring_from_environment()` provides an explicit injection seam, but no real key is configured and environment variables are not a substitute for an OS-backed secret store. The WSGI server must separately enforce header limits/timeouts and reject duplicate/conflicting headers. No public endpoint, tunnel, credential retrieval, Make scenario edits, or live requests are included. Before enabling transport: implement and approve protected OS credential storage, choose a secure network path reachable from Make without exposing arbitrary local services, configure a hardened server/TLS/edge rate limit, and run joint negative/positive tests. Scene activation remains a separate explicit decision. See `docs/TASK_INTAKE_HTTP.md`.

### Authenticated nonce consumption

Every request with a valid HMAC and an in-window timestamp consumes its `(key_id, nonce)` exactly once, including requests later rejected for invalid JSON, duplicate JSON keys, schema mismatch, unsupported schema version, or field validation. Nonce registration and the authenticated rejection audit are committed atomically. Reuse returns HTTP 409 `replayed_nonce`; storage failure returns HTTP 503. Invalid signatures and out-of-window timestamps do not consume nonce.
