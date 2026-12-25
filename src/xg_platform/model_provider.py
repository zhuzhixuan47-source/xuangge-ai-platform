"""可插拔模型接口的本地安全骨架；当前仅提供 Mock，不发起网络请求。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ProviderConfig:
    provider: str = "mock"
    model: str = "mock-v1"
    timeout_seconds: float = 20.0
    max_requests: int = 20
    max_prompt_chars: int = 12_000
    max_output_chars: int = 4_000

    def __post_init__(self) -> None:
        if self.provider != "mock":
            raise ValueError("Only the local mock provider is enabled")
        if not isinstance(self.model, str) or not self.model.strip() \
                or len(self.model) > 256 \
                or any(ord(ch) < 32 or ord(ch) == 127
                       for ch in self.model):
            raise ValueError("Model name must be a bounded clean string")
        if isinstance(self.timeout_seconds, bool) \
                or not isinstance(self.timeout_seconds, (int, float)) \
                or not math.isfinite(self.timeout_seconds) \
                or not 0 < self.timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be between 0 and 120")
        if type(self.max_requests) is not int \
                or not 1 <= self.max_requests <= 10_000:
            raise ValueError("max_requests must be between 1 and 10000")
        if type(self.max_prompt_chars) is not int \
                or not 1 <= self.max_prompt_chars <= 100_000:
            raise ValueError("max_prompt_chars must be between 1 and 100000")
        if type(self.max_output_chars) is not int \
                or not 1 <= self.max_output_chars <= 50_000:
            raise ValueError("max_output_chars must be between 1 and 50000")


@dataclass(frozen=True)
class ModelResponse:
    text: str
    provider: str
    model: str
    usage: dict[str, int]


class ModelProvider(Protocol):
    def generate(self, prompt: str, *, system_prompt: str = "") -> ModelResponse:
        """Generate a response without exposing provider-specific details."""


class MockProvider:
    """Deterministic offline provider for wiring and tests; never calls a network."""

    def __init__(self, config: ProviderConfig):
        self.config = config

    def generate(self, prompt: str, *, system_prompt: str = "") -> ModelResponse:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must not be empty")
        if not isinstance(system_prompt, str):
            raise ValueError("system_prompt must be a string")
        combined = f"{system_prompt.strip()}\n{prompt.strip()}".strip()
        if len(combined) > self.config.max_prompt_chars:
            raise ValueError("Combined prompt exceeds configured character limit")
        answer = f"[MOCK:{self.config.model}] 已收到请求：{prompt.strip()}"
        answer = answer[: self.config.max_output_chars]
        return ModelResponse(
            text=answer,
            provider="mock",
            model=self.config.model,
            usage={"input_chars": len(combined), "output_chars": len(answer)},
        )


class ProviderManager:
    """本地请求预算闸门；不持有 API 密钥，也不执行真实模型调用。"""

    def __init__(self, config: ProviderConfig | None = None,
                 provider: ModelProvider | None = None):
        self.config = config or ProviderConfig()
        self.provider = provider or MockProvider(self.config)
        self.requests_used = 0

    def generate(self, prompt: str, *, system_prompt: str = "") -> ModelResponse:
        if self.requests_used >= self.config.max_requests:
            raise RuntimeError("Local request budget exhausted")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must not be empty")
        if not isinstance(system_prompt, str):
            raise ValueError("system_prompt must be a string")
        combined = f"{system_prompt.strip()}\n{prompt.strip()}".strip()
        if len(combined) > self.config.max_prompt_chars:
            raise ValueError("Combined prompt exceeds configured character limit")
        response = self.provider.generate(prompt, system_prompt=system_prompt)
        self.requests_used += 1
        if not isinstance(response, ModelResponse):
            raise TypeError("Provider returned an invalid response")
        if not isinstance(response.text, str):
            raise TypeError("Provider response text must be a string")
        if not isinstance(response.provider, str) \
                or not isinstance(response.model, str):
            raise TypeError("Provider response identity must be strings")
        usage = response.usage
        if usage is None:
            usage = {}
        if not isinstance(usage, dict) or not all(
                isinstance(key, str) and type(value) is int
                for key, value in usage.items()):
            raise TypeError("Provider response usage must be int counts")
        if len(response.text) > self.config.max_output_chars:
            return ModelResponse(
                text=response.text[: self.config.max_output_chars],
                provider=response.provider,
                model=response.model,
                usage={**usage,
                       "output_chars": self.config.max_output_chars},
            )
        if usage is not response.usage:
            return ModelResponse(
                text=response.text, provider=response.provider,
                model=response.model, usage=usage)
        return response

    def budget_status(self) -> dict[str, int]:
        return {
            "limit": self.config.max_requests,
            "used": self.requests_used,
            "remaining": self.config.max_requests - self.requests_used,
        }
