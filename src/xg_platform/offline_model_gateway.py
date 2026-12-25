"""Offline-only model gateway that composes MockProvider and the cost ledger.

This module deliberately rejects every non-Mock provider. It does not import an
HTTP client, read credentials, or create network connections.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from decimal import Decimal

from .cost_guard import CostBudgetExceeded, CostLedger, PriceSnapshot
from .model_provider import MockProvider, ModelResponse, ProviderConfig, ProviderManager
from .provider_resilience import FailureAssessment, classify_provider_failure


@dataclass(frozen=True)
class GatewayPolicy:
    max_requests: int = 20
    max_concurrent_requests: int = 2
    max_prompt_chars: int = 12_000

    def __post_init__(self) -> None:
        if type(self.max_requests) is not int or not 1 <= self.max_requests <= 10_000:
            raise ValueError("max_requests must be an integer from 1 to 10000")
        if (type(self.max_concurrent_requests) is not int
                or not 1 <= self.max_concurrent_requests <= 32):
            raise ValueError("max_concurrent_requests must be an integer from 1 to 32")
        if type(self.max_prompt_chars) is not int or not 1 <= self.max_prompt_chars <= 100_000:
            raise ValueError("max_prompt_chars must be an integer from 1 to 100000")


@dataclass(frozen=True)
class GatewayUsage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class GatewayTestFixture:
    """Explicit token bounds and simulated usage; never inferred from text."""
    max_input_tokens: int
    max_output_tokens: int
    simulated_usage: GatewayUsage

    def __post_init__(self) -> None:
        for value in (self.max_input_tokens, self.max_output_tokens):
            if type(value) is not int or value < 0:
                raise ValueError("fixture token bounds must be non-negative integers")
        if not isinstance(self.simulated_usage, GatewayUsage):
            raise ValueError("fixture requires GatewayUsage")


@dataclass(frozen=True)
class GatewayResult:
    response: ModelResponse
    charged_usd: Decimal
    request_id: str


class GatewayBusyError(RuntimeError):
    pass


class GatewayBudgetError(RuntimeError):
    pass


class GatewayExecutionError(RuntimeError):
    """Provider failure without echoing provider exception text or secrets."""

    def __init__(self, assessment: FailureAssessment):
        self.assessment = assessment
        super().__init__(f"Offline provider failed: {assessment.kind.value}")


class GatewayAccountingError(RuntimeError):
    """Settlement failed; its reservation is intentionally left pending."""


class OfflineModelGateway:
    """Cost-gated gateway for a local MockProvider only."""

    def __init__(
        self,
        provider: MockProvider,
        ledger: CostLedger,
        price: PriceSnapshot,
        policy: GatewayPolicy | None = None,
    ) -> None:
        if type(provider) is not MockProvider:
            raise ValueError("OfflineModelGateway accepts only the exact MockProvider type")
        self.provider = provider
        self.manager = ProviderManager(
            config=ProviderConfig(
                provider="mock",
                model=provider.config.model,
                timeout_seconds=provider.config.timeout_seconds,
                max_requests=min(provider.config.max_requests, (policy or GatewayPolicy()).max_requests),
                max_prompt_chars=min(provider.config.max_prompt_chars, (policy or GatewayPolicy()).max_prompt_chars),
                max_output_chars=provider.config.max_output_chars,
            ),
            provider=provider,
        )
        self.ledger = ledger
        self.price = price
        self.policy = policy or GatewayPolicy()
        # Import locally to avoid a module cycle: the fingerprint helper includes GatewayPolicy.
        from .policy_fingerprint import bind_policy_fingerprint, build_policy_fingerprint
        fingerprint = build_policy_fingerprint(
            self.ledger.policy, self.policy, self.price, self.ledger.database
        )
        bind_policy_fingerprint(self.ledger.database, fingerprint)
        self.policy_fingerprint = fingerprint
        self._slots = threading.BoundedSemaphore(self.policy.max_concurrent_requests)
        self._lock = threading.Lock()

    @property
    def requests_started(self) -> int:
        return self.ledger.request_usage()

    def budget_status(self) -> dict[str, int]:
        used = self.requests_started
        return {
            "limit": self.policy.max_requests,
            "used": used,
            "remaining": max(0, self.policy.max_requests - used),
        }

    def generate(
        self,
        prompt: str,
        *,
        max_input_tokens: int,
        max_output_tokens: int,
        simulated_usage: GatewayUsage,
        system_prompt: str = "",
        idempotency_key: str | None = None,
    ) -> GatewayResult:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must not be empty")
        if not isinstance(system_prompt, str):
            raise ValueError("system_prompt must be a string")
        combined = f"{system_prompt.strip()}\n{prompt.strip()}".strip()
        if len(combined) > self.policy.max_prompt_chars:
            raise ValueError("Combined prompt exceeds gateway character limit")
        for value in (max_input_tokens, max_output_tokens):
            if type(value) is not int or value < 0:
                raise ValueError("token limits must be non-negative integers")
        if not isinstance(simulated_usage, GatewayUsage):
            raise ValueError("simulated_usage must be GatewayUsage")
        for value in (simulated_usage.input_tokens, simulated_usage.output_tokens):
            if type(value) is not int or value < 0:
                raise ValueError("simulated token usage must be non-negative integers")

        if not self._slots.acquire(blocking=False):
            raise GatewayBusyError("Gateway concurrency limit reached")
        try:
            # Reserve the maximum possible charge before consuming the persistent
            # UTC-day request slot. Both checks happen before the Provider call.
            request_id = self.ledger.reserve(
                self.price,
                max_input_tokens=max_input_tokens,
                max_output_tokens=max_output_tokens,
                idempotency_key=idempotency_key,
            )
            try:
                self.ledger.consume_request_slot(limit=self.policy.max_requests)
            except Exception as exc:
                self.ledger.release(request_id, confirmed_not_sent=True)
                if isinstance(exc, CostBudgetExceeded):
                    raise GatewayBudgetError("Persistent daily gateway request-count limit reached") from None
                raise

            try:
                response = self.manager.generate(prompt, system_prompt=system_prompt)
            except Exception as exc:
                # This is safe only because construction rejects non-Mock providers.
                self.ledger.release(request_id, confirmed_not_sent=True)
                assessment = classify_provider_failure(
                    status_code=getattr(exc, "status_code", None),
                    exception_type=type(exc).__name__,
                )
                raise GatewayExecutionError(assessment) from None

            try:
                charged = self.ledger.settle(
                    request_id,
                    self.price,
                    input_tokens=simulated_usage.input_tokens,
                    output_tokens=simulated_usage.output_tokens,
                )
            except Exception as exc:
                # Keep the reservation for inspection; never silently clear accounting errors.
                raise GatewayAccountingError("Cost settlement failed; reservation remains pending") from None
            return GatewayResult(response=response, charged_usd=charged, request_id=request_id)
        finally:
            self._slots.release()
