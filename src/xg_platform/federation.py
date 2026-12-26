"""协作网络准备（v0.3 多实例/联邦骨架，离线、零成本、默认不信任）。

三件事，全部只做协议与策略骨架，不启动任何网络服务：
1. 实例身份与能力广告：本地生成实例 ID 与签名清单（HMAC-SHA256，
   密钥只存本机 data/、永不进清单/永不外发），广告只声明可委托
   的只读能力与安全门状态；清单可离线校验完整性与签名。
2. 任务委托协议骨架：委托信封（任务/验收标准/能力/预算/过期/
   nonce/签名）与验收回执（状态/结果摘要哈希/审计 verdict）；
   信任分级默认 untrusted——外部实例默认不信任，委托一律拒绝，
   known 仅只读摘要且需本地确认，trusted 也只限只读能力白名单，
   写/交易/代码执行能力永不委托。
3. 跨实例记忆共享策略：默认不共享，显式白名单（实例+命名空间+
   分类+过期）才允许导出；角色私有命名空间默认不共享，含疑似
   密钥内容条目一律剔除，导出包带清单哈希可校验。

本模块不联网、不监听端口、不发请求；委托/回执/共享包都只是
本地 dict/JSON 结构，真实传输与对端身份核验留待 Cameron 批准
后再接（届时须换非对称签名与传输层认证，HMAC 仅作本地骨架）。
外部输入（对端清单/信封/回执/共享请求）一律按不可信数据校验，
永不构成授权，执行仍走本地安全门与审批。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import __version__

SCHEMA_VERSION = 1
MAX_TEXT_CHARS = 4000
MAX_CRITERIA = 20
MAX_CAPABILITIES = 32
MAX_DELEGATION_TTL_SECONDS = 7 * 24 * 3600
MAX_BUDGET_USD = 5.0
MAX_SHARE_ITEMS = 500

# 可委托能力白名单：只读/摘要类。写/交易/代码/电脑控制永不委托。
DELEGABLE_CAPABILITIES = frozenset({
    "project.read", "memory.read", "task.summarize", "task.review",
    "research.public", "research.quant", "text.process",
})
# 明确永不委托（广告里出现即拒绝，防对端谎报可委托面）。
NEVER_DELEGABLE = frozenset({
    "project.write", "paper.trade", "okx.readonly", "code.run",
    "tests.run", "web.read", "computer.read", "computer.control",
    "business.research", "backtest.offline", "memory.write",
    "task.route",
})

TRUST_LEVELS = ("untrusted", "known", "trusted", "self")
# 每级信任允许受理的委托能力（self 为本机内部，不经联邦）。
_TRUST_CAPABILITIES: dict[str, frozenset[str]] = {
    "untrusted": frozenset(),
    "known": frozenset({"task.summarize", "task.review"}),
    "trusted": DELEGABLE_CAPABILITIES,
    "self": DELEGABLE_CAPABILITIES,
}

_INSTANCE_ID_RE = re.compile(r"^xg-[0-9a-f]{16}$")
_SECRET_LIKE_RE = re.compile(
    r"(?i)(api[_-]?key|secret|password|passwd|token|credential|"
    r"private[_-]?key|BEGIN [A-Z ]*PRIVATE KEY|sk-[A-Za-z0-9]{16,})")


class FederationError(ValueError):
    """联邦骨架输入不合法（清单/信封/回执/策略校验失败）。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise FederationError(f"{field_name} 必须是 ISO8601 时间字符串")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FederationError(f"{field_name} 时间格式不合法") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _digest(payload: dict) -> str:
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _sign(payload: dict, secret: bytes) -> str:
    return hmac.new(secret, _canonical(payload),
                    hashlib.sha256).hexdigest()


def _check_text(value: Any, field_name: str, *, required: bool = True) -> str:
    if not isinstance(value, str):
        raise FederationError(f"{field_name} 必须是字符串")
    text = value.strip()
    if required and not text:
        raise FederationError(f"{field_name} 不能为空")
    if len(text) > MAX_TEXT_CHARS:
        raise FederationError(f"{field_name} 超过 {MAX_TEXT_CHARS} 字上限")
    return text


def _check_instance_id(value: Any, field_name: str = "instance_id") -> str:
    if not isinstance(value, str) or not _INSTANCE_ID_RE.match(value):
        raise FederationError(f"{field_name} 格式不合法（应为 xg-<16位十六进制>）")
    return value


# ------------------------------------------------------------ 实例身份
@dataclass
class InstanceIdentity:
    """本机实例身份。secret 只存本机，永不进广告清单。"""

    instance_id: str
    display_name: str
    created_at: str
    _secret: bytes = field(repr=False)

    @property
    def key_fingerprint(self) -> str:
        return hashlib.sha256(self._secret).hexdigest()[:16]

    def sign(self, payload: dict) -> str:
        return _sign(payload, self._secret)

    def verify(self, payload: dict, signature: Any) -> bool:
        if not isinstance(signature, str):
            return False
        return hmac.compare_digest(self.sign(payload), signature)


def create_identity(display_name: str = "轩哥AI智能体平台",
                    *, secret: bytes | None = None,
                    now: datetime | None = None) -> InstanceIdentity:
    name = _check_text(display_name, "display_name")
    if len(name) > 80:
        raise FederationError("display_name 超过 80 字上限")
    key = secret if secret is not None else secrets.token_bytes(32)
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise FederationError("实例密钥至少 16 字节")
    instance_id = "xg-" + hashlib.sha256(bytes(key)).hexdigest()[:16]
    return InstanceIdentity(instance_id=instance_id, display_name=name,
                            created_at=_iso(now or _now()),
                            _secret=bytes(key))


def save_identity(identity: InstanceIdentity, path: Path) -> Path:
    """落盘本机身份（含密钥，文件应只在本机 data/，切勿外发/备份）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "instance_id": identity.instance_id,
        "display_name": identity.display_name,
        "created_at": identity.created_at,
        "secret_hex": identity._secret.hex(),
        "warning": "本机联邦签名密钥，切勿外发或进备份/仓库",
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)
    return path


def load_identity(path: Path) -> InstanceIdentity:
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FederationError("实例身份文件不可读或损坏") from exc
    if not isinstance(payload, dict):
        raise FederationError("实例身份文件格式不合法")
    try:
        secret = bytes.fromhex(str(payload.get("secret_hex", "")))
    except ValueError as exc:
        raise FederationError("实例密钥编码损坏") from exc
    identity = create_identity(str(payload.get("display_name", "")),
                               secret=secret)
    if identity.instance_id != payload.get("instance_id"):
        raise FederationError("实例 ID 与密钥不匹配（文件被篡改？）")
    identity.created_at = _check_text(payload.get("created_at"),
                                      "created_at")
    return identity


# ------------------------------------------------------------ 能力广告
def build_capability_advertisement(
        identity: InstanceIdentity,
        capabilities: Any = None,
        *, now: datetime | None = None,
        ttl_seconds: int = 24 * 3600) -> dict:
    """生成本地签名能力广告清单（不联网，离线可校验）。"""
    caps = list(capabilities) if capabilities is not None else sorted(
        DELEGABLE_CAPABILITIES)
    _validate_capabilities(caps)
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) \
            or not 60 <= ttl_seconds <= MAX_DELEGATION_TTL_SECONDS:
        raise FederationError("广告有效期须在 60 秒到 7 天之间")
    moment = now or _now()
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "capability_advertisement",
        "instance_id": identity.instance_id,
        "display_name": identity.display_name,
        "platform_version": __version__,
        "key_fingerprint": identity.key_fingerprint,
        "capabilities": sorted(set(caps)),
        "safety_gates": {
            "write_requires_local_approval": True,
            "trading_delegable": False,
            "code_execution_delegable": False,
            "memory_sharing_default": "deny",
            "accepts_delegation_from_untrusted": False,
        },
        "issued_at": _iso(moment),
        "expires_at": _iso(moment + timedelta(seconds=ttl_seconds)),
    }
    return {**body, "digest": _digest(body),
            "signature": identity.sign(body)}


def _validate_capabilities(caps: Any) -> list[str]:
    if not isinstance(caps, (list, tuple)) or not caps:
        raise FederationError("capabilities 必须是非空列表")
    if len(caps) > MAX_CAPABILITIES:
        raise FederationError("capabilities 数量超限")
    out: list[str] = []
    for cap in caps:
        if not isinstance(cap, str) or not cap.strip():
            raise FederationError("capability 必须是非空字符串")
        cap = cap.strip()
        if cap in NEVER_DELEGABLE:
            raise FederationError(f"能力 {cap} 永不委托，不得广告")
        if cap not in DELEGABLE_CAPABILITIES:
            raise FederationError(f"未知/不可委托能力 {cap}")
        out.append(cap)
    return out


def verify_advertisement(manifest: Any, *,
                         identity: InstanceIdentity | None = None,
                         now: datetime | None = None) -> dict:
    """校验（对端）广告清单：结构/能力/过期/摘要，签名可选核验。

    无本机密钥时只能验完整性摘要，签名核验需对端公钥体系
    （骨架阶段如实标注 signature_verified=False，不假装可信）。
    """
    if not isinstance(manifest, dict):
        raise FederationError("广告清单必须是对象")
    if manifest.get("kind") != "capability_advertisement":
        raise FederationError("广告清单 kind 不合法")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise FederationError("广告清单 schema_version 不支持")
    _check_instance_id(manifest.get("instance_id"))
    _check_text(manifest.get("display_name"), "display_name")
    caps = _validate_capabilities(manifest.get("capabilities"))
    gates = manifest.get("safety_gates")
    if not isinstance(gates, dict) \
            or gates.get("trading_delegable") is not False \
            or gates.get("code_execution_delegable") is not False:
        raise FederationError("广告安全门声明不合法（交易/代码不得委托）")
    expires = _parse_iso(manifest.get("expires_at"), "expires_at")
    moment = now or _now()
    if expires <= moment:
        raise FederationError("广告清单已过期")
    body = {k: v for k, v in manifest.items()
            if k not in ("digest", "signature")}
    if manifest.get("digest") != _digest(body):
        raise FederationError("广告清单摘要不匹配（被篡改）")
    signature_verified = False
    if identity is not None:
        if identity.instance_id != manifest["instance_id"]:
            raise FederationError("签名核验身份与清单实例不一致")
        if not identity.verify(body, manifest.get("signature")):
            raise FederationError("广告清单签名不匹配")
        signature_verified = True
    return {"ok": True, "instance_id": manifest["instance_id"],
            "capabilities": sorted(set(caps)),
            "signature_verified": signature_verified,
            "trust": "untrusted",
            "note": "清单完整性通过不等于可信；信任须本地显式分级"}


# ------------------------------------------------------------ 信任分级
@dataclass
class TrustRegistry:
    """本地信任分级表：默认 untrusted，显式登记才升级。"""

    levels: dict[str, str] = field(default_factory=dict)

    def level_of(self, instance_id: str) -> str:
        _check_instance_id(instance_id)
        return self.levels.get(instance_id, "untrusted")

    def set_level(self, instance_id: str, level: str) -> None:
        _check_instance_id(instance_id)
        if level not in TRUST_LEVELS or level == "self":
            raise FederationError(
                "外部实例信任只能设 untrusted/known/trusted")
        if level == "untrusted":
            self.levels.pop(instance_id, None)
        else:
            self.levels[instance_id] = level

    def allowed_capabilities(self, instance_id: str) -> frozenset[str]:
        return _TRUST_CAPABILITIES[self.level_of(instance_id)]

    def to_dict(self) -> dict:
        return {"default": "untrusted", "levels": dict(self.levels)}


# ------------------------------------------------------------ 委托协议
def build_delegation_envelope(
        identity: InstanceIdentity, *, to_instance: str, task: str,
        acceptance_criteria: Any, capability: str,
        budget_usd: float = 0.0, ttl_seconds: int = 3600,
        now: datetime | None = None, nonce: str | None = None) -> dict:
    """构造委托信封（本地签名，不发送）。"""
    _check_instance_id(to_instance, "to_instance")
    task_text = _check_text(task, "task")
    criteria = _validate_criteria(acceptance_criteria)
    _validate_capabilities([capability])
    if not isinstance(budget_usd, (int, float)) \
            or isinstance(budget_usd, bool) \
            or not 0 <= float(budget_usd) <= MAX_BUDGET_USD:
        raise FederationError(f"委托预算须在 0..{MAX_BUDGET_USD} USD")
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) \
            or not 60 <= ttl_seconds <= MAX_DELEGATION_TTL_SECONDS:
        raise FederationError("委托有效期须在 60 秒到 7 天之间")
    moment = now or _now()
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "delegation_envelope",
        "delegation_id": "dlg-" + secrets.token_hex(8),
        "from_instance": identity.instance_id,
        "to_instance": to_instance,
        "task": task_text,
        "acceptance_criteria": criteria,
        "capability": capability,
        "budget_usd": float(budget_usd),
        "nonce": nonce or secrets.token_hex(8),
        "issued_at": _iso(moment),
        "expires_at": _iso(moment + timedelta(seconds=ttl_seconds)),
    }
    return {**body, "digest": _digest(body),
            "signature": identity.sign(body)}


def _validate_criteria(criteria: Any) -> list[str]:
    if not isinstance(criteria, (list, tuple)) or not criteria:
        raise FederationError("委托必须带验收标准（非空列表）")
    if len(criteria) > MAX_CRITERIA:
        raise FederationError("验收标准数量超限")
    return [_check_text(item, "acceptance_criteria")
            for item in criteria]


def evaluate_delegation(envelope: Any, *, local_instance_id: str,
                        trust: TrustRegistry,
                        now: datetime | None = None) -> dict:
    """受理判定：结构/过期/收件人/信任/能力，默认拒绝外部委托。

    返回 decision: rejected / needs_confirmation / acceptable。
    acceptable 也只是「可进入本地安全门」，不构成执行授权。
    """
    _check_instance_id(local_instance_id, "local_instance_id")
    if not isinstance(envelope, dict) \
            or envelope.get("kind") != "delegation_envelope":
        raise FederationError("委托信封格式不合法")
    if envelope.get("schema_version") != SCHEMA_VERSION:
        raise FederationError("委托信封 schema_version 不支持")
    from_instance = _check_instance_id(envelope.get("from_instance"),
                                       "from_instance")
    to_instance = _check_instance_id(envelope.get("to_instance"),
                                     "to_instance")
    _check_text(envelope.get("task"), "task")
    _validate_criteria(envelope.get("acceptance_criteria"))
    capability = envelope.get("capability")
    _validate_capabilities([capability])
    budget = envelope.get("budget_usd")
    if not isinstance(budget, (int, float)) \
            or isinstance(budget, bool) \
            or not 0 <= float(budget) <= MAX_BUDGET_USD:
        raise FederationError("委托预算不合法")
    body = {k: v for k, v in envelope.items()
            if k not in ("digest", "signature")}
    if envelope.get("digest") != _digest(body):
        raise FederationError("委托信封摘要不匹配（被篡改）")
    moment = now or _now()
    level = trust.level_of(from_instance)
    base = {"delegation_id": envelope.get("delegation_id"),
            "from_instance": from_instance, "capability": capability,
            "trust_level": level}
    if to_instance != local_instance_id:
        return {**base, "decision": "rejected",
                "reason": "委托收件人不是本实例"}
    if from_instance == local_instance_id:
        return {**base, "decision": "rejected",
                "reason": "外部信封冒充本实例身份"}
    if _parse_iso(envelope.get("expires_at"), "expires_at") <= moment:
        return {**base, "decision": "rejected", "reason": "委托已过期"}
    if level == "untrusted":
        return {**base, "decision": "rejected",
                "reason": "外部实例默认不信任，委托拒绝"
                          "（须本地显式升级信任分级）"}
    if capability not in trust.allowed_capabilities(from_instance):
        return {**base, "decision": "rejected",
                "reason": f"信任级别 {level} 不允许能力 {capability}"}
    if level == "known":
        return {**base, "decision": "needs_confirmation",
                "reason": "known 实例委托须本地人工确认后才进入安全门"}
    return {**base, "decision": "acceptable",
            "reason": "可进入本地安全门（仍须票据/审计/审批，"
                      "委托本身不构成授权）"}


def build_acceptance_receipt(
        identity: InstanceIdentity, envelope: dict, *, status: str,
        result_summary: str = "", audit_verdict: str = "",
        now: datetime | None = None) -> dict:
    """验收回执：绑定委托 ID 与结果摘要哈希，本地签名。"""
    if status not in ("accepted", "rejected", "completed", "failed"):
        raise FederationError("回执 status 不合法")
    if not isinstance(envelope, dict) \
            or envelope.get("kind") != "delegation_envelope":
        raise FederationError("回执必须绑定委托信封")
    delegation_id = envelope.get("delegation_id")
    if not isinstance(delegation_id, str) or not delegation_id:
        raise FederationError("委托信封缺 delegation_id")
    if status == "completed" and audit_verdict != "PASS":
        raise FederationError("completed 回执必须带审计 PASS")
    summary = _check_text(result_summary, "result_summary",
                          required=False)
    moment = now or _now()
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "acceptance_receipt",
        "delegation_id": delegation_id,
        "envelope_digest": envelope.get("digest"),
        "from_instance": identity.instance_id,
        "to_instance": envelope.get("from_instance"),
        "status": status,
        "result_summary": summary,
        "result_sha256": hashlib.sha256(
            summary.encode("utf-8")).hexdigest(),
        "audit_verdict": audit_verdict,
        "issued_at": _iso(moment),
    }
    return {**body, "digest": _digest(body),
            "signature": identity.sign(body)}


def verify_receipt(receipt: Any, envelope: dict, *,
                   identity: InstanceIdentity | None = None) -> dict:
    if not isinstance(receipt, dict) \
            or receipt.get("kind") != "acceptance_receipt":
        raise FederationError("验收回执格式不合法")
    if receipt.get("delegation_id") != envelope.get("delegation_id"):
        raise FederationError("回执与委托 ID 不匹配")
    if receipt.get("envelope_digest") != envelope.get("digest"):
        raise FederationError("回执绑定的信封摘要不匹配")
    summary = receipt.get("result_summary", "")
    if not isinstance(summary, str) or receipt.get("result_sha256") != \
            hashlib.sha256(summary.encode("utf-8")).hexdigest():
        raise FederationError("回执结果摘要哈希不匹配")
    body = {k: v for k, v in receipt.items()
            if k not in ("digest", "signature")}
    if receipt.get("digest") != _digest(body):
        raise FederationError("回执摘要不匹配（被篡改）")
    signature_verified = False
    if identity is not None:
        if not identity.verify(body, receipt.get("signature")):
            raise FederationError("回执签名不匹配")
        signature_verified = True
    return {"ok": True, "status": receipt.get("status"),
            "signature_verified": signature_verified}


# ------------------------------------------------------------ 记忆共享
@dataclass
class MemorySharePolicy:
    """跨实例记忆共享策略：默认不共享，显式白名单才放行。

    whitelist 条目：{instance_id, namespace, categories(可选),
    expires_at(可选)}。角色私有命名空间（非 shared）须条目精确
    命中才共享；含疑似密钥的条目永远剔除。
    """

    whitelist: list[dict] = field(default_factory=list)

    def allow(self, instance_id: str, namespace: str,
              categories: Any = None,
              expires_at: str | None = None) -> None:
        _check_instance_id(instance_id)
        ns = _check_text(namespace, "namespace")
        if len(ns) > 64:
            raise FederationError("namespace 超过 64 字上限")
        cats = None
        if categories is not None:
            if not isinstance(categories, (list, tuple)) or not categories:
                raise FederationError("categories 必须是非空列表")
            cats = [_check_text(c, "categories") for c in categories]
        if expires_at is not None:
            _parse_iso(expires_at, "expires_at")
        entry = {"instance_id": instance_id, "namespace": ns,
                 "categories": cats, "expires_at": expires_at}
        if entry not in self.whitelist:
            self.whitelist.append(entry)

    def _match(self, instance_id: str, namespace: str,
               moment: datetime) -> dict | None:
        for entry in self.whitelist:
            if entry["instance_id"] != instance_id:
                continue
            if entry["namespace"] != namespace:
                continue
            if entry.get("expires_at") and _parse_iso(
                    entry["expires_at"], "expires_at") <= moment:
                continue
            return entry
        return None

    def evaluate(self, instance_id: str, namespace: str,
                 *, now: datetime | None = None) -> dict:
        _check_instance_id(instance_id)
        entry = self._match(instance_id, namespace, now or _now())
        if entry is None:
            return {"allowed": False,
                    "reason": "默认不共享：白名单无此实例+命名空间"}
        return {"allowed": True, "reason": "命中显式白名单",
                "categories": entry.get("categories")}

    def export_package(self, identity: InstanceIdentity, *,
                       to_instance: str, namespace: str,
                       items: Any,
                       now: datetime | None = None) -> dict:
        """按策略导出记忆包；未命中白名单整包拒绝（零条目）。"""
        moment = now or _now()
        verdict = self.evaluate(to_instance, namespace, now=moment)
        if not verdict["allowed"]:
            return {"kind": "memory_share_package", "allowed": False,
                    "reason": verdict["reason"], "items": [],
                    "to_instance": to_instance, "namespace": namespace}
        if not isinstance(items, (list, tuple)):
            raise FederationError("items 必须是列表")
        if len(items) > MAX_SHARE_ITEMS:
            raise FederationError("共享条目数量超限")
        allowed_cats = verdict.get("categories")
        kept, dropped = [], 0
        for item in items:
            if not isinstance(item, dict):
                raise FederationError("共享条目必须是对象")
            text = _check_text(item.get("text", ""), "text",
                               required=False)
            category = item.get("category", "")
            if allowed_cats is not None and category not in allowed_cats:
                dropped += 1
                continue
            if _SECRET_LIKE_RE.search(text):
                dropped += 1
                continue
            kept.append({"text": text, "category": category,
                         "namespace": namespace})
        body = {
            "schema_version": SCHEMA_VERSION,
            "kind": "memory_share_package",
            "allowed": True,
            "from_instance": identity.instance_id,
            "to_instance": to_instance,
            "namespace": namespace,
            "items": kept,
            "dropped": dropped,
            "issued_at": _iso(moment),
        }
        return {**body, "digest": _digest(body),
                "signature": identity.sign(body)}


def federation_status(identity: InstanceIdentity | None = None,
                      trust: TrustRegistry | None = None,
                      policy: MemorySharePolicy | None = None) -> dict:
    return {
        "enabled": False,
        "network_service": "not_started",
        "instance_id": identity.instance_id if identity else None,
        "platform_version": __version__,
        "delegable_capabilities": sorted(DELEGABLE_CAPABILITIES),
        "never_delegable": sorted(NEVER_DELEGABLE),
        "trust_default": "untrusted",
        "trust_levels": (trust or TrustRegistry()).to_dict()["levels"],
        "memory_sharing_default": "deny",
        "memory_whitelist_entries": len(
            (policy or MemorySharePolicy()).whitelist),
        "note": "离线骨架：不联网、不监听；外部实例默认不信任，"
                "记忆默认不共享，委托永不构成授权",
    }
