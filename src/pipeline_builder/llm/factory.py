from __future__ import annotations

from pipeline_builder.llm.base import Provider
from pipeline_builder.llm.settings import LLMSettings


def make_provider(settings: LLMSettings) -> Provider | None:
    """The configured provider, or None for deterministic offline investigation.

    Never falls back to a different paid provider: if the configured one cannot be built,
    the caller gets the error and the deterministic path runs instead.
    """
    if settings.provider == "none":
        return None
    if settings.provider == "ollama":
        from pipeline_builder.llm.ollama_provider import OllamaProvider

        return OllamaProvider(settings)
    from pipeline_builder.llm.openai_provider import OpenAIProvider

    return OpenAIProvider(settings)
