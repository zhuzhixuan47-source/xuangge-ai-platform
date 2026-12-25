"""模型路由与成本预估（真实模型接入准备，零成本、离线）。

多 provider 配置（Meta / OpenAI / 本地 Ollama 兼容端点）、按任务类型
路由、故障切换（Mock 验证）、调用前 token 估算与预算检查。

安全边界（不降低既有门槛）：
- transport 在配置层硬禁用：``config/model_providers.json`` 里任何
  ``transport_enabled: true`` 都会被加载器拒绝（fail-closed）。开启真实
  传输需要 Cameron 单独批准并改代码，本模块不发任何网络请求。
- API key 只引用环境变量名，绝不读值、绝不落盘；状态输出仅报存在性。
- 远程端点只允许既有 allowlist（api.meta.ai / api.openai.com）；
  本地 Ollama 只允许 127.0.0.1 回环 http，拒绝局域网/公网地址。
- 价格未配置（null）的付费 provider 成本检查直接拒绝，不猜价。
- 模型输出永不构成授权；路由/切换只决定"问谁"，不放宽任何能力边界。
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urlsplit

from .cost_guard import CostBudgetExceeded
from .model_provider import ModelResponse
from .openai_compatible_provider import (
    ALLOWED_BASE_URLS, ProviderCallError, ProviderNotEnabledError)

TASK_TYPES = frozenset({
    "planning", "review", "code", "summary", "chat", "default"})
PROVIDER_KINDS = frozenset({"openai_compatible", "ollama_local"})
CAPABILITIES = frozenset({
    "chat", "planning", "review", "summary", "code", "local"})
_PROVIDER_ID = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
_MAX_CONFIG_BYTES = 64 * 1024
# 保守 token 估算：CJK 每字约 1 token，其余约 3 字符 1 token（宁高勿低，
# 预算检查按高估走，避免低估超支）。
_CJK = re.compile(r"[一-鿿぀-ヿ가-힯]")


class ModelConfigError(ValueError):
    """模型配置不合法；fail-closed，拒绝加载。"""


class NoRouteError(RuntimeError):
    """没有可用 provider 满足任务类型/能力要求。"""


class UnknownPriceError(CostBudgetExceeded):
    """付费 provider 价格未配置，成本未知，拒绝调用。"""


def _decimal(value, name: str, *, allow_none: bool = False) -> Decimal | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ModelConfigError(f"{name} must be a number or numeric string")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ModelConfigError(f"{name} is not a valid decimal") from None
    if not result.is_finite() or result < 0:
        raise ModelConfigError(f"{name} must be finite and non-negative")
    return result


def _bounded_int(value, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ModelConfigError(f"{name} must be an integer in [{low}, {high}]")
    return value


def validate_provider_base_url(kind: str, value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ModelConfigError("base_url must be a non-empty string")
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ModelConfigError("base_url must not carry credentials/query")
    if kind == "openai_compatible":
        if value not in ALLOWED_BASE_URLS:
            raise ModelConfigError(
                "remote base_url must be allowlisted: "
                + ", ".join(sorted(ALLOWED_BASE_URLS)))
    elif kind == "ollama_local":
        # 本地模型只允许回环，绝不指向局域网/公网。
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" \
                or parsed.path not in ("/v1", "/v1/"):
            raise ModelConfigError(
                "ollama_local base_url must be http://127.0.0.1:<port>/v1")
        if parsed.port is None or not 1 <= parsed.port <= 65535:
            raise ModelConfigError("ollama_local base_url needs a valid port")
    else:
        raise ModelConfigError(f"unknown provider kind: {kind!r}")
    return value.rstrip("/")


@dataclass(frozen=True)
class ProviderProfile:
    provider_id: str
    kind: str
    base_url: str
    model: str
    api_key_env: str | None
    enabled: bool
    capabilities: tuple[str, ...]
    input_usd_per_million: Decimal | None
    output_usd_per_million: Decimal | None
    max_input_tokens: int
    max_output_tokens: int
    timeout_seconds: float

    @property
    def is_local(self) -> bool:
        return self.kind == "ollama_local"

    @property
    def price_known(self) -> bool:
        return self.input_usd_per_million is not None \
            and self.output_usd_per_million is not None

    def key_env_present(self, environ: Mapping[str, str] | None = None) -> bool:
        if self.api_key_env is None:
            return False
        env = os.environ if environ is None else environ
        return bool(env.get(self.api_key_env))

    def to_status(self, environ: Mapping[str, str] | None = None) -> dict:
        return {
            "id": self.provider_id, "kind": self.kind,
            "base_url": self.base_url, "model": self.model,
            "enabled": self.enabled, "local": self.is_local,
            "capabilities": list(self.capabilities),
            "api_key_env": self.api_key_env,
            "api_key_env_present": self.key_env_present(environ),
            "price_known": self.price_known,
            "input_usd_per_million": (
                str(self.input_usd_per_million)
                if self.input_usd_per_million is not None else None),
            "output_usd_per_million": (
                str(self.output_usd_per_million)
                if self.output_usd_per_million is not None else None),
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "transport_enabled": False,
        }


@dataclass(frozen=True)
class ModelBudgets:
    per_request_usd: Decimal
    daily_usd: Decimal
    monthly_usd: Decimal


@dataclass(frozen=True)
class ModelRoutingConfig:
    providers: tuple[ProviderProfile, ...]
    task_routes: Mapping[str, tuple[str, ...]]
    budgets: ModelBudgets
    max_attempts: int = 3
    circuit_failure_threshold: int = 3
    circuit_cooldown_seconds: float = 300.0
    # 配置层硬禁用；恒为 False，加载器拒绝 true。
    transport_enabled: bool = False

    def provider(self, provider_id: str) -> ProviderProfile:
        for profile in self.providers:
            if profile.provider_id == provider_id:
                return profile
        raise NoRouteError(f"unknown provider: {provider_id!r}")


def _parse_provider(raw, index: int) -> ProviderProfile:
    if not isinstance(raw, dict):
        raise ModelConfigError(f"providers[{index}] must be an object")
    allowed = {
        "id", "kind", "base_url", "model", "api_key_env", "enabled",
        "capabilities", "input_usd_per_million",
        "output_usd_per_million", "max_input_tokens",
        "max_output_tokens", "timeout_seconds"}
    unknown = set(raw) - allowed
    if unknown:
        raise ModelConfigError(
            f"providers[{index}] unknown fields: {sorted(unknown)}")
    if raw.get("transport_enabled"):
        raise ModelConfigError(
            "transport_enabled must stay false in config; enabling real "
            "transport requires separate approval and a code change")
    provider_id = raw.get("id")
    if not isinstance(provider_id, str) or not _PROVIDER_ID.match(provider_id):
        raise ModelConfigError(f"providers[{index}].id is invalid")
    kind = raw.get("kind")
    if kind not in PROVIDER_KINDS:
        raise ModelConfigError(f"provider {provider_id}: unknown kind")
    model = raw.get("model")
    if not isinstance(model, str) or not model.strip() or len(model) > 128 \
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
        raise ModelConfigError(f"provider {provider_id}: invalid model")
    api_key_env = raw.get("api_key_env")
    if kind == "ollama_local":
        if api_key_env is not None:
            raise ModelConfigError(
                f"provider {provider_id}: local provider takes no API key")
    elif not isinstance(api_key_env, str) or not _ENV_NAME.match(api_key_env):
        raise ModelConfigError(
            f"provider {provider_id}: api_key_env must be an env var NAME")
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        raise ModelConfigError(f"provider {provider_id}: enabled must be bool")
    capabilities = raw.get("capabilities")
    if not isinstance(capabilities, list) or not capabilities \
            or not all(isinstance(c, str) for c in capabilities) \
            or not set(capabilities) <= CAPABILITIES:
        raise ModelConfigError(
            f"provider {provider_id}: capabilities must be a non-empty "
            f"subset of {sorted(CAPABILITIES)}")
    timeout = raw.get("timeout_seconds", 60)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not math.isfinite(timeout) or not 0 < timeout <= 600:
        raise ModelConfigError(
            f"provider {provider_id}: timeout_seconds out of range")
    return ProviderProfile(
        provider_id=provider_id, kind=kind,
        base_url=validate_provider_base_url(kind, raw.get("base_url")),
        model=model, api_key_env=api_key_env, enabled=enabled,
        capabilities=tuple(dict.fromkeys(capabilities)),
        input_usd_per_million=_decimal(
            raw.get("input_usd_per_million"),
            f"provider {provider_id} input price", allow_none=True),
        output_usd_per_million=_decimal(
            raw.get("output_usd_per_million"),
            f"provider {provider_id} output price", allow_none=True),
        max_input_tokens=_bounded_int(
            raw.get("max_input_tokens", 32_000),
            f"provider {provider_id} max_input_tokens", 1, 2_000_000),
        max_output_tokens=_bounded_int(
            raw.get("max_output_tokens", 4_096),
            f"provider {provider_id} max_output_tokens", 1, 128_000),
        timeout_seconds=float(timeout))


def parse_model_config(data) -> ModelRoutingConfig:
    if not isinstance(data, dict):
        raise ModelConfigError("model config must be a JSON object")
    if data.get("transport_enabled"):
        raise ModelConfigError(
            "transport_enabled must stay false in config; enabling real "
            "transport requires separate approval and a code change")
    raw_providers = data.get("providers")
    if not isinstance(raw_providers, list) or not raw_providers \
            or len(raw_providers) > 16:
        raise ModelConfigError("providers must be a list of 1..16 entries")
    providers = tuple(
        _parse_provider(raw, i) for i, raw in enumerate(raw_providers))
    ids = [p.provider_id for p in providers]
    if len(set(ids)) != len(ids):
        raise ModelConfigError("duplicate provider id")
    raw_routes = data.get("task_routes") or {}
    if not isinstance(raw_routes, dict):
        raise ModelConfigError("task_routes must be an object")
    routes: dict[str, tuple[str, ...]] = {}
    for task_type, chain in raw_routes.items():
        if task_type not in TASK_TYPES:
            raise ModelConfigError(f"unknown task type in routes: {task_type!r}")
        if not isinstance(chain, list) or not chain \
                or not all(isinstance(x, str) for x in chain):
            raise ModelConfigError(
                f"route {task_type} must be a non-empty provider list")
        if len(set(chain)) != len(chain):
            raise ModelConfigError(f"route {task_type} has duplicates")
        for provider_id in chain:
            if provider_id not in ids:
                raise ModelConfigError(
                    f"route {task_type} references unknown provider "
                    f"{provider_id!r}")
        routes[task_type] = tuple(chain)
    if "default" not in routes:
        routes["default"] = tuple(ids)
    raw_budgets = data.get("budgets") or {}
    if not isinstance(raw_budgets, dict):
        raise ModelConfigError("budgets must be an object")
    budgets = ModelBudgets(
        per_request_usd=_decimal(
            raw_budgets.get("per_request_usd", "0.50"), "per_request_usd"),
        daily_usd=_decimal(raw_budgets.get("daily_usd", "5.00"), "daily_usd"),
        monthly_usd=_decimal(
            raw_budgets.get("monthly_usd", "50.00"), "monthly_usd"))
    for name, value in (("per_request_usd", budgets.per_request_usd),
                        ("daily_usd", budgets.daily_usd),
                        ("monthly_usd", budgets.monthly_usd)):
        if value <= 0:
            raise ModelConfigError(f"budget {name} must be positive")
    raw_failover = data.get("failover") or {}
    if not isinstance(raw_failover, dict):
        raise ModelConfigError("failover must be an object")
    cooldown = raw_failover.get("circuit_cooldown_seconds", 300)
    if isinstance(cooldown, bool) \
            or not isinstance(cooldown, (int, float)) \
            or not math.isfinite(cooldown) or not 0 <= cooldown <= 86_400:
        raise ModelConfigError("circuit_cooldown_seconds out of range")
    return ModelRoutingConfig(
        providers=providers, task_routes=routes, budgets=budgets,
        max_attempts=_bounded_int(
            raw_failover.get("max_attempts", 3), "max_attempts", 1, 8),
        circuit_failure_threshold=_bounded_int(
            raw_failover.get("circuit_failure_threshold", 3),
            "circuit_failure_threshold", 1, 100),
        circuit_cooldown_seconds=float(cooldown))


def default_config_path(root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None \
        else Path(__file__).resolve().parents[2]
    return base / "config" / "model_providers.json"


def load_model_config(path: str | Path | None = None) -> ModelRoutingConfig:
    """加载模型路由配置；缺失/损坏/越权一律 fail-closed 报错。"""
    config_path = Path(path) if path is not None else default_config_path()
    try:
        raw = config_path.read_bytes()
    except OSError as exc:
        raise ModelConfigError(
            f"model config unreadable: {type(exc).__name__}") from None
    if len(raw) > _MAX_CONFIG_BYTES:
        raise ModelConfigError("model config too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ModelConfigError("model config is not valid JSON") from None
    return parse_model_config(data)


# ------------------------------------------------------------ 成本预估
def estimate_tokens(text: str) -> int:
    """保守 token 估算（无分词器依赖）：CJK 约 1/字，其余约 3 字符/token。"""
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    rest = len(text) - cjk
    return cjk + math.ceil(rest / 3)


@dataclass(frozen=True)
class CostEstimate:
    provider_id: str
    model: str
    input_tokens: int
    max_output_tokens: int
    estimated_usd: Decimal
    price_known: bool

    def to_dict(self) -> dict:
        return {
            "provider": self.provider_id, "model": self.model,
            "input_tokens": self.input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "estimated_usd": str(self.estimated_usd),
            "price_known": self.price_known,
        }


def estimate_cost(profile: ProviderProfile, *, input_tokens: int,
                  max_output_tokens: int) -> CostEstimate:
    if type(input_tokens) is not int or input_tokens < 0:
        raise ValueError("input_tokens must be a non-negative integer")
    if type(max_output_tokens) is not int or max_output_tokens < 1:
        raise ValueError("max_output_tokens must be a positive integer")
    if input_tokens > profile.max_input_tokens:
        raise CostBudgetExceeded(
            f"input {input_tokens} tokens exceeds provider "
            f"{profile.provider_id} limit {profile.max_input_tokens}")
    if max_output_tokens > profile.max_output_tokens:
        raise CostBudgetExceeded(
            f"max_output_tokens {max_output_tokens} exceeds provider "
            f"{profile.provider_id} limit {profile.max_output_tokens}")
    if not profile.price_known:
        raise UnknownPriceError(
            f"provider {profile.provider_id} price not configured; "
            "cost unknown, refusing (fail-closed)")
    cost = (profile.input_usd_per_million * input_tokens
            + profile.output_usd_per_million * max_output_tokens) \
        / Decimal(1_000_000)
    return CostEstimate(
        provider_id=profile.provider_id, model=profile.model,
        input_tokens=input_tokens, max_output_tokens=max_output_tokens,
        estimated_usd=cost, price_known=True)


def check_budget(estimate: CostEstimate, budgets: ModelBudgets, *,
                 spent_today_usd: Decimal = Decimal(0),
                 spent_month_usd: Decimal = Decimal(0)) -> None:
    """调用前预算检查：单次/日/月任一超限即拒绝（不发请求）。"""
    for name, spent in (("spent_today_usd", spent_today_usd),
                        ("spent_month_usd", spent_month_usd)):
        if not isinstance(spent, Decimal) or not spent.is_finite() \
                or spent < 0:
            raise ValueError(f"{name} must be a non-negative Decimal")
    if estimate.estimated_usd > budgets.per_request_usd:
        raise CostBudgetExceeded(
            f"estimated {estimate.estimated_usd} USD exceeds per-request "
            f"budget {budgets.per_request_usd} USD")
    if spent_today_usd + estimate.estimated_usd > budgets.daily_usd:
        raise CostBudgetExceeded(
            f"daily budget {budgets.daily_usd} USD would be exceeded "
            f"(spent {spent_today_usd} + estimated "
            f"{estimate.estimated_usd})")
    if spent_month_usd + estimate.estimated_usd > budgets.monthly_usd:
        raise CostBudgetExceeded(
            f"monthly budget {budgets.monthly_usd} USD would be exceeded "
            f"(spent {spent_month_usd} + estimated "
            f"{estimate.estimated_usd})")


# ------------------------------------------------------------ 路由与切换
@dataclass
class RouteAttempt:
    provider_id: str
    ok: bool
    error: str = ""


@dataclass
class RoutedResult:
    response: ModelResponse
    provider_id: str
    attempts: list[RouteAttempt] = field(default_factory=list)
    estimate: CostEstimate | None = None


# caller(profile, prompt, system_prompt) -> ModelResponse；Mock 注入，
# 真实 caller 未来也必须先过 transport 硬门，本模块不构造网络请求。
ProviderCaller = Callable[[ProviderProfile, str, str], ModelResponse]
_RETRYABLE = (ProviderCallError, ProviderNotEnabledError, TimeoutError,
              ConnectionError)


class ModelRouter:
    """按任务类型选 provider，失败自动切换下一个（熔断冷却）。

    只做选择与切换编排；实际调用由注入的 caller 完成（测试/Mock）。
    默认 caller 直接拒绝：transport 硬禁用，绝不发真实请求。
    """

    def __init__(self, config: ModelRoutingConfig, *,
                 clock: Callable[[], float] = time.monotonic):
        self.config = config
        self._clock = clock
        self._failures: dict[str, int] = {}
        self._circuit_open_until: dict[str, float] = {}

    def route(self, task_type: str = "default", *,
              required_capabilities: tuple[str, ...] = (),
              ) -> list[ProviderProfile]:
        if task_type not in TASK_TYPES:
            task_type = "default"
        required = set(required_capabilities)
        if not required <= CAPABILITIES:
            raise NoRouteError(
                f"unknown required capabilities: "
                f"{sorted(required - CAPABILITIES)}")
        chain = self.config.task_routes.get(
            task_type, self.config.task_routes["default"])
        candidates = []
        for provider_id in chain:
            profile = self.config.provider(provider_id)
            if not profile.enabled:
                continue
            if required and not required <= set(profile.capabilities):
                continue
            candidates.append(profile)
        if not candidates:
            raise NoRouteError(
                f"no enabled provider for task {task_type!r} "
                f"with capabilities {sorted(required)}")
        return candidates

    def _circuit_open(self, provider_id: str) -> bool:
        until = self._circuit_open_until.get(provider_id, 0.0)
        return self._clock() < until

    def _record_failure(self, provider_id: str) -> None:
        count = self._failures.get(provider_id, 0) + 1
        self._failures[provider_id] = count
        if count >= self.config.circuit_failure_threshold:
            self._circuit_open_until[provider_id] = (
                self._clock() + self.config.circuit_cooldown_seconds)
            self._failures[provider_id] = 0

    def _record_success(self, provider_id: str) -> None:
        self._failures.pop(provider_id, None)
        self._circuit_open_until.pop(provider_id, None)

    @staticmethod
    def _refusing_caller(profile, prompt, system_prompt):
        raise ProviderNotEnabledError(
            "transport is hard-disabled; no real model request was sent. "
            "Enabling requires Cameron's separate approval.")

    def call(self, prompt: str, *, task_type: str = "default",
             system_prompt: str = "",
             required_capabilities: tuple[str, ...] = (),
             max_output_tokens: int = 1_024,
             spent_today_usd: Decimal = Decimal(0),
             spent_month_usd: Decimal = Decimal(0),
             callers: Mapping[str, ProviderCaller] | None = None,
             ) -> RoutedResult:
        """预算检查 → 按路由顺序尝试 → 失败切换（Mock 验证路径）。

        每个候选先做成本预估+预算检查：价格未知/超预算的候选跳过并
        记录原因（不构成调用）；全部不可用则抛最后一个错误。
        """
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must not be empty")
        if not isinstance(system_prompt, str):
            raise ValueError("system_prompt must be a string")
        input_tokens = estimate_tokens(system_prompt) \
            + estimate_tokens(prompt) + 16  # 消息结构开销
        candidates = self.route(
            task_type, required_capabilities=required_capabilities)
        attempts: list[RouteAttempt] = []
        last_error: Exception | None = None
        tried = 0
        for profile in candidates:
            if tried >= self.config.max_attempts:
                break
            if self._circuit_open(profile.provider_id):
                attempts.append(RouteAttempt(
                    profile.provider_id, False, "circuit_open"))
                continue
            try:
                estimate = estimate_cost(
                    profile, input_tokens=input_tokens,
                    max_output_tokens=max_output_tokens)
                check_budget(
                    estimate, self.config.budgets,
                    spent_today_usd=spent_today_usd,
                    spent_month_usd=spent_month_usd)
            except CostBudgetExceeded as exc:
                attempts.append(RouteAttempt(
                    profile.provider_id, False, f"budget: {exc}"))
                last_error = exc
                continue
            caller = (callers or {}).get(
                profile.provider_id, self._refusing_caller)
            tried += 1
            try:
                response = caller(profile, prompt, system_prompt)
            except _RETRYABLE as exc:
                self._record_failure(profile.provider_id)
                attempts.append(RouteAttempt(
                    profile.provider_id, False,
                    f"{type(exc).__name__}: {exc}"))
                last_error = exc
                continue
            if not isinstance(response, ModelResponse) \
                    or not isinstance(response.text, str) \
                    or not response.text:
                self._record_failure(profile.provider_id)
                attempts.append(RouteAttempt(
                    profile.provider_id, False, "invalid_response"))
                last_error = ProviderCallError(
                    f"provider {profile.provider_id} returned invalid "
                    "response")
                continue
            self._record_success(profile.provider_id)
            attempts.append(RouteAttempt(profile.provider_id, True))
            return RoutedResult(
                response=response, provider_id=profile.provider_id,
                attempts=attempts, estimate=estimate)
        if last_error is not None:
            raise last_error
        raise NoRouteError(
            f"all providers unavailable for task {task_type!r} "
            f"(attempts: {[a.provider_id for a in attempts]})")

    def status(self, environ: Mapping[str, str] | None = None) -> dict:
        return {
            "transport_enabled": False,
            "providers": [p.to_status(environ)
                          for p in self.config.providers],
            "task_routes": {k: list(v) for k, v
                            in self.config.task_routes.items()},
            "budgets_usd": {
                "per_request": str(self.config.budgets.per_request_usd),
                "daily": str(self.config.budgets.daily_usd),
                "monthly": str(self.config.budgets.monthly_usd),
            },
            "failover": {
                "max_attempts": self.config.max_attempts,
                "circuit_failure_threshold":
                    self.config.circuit_failure_threshold,
                "circuit_cooldown_seconds":
                    self.config.circuit_cooldown_seconds,
            },
        }
