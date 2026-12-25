"""离线 OpenAI Responses API 请求规划器。

本模块只校验配置并构造请求，不读取环境变量/密钥、不创建网络连接。
真实传输必须在单独授权后另行实现。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlsplit


OFFICIAL_BASE_URL = "https://api.openai.com/v1"
OFFICIAL_MODELS = frozenset({
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-6-luna",
})


def validate_official_base_url(value: str) -> str:
    """只接受 OpenAI 官方 HTTPS API 根地址；拒绝代理和地址混淆。"""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Base URL must be a non-empty, whitespace-free string")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid base URL") from exc
    if (
        parsed.scheme != "https"
        or parsed.hostname != "api.openai.com"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("/v1", "/v1/")
    ):
        raise ValueError("Only https://api.openai.com/v1 is allowed")
    return OFFICIAL_BASE_URL


@dataclass(frozen=True)
class OpenAIAdapterConfig:
    model: str = "gpt-6-luna"
    base_url: str = OFFICIAL_BASE_URL
    timeout_seconds: float = 20.0
    max_requests: int = 20
    max_input_chars: int = 12_000
    max_output_tokens: int = 1_024

    def __post_init__(self) -> None:
        validate_official_base_url(self.base_url)
        if self.model not in OFFICIAL_MODELS:
            raise ValueError("Model is not in the local OpenAI allowlist")
        if not 0 < self.timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be between 0 and 120")
        if not 1 <= self.max_requests <= 10_000:
            raise ValueError("max_requests must be between 1 and 10000")
        if not 1 <= self.max_input_chars <= 100_000:
            raise ValueError("max_input_chars must be between 1 and 100000")
        if not 1 <= self.max_output_tokens <= 32_000:
            raise ValueError("max_output_tokens must be between 1 and 32000")


@dataclass(frozen=True)
class OpenAIRequestPlan:
    """无凭据请求计划；headers 中绝不包含 Authorization。"""
    method: str
    url: str
    headers: dict[str, str]
    body_json: str
    timeout_seconds: float


class OpenAIResponsesAdapter:
    """仅生成 Responses API 请求计划；网络传输被硬性禁用。"""

    def __init__(self, config: OpenAIAdapterConfig | None = None) -> None:
        self.config = config or OpenAIAdapterConfig()
        self.requests_prepared = 0

    def prepare(
        self, prompt: str, *, instructions: str = ""
    ) -> OpenAIRequestPlan:
        if self.requests_prepared >= self.config.max_requests:
            raise RuntimeError("Local request budget exhausted")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must not be empty")
        if not isinstance(instructions, str):
            raise ValueError("instructions must be a string")
        if len(prompt) + len(instructions) > self.config.max_input_chars:
            raise ValueError("Input exceeds configured character limit")

        body = {
            "model": self.config.model,
            "instructions": instructions,
            "input": prompt,
            "max_output_tokens": self.config.max_output_tokens,
            "store": False,
        }
        plan = OpenAIRequestPlan(
            method="POST",
            url=OFFICIAL_BASE_URL + "/responses",
            headers={"Content-Type": "application/json"},
            body_json=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
            timeout_seconds=self.config.timeout_seconds,
        )
        self.requests_prepared += 1
        return plan

    def send(self, plan: OpenAIRequestPlan) -> None:
        """安全占位：此版本绝不执行网络请求。"""
        raise RuntimeError(
            "OpenAI network transport is disabled; request was not sent"
        )
