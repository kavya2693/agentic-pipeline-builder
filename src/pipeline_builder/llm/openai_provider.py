"""OpenAI Responses API provider: strict function tools and a strict JSON-schema final answer.

Responses are not stored on OpenAI's side (store=False). Reasoning models then need their
encrypted reasoning items passed back on the next request; they are requested with
include=["reasoning.encrypted_content"], kept only in the in-memory history, and never logged
or written. Retries are left to the caller's budget-aware loop (max_retries=0).
"""

from __future__ import annotations

import json
import time
from typing import Any

from pipeline_builder.llm.base import ProviderError, ToolCall, ToolSpec, Turn, Usage
from pipeline_builder.llm.settings import LLMSettings, scrub

# Keywords strict structured outputs does not accept. They stay in the local schemas, where
# the tool layer enforces them on every call.
UNSUPPORTED_KEYWORDS = frozenset({"maxLength", "minLength"})


def strict_schema(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {k: strict_schema(v) for k, v in schema.items() if k not in UNSUPPORTED_KEYWORDS}
    if isinstance(schema, list):
        return [strict_schema(v) for v in schema]
    return schema


class OpenAIProvider:
    name = "openai"

    def __init__(self, settings: LLMSettings, client: Any = None) -> None:
        if client is None:
            if not settings.api_key:
                raise ProviderError("OPENAI_API_KEY is not set", transient=False)
            import openai

            client = openai.OpenAI(
                api_key=settings.api_key.reveal(), timeout=settings.timeout_seconds, max_retries=0
            )
        self.client = client
        self.settings = settings
        self.model = settings.model

    def start(self, system: str, user: str) -> list[Any]:
        return [
            {"role": "developer", "content": system},
            {"role": "user", "content": user},
        ]

    def respond(
        self,
        history: list[Any],
        tools: list[ToolSpec],
        output_schema: dict[str, Any],
        max_output_tokens: int,
        allow_tools: bool = True,
    ) -> Turn:
        import openai

        request: dict[str, Any] = {
            "model": self.model,
            "input": history,
            "store": False,
            "max_output_tokens": max_output_tokens,
            "parallel_tool_calls": False,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "investigation_result",
                    "schema": strict_schema(output_schema),
                    "strict": True,
                }
            },
        }
        if self.model.startswith(("gpt-5", "gpt-6", "o")):
            request["reasoning"] = {"effort": self.settings.reasoning_effort}
            # Without stored responses, reasoning carries to the next turn only in encrypted form.
            request["include"] = ["reasoning.encrypted_content"]
        if tools:
            request["tools"] = [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description,
                    "parameters": strict_schema(t.parameters),
                    "strict": True,
                }
                for t in tools
            ]
            request["tool_choice"] = "auto" if allow_tools else "none"
        t0 = time.perf_counter()
        try:
            resp = self.client.responses.create(**request)
        except (
            openai.APITimeoutError,
            openai.APIConnectionError,
            openai.RateLimitError,
            openai.InternalServerError,
        ) as exc:
            raise ProviderError(scrub(f"{type(exc).__name__}: {exc}", self.settings.api_key), True) from None
        except openai.OpenAIError as exc:
            raise ProviderError(scrub(f"{type(exc).__name__}: {exc}", self.settings.api_key), False) from None
        latency = time.perf_counter() - t0

        usage = Usage()
        if resp.usage is not None:
            details = getattr(resp.usage, "output_tokens_details", None)
            usage = Usage(
                resp.usage.input_tokens,
                resp.usage.output_tokens,
                int(getattr(details, "reasoning_tokens", 0) or 0),
            )
        turn = Turn(usage=usage, latency_seconds=round(latency, 3), raw=resp.output)
        for item in resp.output:
            if item.type == "function_call":
                turn.tool_calls.append(ToolCall(item.call_id, item.name, item.arguments))
        if not turn.tool_calls:
            if getattr(resp, "status", "completed") == "incomplete":
                turn.final_error = "response incomplete (output token limit)"
            else:
                try:
                    turn.final = json.loads(resp.output_text)
                except (json.JSONDecodeError, TypeError) as exc:
                    turn.final_error = f"final answer is not JSON: {exc}"
        return turn

    def extend(self, history: list[Any], turn: Turn, results: list[tuple[ToolCall, str]]) -> list[Any]:
        items = [i.model_dump(exclude_none=True) for i in (turn.raw or [])]
        outputs = [
            {"type": "function_call_output", "call_id": c.call_id, "output": out} for c, out in results
        ]
        return history + items + outputs

    def note(self, history: list[Any], text: str) -> list[Any]:
        return [*history, {"role": "developer", "content": text}]
