"""Local model through Ollama's chat API with tool calling and a JSON-schema answer format."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

from pipeline_builder.llm.base import ProviderError, ToolCall, ToolSpec, Turn, Usage
from pipeline_builder.llm.settings import LLMSettings


class OllamaProvider:
    name = "ollama"

    def __init__(self, settings: LLMSettings) -> None:
        self.settings = settings
        self.model = settings.model
        self.url = settings.ollama_host.rstrip("/") + "/api/chat"

    def start(self, system: str, user: str) -> list[Any]:
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    def respond(
        self,
        history: list[Any],
        tools: list[ToolSpec],
        output_schema: dict[str, Any],
        max_output_tokens: int,
        allow_tools: bool = True,
    ) -> Turn:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": history,
            "stream": False,
            "options": {"temperature": 0, "num_predict": max_output_tokens},
        }
        if tools and allow_tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
                }
                for t in tools
            ]
        else:
            body["format"] = output_schema
        req = urllib.request.Request(
            self.url, json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=self.settings.timeout_seconds) as resp:
                data = json.loads(resp.read())
        except (TimeoutError, urllib.error.URLError, ConnectionError) as exc:
            raise ProviderError(f"ollama unavailable: {exc}", transient=True) from None
        msg = data.get("message", {})
        turn = Turn(
            usage=Usage(int(data.get("prompt_eval_count", 0)), int(data.get("eval_count", 0))),
            latency_seconds=round(time.perf_counter() - t0, 3),
            raw=msg,
        )
        for i, call in enumerate(msg.get("tool_calls") or []):
            fn = call.get("function", {})
            turn.tool_calls.append(
                ToolCall(f"call_{len(history)}_{i}", fn.get("name", ""), json.dumps(fn.get("arguments", {})))
            )
        if not turn.tool_calls:
            try:
                turn.final = json.loads(msg.get("content") or "")
            except json.JSONDecodeError as exc:
                turn.final_error = f"final answer is not JSON: {exc}"
        return turn

    def extend(self, history: list[Any], turn: Turn, results: list[tuple[ToolCall, str]]) -> list[Any]:
        return (
            history
            + [turn.raw]
            + [{"role": "tool", "content": out, "tool_name": c.name} for c, out in results]
        )

    def note(self, history: list[Any], text: str) -> list[Any]:
        return [*history, {"role": "system", "content": text}]
