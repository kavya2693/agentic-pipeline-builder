"""Model provider settings, read from the environment and an optional local .env file.

The .env file is parsed here only to fill variables the environment does not already set;
it is never printed or logged. The API key is held in a Secret whose repr is masked, so it
cannot reach a log line, an exception message or a written artifact by accident.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

PROVIDERS = ("openai", "ollama", "none")


class Secret:
    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __repr__(self) -> str:
        return "Secret('****')" if self._value else "Secret('')"

    __str__ = __repr__


SECRET_RE = re.compile(r"sk-(?:[A-Za-z0-9_\-]{8,}|[A-Za-z0-9_\-]*\*+[A-Za-z0-9]*)")


def scrub(text: str, *secrets: Secret) -> str:
    """Remove anything that looks like an API key, and the configured secrets, from text."""
    for s in secrets:
        if s:
            text = text.replace(s.reveal(), "****")
    return SECRET_RE.sub("sk-****", text)


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _env(name: str, file_values: dict[str, str], default: str) -> str:
    return os.environ.get(name) or file_values.get(name) or default


@dataclass
class LLMSettings:
    provider: str = "openai"
    model: str = "gpt-6.1-terra"
    api_key: Secret = field(default_factory=lambda: Secret(""))
    ollama_host: str = "http://localhost:11434"
    max_iterations: int = 6
    repair_max_iterations: int = 10
    max_tool_calls: int = 10
    max_repair_attempts: int = 2
    max_input_tokens: int = 40_000
    max_output_tokens: int = 4_000
    timeout_seconds: float = 60.0
    max_budget_usd: float = 5.0
    reasoning_effort: str = "low"
    price_input_per_m: float | None = None
    price_output_per_m: float | None = None

    @classmethod
    def from_env(cls, env_file: Path | None = Path(".env")) -> LLMSettings:
        f = read_env_file(env_file) if env_file else {}
        provider = _env("LLM_PROVIDER", f, "openai").lower()
        if provider not in PROVIDERS:
            raise ValueError(f"LLM_PROVIDER must be one of {PROVIDERS}, got {provider!r}")
        default_model = "llama3.2" if provider == "ollama" else "gpt-6.1-terra"
        price_in = _env("LLM_PRICE_INPUT_PER_M", f, "")
        price_out = _env("LLM_PRICE_OUTPUT_PER_M", f, "")
        return cls(
            provider=provider,
            model=_env("OLLAMA_MODEL" if provider == "ollama" else "OPENAI_MODEL", f, default_model),
            api_key=Secret(_env("OPENAI_API_KEY", f, "")),
            ollama_host=_env("OLLAMA_HOST", f, "http://localhost:11434"),
            max_iterations=int(_env("LLM_MAX_ITERATIONS", f, "6")),
            repair_max_iterations=int(_env("LLM_REPAIR_MAX_ITERATIONS", f, "10")),
            max_tool_calls=int(_env("LLM_MAX_TOOL_CALLS", f, "10")),
            max_repair_attempts=int(_env("LLM_MAX_REPAIR_ATTEMPTS", f, "2")),
            max_input_tokens=int(_env("LLM_MAX_INPUT_TOKENS", f, "40000")),
            max_output_tokens=int(_env("LLM_MAX_OUTPUT_TOKENS", f, "4000")),
            timeout_seconds=float(_env("LLM_TIMEOUT_SECONDS", f, "60")),
            max_budget_usd=float(_env("LLM_MAX_BUDGET_USD", f, "5")),
            reasoning_effort=_env("OPENAI_REASONING_EFFORT", f, "low"),
            price_input_per_m=float(price_in) if price_in else None,
            price_output_per_m=float(price_out) if price_out else None,
        )

    def iterations_for(self, agent: str) -> int:
        # A repair needs more turns than a diagnosis: inspect, propose, validate, then build.
        return self.repair_max_iterations if agent == "repair" else self.max_iterations

    def describe(self) -> dict[str, object]:
        """Settings safe to log or show: the key appears only as present or absent."""
        return {
            "provider": self.provider,
            "model": self.model,
            "api_key": "set" if self.api_key else "missing",
            "max_iterations": self.max_iterations,
            "repair_max_iterations": self.repair_max_iterations,
            "max_tool_calls": self.max_tool_calls,
            "max_repair_attempts": self.max_repair_attempts,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "timeout_seconds": self.timeout_seconds,
            "max_budget_usd": self.max_budget_usd,
        }
