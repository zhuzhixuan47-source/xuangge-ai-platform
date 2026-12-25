"""OpenAI-compatible Responses API provider, prepared but disabled by default.

Switch-on checklist (Cameron): create a Model API account, set the API key in
the environment variable named by ``api_key_env`` (default ``MODEL_API_KEY``),
then construct with ``transport_enabled=True``. The key is read from the
environment at call time only; it is never stored on the config, written to
disk, included in reprs, or echoed in errors. Tests inject a mock transport,
so no real request is ever sent from the test suite.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Mapping
from urllib.parse import urlsplit

from .model_provider import ModelResponse

ALLOWED_BASE_URLS = frozenset({
    "https://api.meta.ai/v1",
    "https://api.openai.com/v1",
})
DEFAULT_BASE_URL = "https://api.meta.ai/v1"
DEFAULT_MODEL = "muse-spark-1.3"
DEFAULT_API_KEY_ENV = "MODEL_API_KEY"
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")


class ProviderNotEnabledError(RuntimeError):
    """Transport disabled or API key absent; fail-closed, nothing was sent."""


class ProviderCallError(RuntimeError):
    """Sanitized provider failure; never carries key or response body text."""


def validate_base_url(value: str) -> str:
    if not isinstance(value, str) or value not in ALLOWED_BASE_URLS:
        raise ValueError(
            "base_url must be an allowlisted OpenAI-compatible origin: "
            + ", ".join(sorted(ALLOWED_BASE_URLS)))
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise ValueError("base_url must be plain https without credentials")
    return value


@dataclass(frozen=True)
class OpenAICompatibleConfig:
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    api_key_env: str = DEFAULT_API_KEY_ENV
    transport_enabled: bool = False
    timeout_seconds: float = 20.0
    max_input_chars: int = 12_000
    max_output_tokens: int = 1_024

    def __post_init__(self) -> None:
        validate_base_url(self.base_url)
        if not isinstance(self.model, str) or not self.model.strip() \
                or len(self.model) > 128:
            raise ValueError("model must be a non-empty bounded string")
        if not isinstance(self.api_key_env, str) \
                or not _ENV_NAME.match(self.api_key_env):
            raise ValueError("api_key_env must be an environment variable NAME")
        if type(self.transport_enabled) is not bool:
            raise ValueError("transport_enabled must be bool")
        if not 0 < self.timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be between 0 and 120")
        if not 1 <= self.max_input_chars <= 100_000:
            raise ValueError("max_input_chars must be between 1 and 100000")
        if not 1 <= self.max_output_tokens <= 32_000:
            raise ValueError("max_output_tokens must be between 1 and 32000")


@dataclass(frozen=True)
class PreparedRequest:
    """Request plan without credentials; safe to log or audit."""
    method: str
    url: str
    body_json: str
    timeout_seconds: float


# transport(method, url, headers, body_json, timeout) -> (status, body_text)
Transport = Callable[[str, str, Mapping[str, str], str, float], tuple[int, str]]


def _urllib_transport(method, url, headers, body_json, timeout):
    import urllib.request  # local import: no network surface unless enabled
    request = urllib.request.Request(
        url, data=body_json.encode("utf-8"), method=method,
        headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except Exception as exc:  # HTTPError carries a status; others do not
        status = getattr(exc, "code", None)
        if isinstance(status, int):
            return status, ""
        raise ProviderCallError(
            f"transport failure: {type(exc).__name__}") from None


@dataclass
class OpenAICompatibleProvider:
    config: OpenAICompatibleConfig = field(default_factory=OpenAICompatibleConfig)
    transport: Transport | None = None
    environ: Mapping[str, str] | None = None  # injectable for tests

    def prepare(self, prompt: str, *, system_prompt: str = "") -> PreparedRequest:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must not be empty")
        if not isinstance(system_prompt, str):
            raise ValueError("system_prompt must be a string")
        if len(prompt) + len(system_prompt) > self.config.max_input_chars:
            raise ValueError("Input exceeds configured character limit")
        body = {
            "model": self.config.model,
            "instructions": system_prompt,
            "input": prompt,
            "max_output_tokens": self.config.max_output_tokens,
            "store": False,
        }
        return PreparedRequest(
            method="POST",
            url=self.config.base_url + "/responses",
            body_json=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
            timeout_seconds=self.config.timeout_seconds,
        )

    def _api_key(self) -> str:
        env = os.environ if self.environ is None else self.environ
        key = env.get(self.config.api_key_env, "")
        if not isinstance(key, str) or not key.strip():
            raise ProviderNotEnabledError(
                f"API key environment variable {self.config.api_key_env} "
                "is not set; nothing was sent")
        return key.strip()

    def generate(self, prompt: str, *, system_prompt: str = "") -> ModelResponse:
        plan = self.prepare(prompt, system_prompt=system_prompt)
        if not self.config.transport_enabled:
            raise ProviderNotEnabledError(
                "transport_enabled is False; request was prepared but not sent. "
                "Set the API key env var and enable transport explicitly.")
        key = self._api_key()
        transport = self.transport or _urllib_transport
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }
        try:
            status, body_text = transport(
                plan.method, plan.url, headers, plan.body_json,
                plan.timeout_seconds)
        except ProviderCallError:
            raise
        except Exception as exc:
            raise ProviderCallError(
                f"transport failure: {type(exc).__name__}") from None
        finally:
            headers["Authorization"] = ""  # drop credential reference ASAP
        if status != 200:
            raise ProviderCallError(f"provider returned HTTP {status}")
        return self._parse(body_text)

    def _parse(self, body_text: str) -> ModelResponse:
        try:
            payload = json.loads(body_text)
        except (TypeError, ValueError):
            raise ProviderCallError("provider returned non-JSON body") from None
        if not isinstance(payload, dict):
            raise ProviderCallError("provider returned unexpected payload")
        text = payload.get("output_text")
        if not isinstance(text, str) or not text:
            parts = []
            for item in payload.get("output") or []:
                if isinstance(item, dict):
                    for content in item.get("content") or []:
                        if isinstance(content, dict) \
                                and isinstance(content.get("text"), str):
                            parts.append(content["text"])
            text = "".join(parts)
        if not text:
            raise ProviderCallError("provider returned no output text")
        usage_raw = payload.get("usage") or {}
        usage = {
            "input_tokens": int(usage_raw.get("input_tokens") or 0),
            "output_tokens": int(usage_raw.get("output_tokens") or 0),
        }
        return ModelResponse(
            text=text, provider="openai-compatible",
            model=str(payload.get("model") or self.config.model), usage=usage)
