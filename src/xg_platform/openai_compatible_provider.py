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
import math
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
MAX_RESPONSE_BYTES = 2_000_000
MAX_OUTPUT_CHARS = 200_000
MAX_USAGE_TOKENS = 100_000_000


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
                or len(self.model) > 128 \
                or any(ord(ch) < 32 or ord(ch) == 127
                       for ch in self.model):
            raise ValueError("model must be a non-empty bounded string")
        if not isinstance(self.api_key_env, str) \
                or not _ENV_NAME.match(self.api_key_env):
            raise ValueError("api_key_env must be an environment variable NAME")
        if type(self.transport_enabled) is not bool:
            raise ValueError("transport_enabled must be bool")
        if isinstance(self.timeout_seconds, bool) \
                or not isinstance(self.timeout_seconds, (int, float)) \
                or not math.isfinite(self.timeout_seconds) \
                or not 0 < self.timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be between 0 and 120")
        if type(self.max_input_chars) is not int \
                or not 1 <= self.max_input_chars <= 100_000:
            raise ValueError("max_input_chars must be between 1 and 100000")
        if type(self.max_output_tokens) is not int \
                or not 1 <= self.max_output_tokens <= 32_000:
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
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ProviderCallError("provider response too large")
            return response.status, raw.decode("utf-8", "replace")
    except Exception as exc:  # HTTPError carries a status; others do not
        status = getattr(exc, "code", None)
        if isinstance(status, int):
            return status, ""
        raise ProviderCallError(
            f"transport failure: {type(exc).__name__}") from None


@dataclass
class OpenAICompatibleProvider:
    config: OpenAICompatibleConfig = field(default_factory=OpenAICompatibleConfig)
    # repr=False: environ may hold the API key; never leak it via repr.
    transport: Transport | None = field(default=None, repr=False)
    environ: Mapping[str, str] | None = field(
        default=None, repr=False)  # injectable for tests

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
        key = key.strip()
        # Header-injection guard: no whitespace/control/non-ASCII in key.
        if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in key):
            raise ProviderNotEnabledError(
                "API key contains invalid characters; nothing was sent")
        return key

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
        if type(status) is not int or not isinstance(body_text, str):
            raise ProviderCallError("transport returned invalid result")
        if len(body_text) > MAX_RESPONSE_BYTES:
            raise ProviderCallError("provider response too large")
        if status != 200:
            raise ProviderCallError(f"provider returned HTTP {status}")
        return self._parse(body_text)

    def _parse(self, body_text: str) -> ModelResponse:
        if not isinstance(body_text, str) \
                or len(body_text) > MAX_RESPONSE_BYTES:
            raise ProviderCallError("provider returned invalid body")
        try:
            payload = json.loads(body_text)
        except RecursionError:
            raise ProviderCallError(
                "provider returned overly nested JSON") from None
        except (TypeError, ValueError):
            raise ProviderCallError("provider returned non-JSON body") from None
        if not isinstance(payload, dict):
            raise ProviderCallError("provider returned unexpected payload")
        text = payload.get("output_text")
        if text is not None and not isinstance(text, str):
            raise ProviderCallError(
                "provider returned non-string output_text")
        if not text:
            output = payload.get("output")
            if output is not None and not isinstance(output, list):
                raise ProviderCallError(
                    "provider returned non-list output")
            parts = []
            total = 0
            for item in output or []:
                if not isinstance(item, dict):
                    raise ProviderCallError(
                        "provider returned invalid output item")
                content = item.get("content")
                if content is None:
                    continue
                if not isinstance(content, list):
                    raise ProviderCallError(
                        "provider returned non-list content")
                for entry in content:
                    if not isinstance(entry, dict):
                        raise ProviderCallError(
                            "provider returned invalid content item")
                    piece = entry.get("text")
                    if piece is None:
                        continue
                    if not isinstance(piece, str):
                        raise ProviderCallError(
                            "provider returned non-string content text")
                    parts.append(piece)
                    total += len(piece)
                    if total > MAX_OUTPUT_CHARS:
                        break
                if total > MAX_OUTPUT_CHARS:
                    break
            text = "".join(parts)
        if not text:
            raise ProviderCallError("provider returned no output text")
        text = text[:MAX_OUTPUT_CHARS]
        usage_raw = payload.get("usage")
        if usage_raw is None:
            usage_raw = {}
        if not isinstance(usage_raw, dict):
            raise ProviderCallError("provider returned invalid usage")
        usage = {}
        for name in ("input_tokens", "output_tokens"):
            value = usage_raw.get(name, 0)
            if value is None:
                value = 0
            if type(value) is not int or not 0 <= value <= MAX_USAGE_TOKENS:
                raise ProviderCallError(
                    "provider returned invalid usage counts")
            usage[name] = value
        model = payload.get("model")
        if model is None:
            model = self.config.model
        if not isinstance(model, str) or not model.strip() \
                or len(model) > 128:
            raise ProviderCallError("provider returned invalid model")
        return ModelResponse(
            text=text, provider="openai-compatible",
            model=model, usage=usage)
