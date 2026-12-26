"""Ollama 本地大模型接入（v0.3，零成本路线，默认禁用）。

本地模型是零成本路线：模型跑在 Cameron 自己的电脑上，不产生 API
费用、不出本机。本模块补齐此前 model_routing 里 ollama_local 的
真实传输层，但安全口径不降低：

- **仅回环**：端点硬校验为 ``http://127.0.0.1:11434/v1``，拒绝
  localhost/::1/0.0.0.0/局域网/公网/其他端口/带凭据 URL。真实传输
  禁用环境代理（ProxyHandler 空表）且拒绝重定向，回环请求不会被
  代理或 3xx 带出本机。
- **默认禁用**：``transport_enabled=False`` 时 generate/probe 一律
  不连接（连回环也不连），直接抛 ProviderNotEnabledError 或返回
  降级状态；只有显式构造 ``transport_enabled=True`` 才连本地
  Ollama。配置层 transport 硬禁用口径不变（config 改 true 仍被
  model_routing 拒绝），启用是代码/CLI 显式动作。
- **有界**：超时、输入字符、输出 token/字符、响应字节全部有上限；
  响应结构严格校验，畸形响应 fail-closed 不崩溃、不回显原文。
- **优雅降级**：无 Ollama/未启用/模型未拉取/调用失败时，规划器
  自动回退确定性 MockPlanner，状态报告如实标注降级原因。
- **模型输出永不构成授权**：本地模型只建议计划步骤/验收文本，
  结构校验（PLAN_SCHEMA + 长度/数量上限）通过后也只标注到既有
  DAG 节点；执行工具、能力、票据、审计、审批门全部由平台固定，
  模型无权增删节点、换工具或放宽边界。

测试注入 Mock transport，绝不发真实请求（回环也不发）。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .agent_core import (
    ROLE_GENERAL_MANAGER, MemoryRecord, MockPlanner, NodeSpec)
from .model_provider import ModelResponse
from .openai_compatible_provider import (
    MAX_OUTPUT_CHARS, MAX_RESPONSE_BYTES, MAX_USAGE_TOKENS, PreparedRequest,
    ProviderCallError, ProviderNotEnabledError, Transport)
from .prompt_engineering import (
    PLAN_SCHEMA, OutputValidationError, call_with_repair, system_prompt)

OLLAMA_HOST = "127.0.0.1"
OLLAMA_PORT = 11434
OLLAMA_BASE_URL = f"http://{OLLAMA_HOST}:{OLLAMA_PORT}/v1"
DEFAULT_OLLAMA_MODEL = "llama3.1"
_MAX_MODELS_LISTED = 256


def validate_ollama_base_url(value: str) -> str:
    """硬校验回环端点：只允许 http://127.0.0.1:11434/v1。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("ollama base_url must be a non-empty string")
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.query \
            or parsed.fragment:
        raise ValueError("ollama base_url must not carry credentials/query")
    if parsed.scheme != "http" or parsed.hostname != OLLAMA_HOST \
            or parsed.port != OLLAMA_PORT \
            or parsed.path not in ("/v1", "/v1/"):
        raise ValueError(
            f"ollama base_url must be exactly {OLLAMA_BASE_URL} "
            "(loopback only; LAN/public/other ports refused)")
    return OLLAMA_BASE_URL


@dataclass(frozen=True)
class OllamaConfig:
    base_url: str = OLLAMA_BASE_URL
    model: str = DEFAULT_OLLAMA_MODEL
    transport_enabled: bool = False
    timeout_seconds: float = 120.0
    max_input_chars: int = 32_000
    max_output_tokens: int = 1_024
    max_output_chars: int = 32_000

    def __post_init__(self) -> None:
        validate_ollama_base_url(self.base_url)
        if not isinstance(self.model, str) or not self.model.strip() \
                or len(self.model) > 128 \
                or any(ord(ch) < 32 or ord(ch) == 127
                       for ch in self.model):
            raise ValueError("model must be a non-empty bounded string")
        if type(self.transport_enabled) is not bool:
            raise ValueError("transport_enabled must be bool")
        if isinstance(self.timeout_seconds, bool) \
                or not isinstance(self.timeout_seconds, (int, float)) \
                or not math.isfinite(self.timeout_seconds) \
                or not 0 < self.timeout_seconds <= 600:
            raise ValueError("timeout_seconds must be between 0 and 600")
        if type(self.max_input_chars) is not int \
                or not 1 <= self.max_input_chars <= 200_000:
            raise ValueError("max_input_chars out of range")
        if type(self.max_output_tokens) is not int \
                or not 1 <= self.max_output_tokens <= 32_000:
            raise ValueError("max_output_tokens out of range")
        if type(self.max_output_chars) is not int \
                or not 1 <= self.max_output_chars <= MAX_OUTPUT_CHARS:
            raise ValueError("max_output_chars out of range")

    @classmethod
    def from_profile(cls, profile, *, transport_enabled: bool = False,
                     ) -> "OllamaConfig":
        """从 model_routing 的 ollama_local profile 构造（仍默认禁用）。"""
        if getattr(profile, "kind", None) != "ollama_local":
            raise ValueError("profile is not an ollama_local provider")
        return cls(
            base_url=profile.base_url, model=profile.model,
            transport_enabled=transport_enabled,
            timeout_seconds=min(float(profile.timeout_seconds), 600.0),
            max_output_tokens=min(profile.max_output_tokens, 32_000))


def _loopback_transport(method, url, headers, body_json, timeout):
    """真实回环传输：禁代理、拒重定向、有界读。仅显式启用时使用。"""
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None  # 3xx 直接以 HTTPError 呈现，绝不跟随出回环

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect)
    data = body_json.encode("utf-8") if body_json else None
    request = urllib.request.Request(
        url, data=data, method=method, headers=dict(headers))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ProviderCallError("ollama response too large")
            return response.status, raw.decode("utf-8", "replace")
    except ProviderCallError:
        raise
    except Exception as exc:
        status = getattr(exc, "code", None)
        if isinstance(status, int):
            return status, ""
        raise ProviderCallError(
            f"ollama transport failure: {type(exc).__name__}") from None


@dataclass(frozen=True)
class OllamaProbe:
    """能力探测结果；未启用时 reachable=None（根本没连）。"""
    transport_enabled: bool
    reachable: bool | None
    model: str
    model_available: bool | None
    models: tuple[str, ...] = ()
    degraded_to_mock: bool = True
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "provider": "ollama_local",
            "endpoint": OLLAMA_BASE_URL,
            "model": self.model,
            "transport_enabled": self.transport_enabled,
            "reachable": self.reachable,
            "model_available": self.model_available,
            "models": list(self.models),
            "degraded_to_mock": self.degraded_to_mock,
            "reason": self.reason,
            "cost": "local, zero API cost",
        }


@dataclass
class OllamaLocalProvider:
    config: OllamaConfig = field(default_factory=OllamaConfig)
    transport: Transport | None = field(default=None, repr=False)

    @property
    def transport_enabled(self) -> bool:
        return self.config.transport_enabled

    def prepare(self, prompt: str, *,
                system_prompt_text: str = "") -> PreparedRequest:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must not be empty")
        if not isinstance(system_prompt_text, str):
            raise ValueError("system_prompt must be a string")
        if len(prompt) + len(system_prompt_text) \
                > self.config.max_input_chars:
            raise ValueError("Input exceeds configured character limit")
        messages = []
        if system_prompt_text:
            messages.append(
                {"role": "system", "content": system_prompt_text})
        messages.append({"role": "user", "content": prompt})
        body = {
            "model": self.config.model,
            "messages": messages,
            "max_tokens": self.config.max_output_tokens,
            "stream": False,
        }
        return PreparedRequest(
            method="POST",
            url=OLLAMA_BASE_URL + "/chat/completions",
            body_json=json.dumps(
                body, ensure_ascii=False, separators=(",", ":")),
            timeout_seconds=self.config.timeout_seconds)

    def _call(self, method: str, url: str, body_json: str,
              timeout: float) -> tuple[int, str]:
        transport = self.transport or _loopback_transport
        try:
            status, body_text = transport(
                method, url, {"Content-Type": "application/json"},
                body_json, timeout)
        except ProviderCallError:
            raise
        except Exception as exc:
            raise ProviderCallError(
                f"ollama transport failure: {type(exc).__name__}"
            ) from None
        if type(status) is not int or not isinstance(body_text, str):
            raise ProviderCallError("ollama transport returned invalid result")
        if len(body_text) > MAX_RESPONSE_BYTES:
            raise ProviderCallError("ollama response too large")
        return status, body_text

    def generate(self, prompt: str, *,
                 system_prompt: str = "") -> ModelResponse:
        plan = self.prepare(prompt, system_prompt_text=system_prompt)
        if not self.config.transport_enabled:
            raise ProviderNotEnabledError(
                "ollama transport_enabled is False; nothing was sent "
                "(loopback not contacted). Enable explicitly to use "
                "the local model.")
        status, body_text = self._call(
            plan.method, plan.url, plan.body_json, plan.timeout_seconds)
        if status != 200:
            raise ProviderCallError(f"ollama returned HTTP {status}")
        return self._parse_chat(body_text)

    def _parse_chat(self, body_text: str) -> ModelResponse:
        try:
            payload = json.loads(body_text)
        except (TypeError, ValueError, RecursionError):
            raise ProviderCallError(
                "ollama returned non-JSON body") from None
        if not isinstance(payload, dict):
            raise ProviderCallError("ollama returned unexpected payload")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices \
                or not isinstance(choices[0], dict):
            raise ProviderCallError("ollama returned no choices")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ProviderCallError("ollama returned invalid message")
        text = message.get("content")
        if not isinstance(text, str) or not text.strip():
            raise ProviderCallError("ollama returned no output text")
        text = text[:self.config.max_output_chars]
        usage_raw = payload.get("usage") or {}
        if not isinstance(usage_raw, dict):
            raise ProviderCallError("ollama returned invalid usage")
        usage = {}
        for out_name, in_name in (("input_tokens", "prompt_tokens"),
                                  ("output_tokens", "completion_tokens")):
            value = usage_raw.get(in_name, 0)
            if value is None:
                value = 0
            if type(value) is not int \
                    or not 0 <= value <= MAX_USAGE_TOKENS:
                raise ProviderCallError(
                    "ollama returned invalid usage counts")
            usage[out_name] = value
        model = payload.get("model") or self.config.model
        if not isinstance(model, str) or not model.strip() \
                or len(model) > 128:
            raise ProviderCallError("ollama returned invalid model")
        return ModelResponse(
            text=text, provider="ollama_local", model=model, usage=usage)

    def probe(self, *, timeout_seconds: float = 5.0) -> OllamaProbe:
        """能力探测：未启用不连接；启用才 GET 回环 /models。"""
        if isinstance(timeout_seconds, bool) \
                or not isinstance(timeout_seconds, (int, float)) \
                or not math.isfinite(timeout_seconds) \
                or not 0 < timeout_seconds <= 60:
            raise ValueError("probe timeout must be between 0 and 60")
        if not self.config.transport_enabled:
            return OllamaProbe(
                transport_enabled=False, reachable=None,
                model=self.config.model, model_available=None,
                degraded_to_mock=True,
                reason="transport disabled (default); loopback not "
                       "contacted, planning degrades to Mock")
        try:
            status, body_text = self._call(
                "GET", OLLAMA_BASE_URL + "/models", "",
                float(timeout_seconds))
        except ProviderCallError as exc:
            return OllamaProbe(
                transport_enabled=True, reachable=False,
                model=self.config.model, model_available=None,
                degraded_to_mock=True,
                reason=f"ollama unreachable ({exc}); "
                       "planning degrades to Mock")
        if status != 200:
            return OllamaProbe(
                transport_enabled=True, reachable=False,
                model=self.config.model, model_available=None,
                degraded_to_mock=True,
                reason=f"ollama probe HTTP {status}; "
                       "planning degrades to Mock")
        try:
            payload = json.loads(body_text)
            data = payload.get("data") if isinstance(payload, dict) \
                else None
            if not isinstance(data, list):
                raise ValueError("bad models payload")
            models = tuple(
                str(item["id"])[:128] for item in data[:_MAX_MODELS_LISTED]
                if isinstance(item, dict)
                and isinstance(item.get("id"), str) and item["id"].strip())
        except (TypeError, ValueError, RecursionError):
            return OllamaProbe(
                transport_enabled=True, reachable=True,
                model=self.config.model, model_available=None,
                degraded_to_mock=True,
                reason="ollama models list unparsable; "
                       "planning degrades to Mock")
        wanted = self.config.model
        available = any(
            name == wanted or name == f"{wanted}:latest"
            or name.startswith(f"{wanted}:") for name in models)
        return OllamaProbe(
            transport_enabled=True, reachable=True, model=wanted,
            model_available=available, models=models,
            degraded_to_mock=not available,
            reason=("" if available else
                    f"model {wanted!r} not pulled locally; "
                    "planning degrades to Mock"))

    def status(self) -> dict:
        return {
            "provider": "ollama_local",
            "endpoint": OLLAMA_BASE_URL,
            "model": self.config.model,
            "transport_enabled": self.config.transport_enabled,
            "timeout_seconds": self.config.timeout_seconds,
            "max_output_tokens": self.config.max_output_tokens,
            "cost": "local, zero API cost",
            "note": "disabled by default; explicit enable contacts "
                    "127.0.0.1:11434 only",
        }


def ollama_status_report(*, transport_enabled: bool = False,
                         model: str = DEFAULT_OLLAMA_MODEL,
                         transport: Transport | None = None,
                         probe_timeout_seconds: float = 5.0) -> dict:
    """状态报告：默认只报禁用/降级，显式启用才探测回环。"""
    provider = OllamaLocalProvider(
        config=OllamaConfig(model=model,
                            transport_enabled=transport_enabled),
        transport=transport)
    report = provider.status()
    report["probe"] = provider.probe(
        timeout_seconds=probe_timeout_seconds).to_dict()
    return report


# ------------------------------------------------------------ 本地规划器
_MAX_PLAN_STEPS = 8
_MAX_PLAN_TEXT = 200


def _bounded_plan_list(value: Any, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_PLAN_STEPS:
        raise OutputValidationError(
            [f"{name} must be a list of 1..{_MAX_PLAN_STEPS} items"])
    items = []
    for item in value:
        if not isinstance(item, str) or not item.strip() \
                or len(item) > _MAX_PLAN_TEXT:
            raise OutputValidationError(
                [f"{name} items must be non-empty strings "
                 f"<= {_MAX_PLAN_TEXT} chars"])
        items.append(item.strip())
    return tuple(items)


class LocalModelPlanner:
    """规划器可选接入本地模型；失败/未启用优雅降级 MockPlanner。

    与 MockPlanner 同签名，可直接注入 CompositeAgentService。模型
    只建议步骤与验收文本：DAG 结构、执行工具、能力与审计节点由
    平台固定，模型输出经 PLAN_SCHEMA + 数量/长度上限校验后仅作
    标注，永不构成授权、永不换工具。
    """

    def __init__(self, provider: OllamaLocalProvider | None = None, *,
                 fallback: MockPlanner | None = None,
                 max_repair_retries: int = 1):
        if type(max_repair_retries) is not int \
                or not 0 <= max_repair_retries <= 3:
            raise ValueError("max_repair_retries must be within [0, 3]")
        self.provider = provider or OllamaLocalProvider()
        self.fallback = fallback or MockPlanner()
        self.max_repair_retries = max_repair_retries
        self.last_source = "mock_fallback"
        self.last_reason = "not run yet"
        self.last_plan: dict | None = None

    def _mock(self, reason: str, **kwargs) -> tuple[NodeSpec, ...]:
        self.last_source = "mock_fallback"
        self.last_reason = reason
        self.last_plan = None
        return self.fallback.decompose(**kwargs)

    def decompose(self, *, goal: str, tool_id: str,
                  arguments: dict[str, Any],
                  executor_agent: str = "engineering",
                  recalled: list[MemoryRecord] | None = None,
                  adjustment: Any = None) -> tuple[NodeSpec, ...]:
        kwargs = dict(goal=goal, tool_id=tool_id, arguments=arguments,
                      executor_agent=executor_agent, recalled=recalled,
                      adjustment=adjustment)
        if not self.provider.transport_enabled:
            return self._mock(
                "ollama transport disabled (default); Mock planner", **kwargs)
        prompt = (
            f"目标：{goal}\n"
            f"平台已固定执行工具：{tool_id}（只读，你无权更换或新增工具、"
            "无权授权任何写操作）。请只建议执行步骤与验收标准。")
        try:
            result = call_with_repair(
                lambda text: self.provider.generate(
                    text,
                    system_prompt=system_prompt(ROLE_GENERAL_MANAGER)).text,
                prompt, PLAN_SCHEMA,
                max_retries=self.max_repair_retries)
            plan = result.value
            steps = _bounded_plan_list(plan.get("steps"), "steps")
            acceptance = _bounded_plan_list(
                plan.get("acceptance_criteria"), "acceptance_criteria")
            plan_goal = plan.get("goal")
            if not isinstance(plan_goal, str) \
                    or len(plan_goal) > 500:
                raise OutputValidationError(["goal too long"])
        except Exception as exc:  # 降级不拖垮任务；只记类型不回显原文
            return self._mock(
                f"local model planning unavailable "
                f"({type(exc).__name__}); Mock planner", **kwargs)
        # DAG 结构与 Mock 一致（含复盘 extra_verify 只收紧），模型
        # 建议仅标注到执行节点验收与汇总标题。
        nodes = list(self.fallback.decompose(**kwargs))
        annotated: list[NodeSpec] = []
        for node in nodes:
            if node.node_id == "execute":
                node = NodeSpec(
                    node_id=node.node_id, title=node.title,
                    agent_id=node.agent_id, capability=node.capability,
                    depends_on=node.depends_on, tool_id=node.tool_id,
                    arguments=dict(node.arguments),
                    acceptance=node.acceptance + acceptance,
                    max_retries=node.max_retries,
                    on_failure=node.on_failure)
            elif node.node_id == "summarize":
                node = NodeSpec(
                    node_id=node.node_id,
                    title=f"{node.title}（本地模型建议 {len(steps)} 步："
                          + "；".join(steps)[:_MAX_PLAN_TEXT] + "）",
                    agent_id=node.agent_id, capability=node.capability,
                    depends_on=node.depends_on, tool_id=node.tool_id,
                    arguments=dict(node.arguments),
                    acceptance=node.acceptance,
                    max_retries=node.max_retries,
                    on_failure=node.on_failure)
            annotated.append(node)
        self.last_source = "ollama_local"
        self.last_reason = "local model plan validated and annotated"
        self.last_plan = {
            "goal": plan_goal, "steps": list(steps),
            "acceptance_criteria": list(acceptance),
            "model": self.provider.config.model,
            "note": "model output is advisory only, never authorization",
        }
        return tuple(annotated)


def build_local_planner(*, transport_enabled: bool = False,
                        model: str = DEFAULT_OLLAMA_MODEL,
                        transport: Transport | None = None,
                        ) -> LocalModelPlanner:
    """构造本地模型规划器；默认禁用 = 纯 Mock 降级，不连接回环。"""
    return LocalModelPlanner(OllamaLocalProvider(
        config=OllamaConfig(model=model,
                            transport_enabled=transport_enabled),
        transport=transport))
