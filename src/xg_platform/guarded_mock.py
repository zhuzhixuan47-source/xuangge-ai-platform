"""Test-only cost-gated Mock flow. This module cannot send network requests."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .cost_guard import CostLedger, PriceSnapshot
from .model_provider import MockProvider, ModelResponse


@dataclass(frozen=True)
class MockUsage:
    input_tokens: int
    output_tokens: int


class GuardedMockFlow:
    """Reserves worst-case cost before invoking an actual MockProvider instance.

    Token counts are explicit test fixtures, not inferred from character counts.
    """

    def __init__(self, provider: MockProvider, ledger: CostLedger,
                 price: PriceSnapshot):
        if not isinstance(provider, MockProvider):
            raise ValueError("GuardedMockFlow accepts only MockProvider instances")
        self.provider = provider
        self.ledger = ledger
        self.price = price

    def generate(self, prompt: str, *, max_input_tokens: int,
                 max_output_tokens: int, simulated_usage: MockUsage,
                 system_prompt: str = "") -> tuple[ModelResponse, Decimal]:
        request_id = self.ledger.reserve(
            self.price, max_input_tokens=max_input_tokens,
            max_output_tokens=max_output_tokens,
        )
        try:
            response = self.provider.generate(prompt, system_prompt=system_prompt)
            charge = self.ledger.settle(
                request_id, self.price,
                input_tokens=simulated_usage.input_tokens,
                output_tokens=simulated_usage.output_tokens,
            )
            return response, charge
        except Exception:
            # MockProvider is deterministic and offline, so this simulated request was not sent.
            self.ledger.release(request_id, confirmed_not_sent=True)
            raise
