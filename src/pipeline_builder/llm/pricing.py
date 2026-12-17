"""Estimated request cost and a persistent spending ledger.

Prices are list prices per million tokens. gpt-6.1-terra: $1.00 input, $5.00 output, from
OpenAI's model page (developers.openai.com/api/docs/models/gpt-6.1-terra), checked 2026-12-17.
It is OpenAI's listed replacement for gpt-5-mini, which now returns 404.
Override with LLM_PRICE_INPUT_PER_M / LLM_PRICE_OUTPUT_PER_M when prices change. Every figure
here is an estimate from provider-reported token counts; the invoice is the actual cost.
Reasoning tokens are billed as output and are included in the provider's output count.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline_builder.llm.settings import LLMSettings

PRICES_PER_M: dict[str, tuple[float, float]] = {
    "gpt-6.1-terra": (1.00, 5.00),
}
PRICE_SOURCE = "developers.openai.com/api/docs/models/gpt-6.1-terra, checked 2026-12-17"


class BudgetExceededError(RuntimeError):
    """The next request could cost more than the budget has left."""


@dataclass
class Price:
    input_per_m: float
    output_per_m: float

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return input_tokens / 1e6 * self.input_per_m + output_tokens / 1e6 * self.output_per_m


def price_for(settings: LLMSettings) -> Price:
    if settings.provider != "openai":
        return Price(0.0, 0.0)
    if settings.price_input_per_m is not None and settings.price_output_per_m is not None:
        if settings.price_input_per_m <= 0 or settings.price_output_per_m <= 0:
            raise ValueError("a paid provider needs prices above zero; a zero price would disable the budget")
        return Price(settings.price_input_per_m, settings.price_output_per_m)
    base = settings.model.split("-20")[0]  # dated snapshots share the family price
    if base not in PRICES_PER_M:
        raise ValueError(
            f"no price configured for {settings.model}; set LLM_PRICE_INPUT_PER_M and LLM_PRICE_OUTPUT_PER_M"
        )
    return Price(*PRICES_PER_M[base])


class Ledger:
    """Estimated spend across runs, kept in a JSON file so a budget holds over many invocations."""

    def __init__(self, path: Path, limit_usd: float) -> None:
        self.path = path
        self.limit_usd = limit_usd
        self.entries: list[dict[str, Any]] = []
        self._reload()

    def _reload(self) -> None:
        """Re-read before every check and write, so runs sharing the file see each other's spend."""
        if self.path.exists():
            self.entries = json.loads(self.path.read_text())["entries"]

    @property
    def spent_usd(self) -> float:
        return round(sum(float(e["estimated_usd"]) for e in self.entries), 6)

    @property
    def remaining_usd(self) -> float:
        return round(self.limit_usd - self.spent_usd, 6)

    def check(self, worst_case_usd: float) -> None:
        self._reload()
        if worst_case_usd > self.remaining_usd:
            raise BudgetExceededError(
                f"next request could cost ${worst_case_usd:.4f}; ${self.remaining_usd:.4f} of "
                f"${self.limit_usd:.2f} left"
            )

    def record(self, model: str, input_tokens: int, output_tokens: int, usd: float, label: str) -> None:
        self._reload()
        self.entries.append(
            {
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "estimated_usd": round(usd, 6),
                "label": label,
            }
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {"limit_usd": self.limit_usd, "price_source": PRICE_SOURCE, "entries": self.entries}, indent=1
            )
        )
