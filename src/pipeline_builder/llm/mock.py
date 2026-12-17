"""Scripted provider for tests and the mock evaluation arm.

Each step is either a list of tool calls or a final answer. It exercises the loop, the tool
validation, the policy checks and the approval flow exactly as a real model would, but its
choices are written by hand, so its results say nothing about a model's judgment.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from pipeline_builder.llm.base import ProviderError, ToolCall, ToolSpec, Turn, Usage

Step = list[tuple[str, dict[str, Any]]] | dict[str, Any] | Exception
Script = list[Step] | Callable[[list[Any]], Step]


class ScriptedProvider:
    name = "mock"

    def __init__(
        self, script: Script, model: str = "scripted", tokens: tuple[int, int] = (1500, 300)
    ) -> None:
        self.script = script
        self.model = model
        self.tokens = tokens
        self.calls = 0
        self.seen_outputs: list[str] = []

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
        step = self.script(history) if callable(self.script) else self._next()
        self.calls += 1
        if isinstance(step, Exception):
            raise step
        usage = Usage(*self.tokens)
        if isinstance(step, dict):
            return Turn(final=step, usage=usage)
        if not allow_tools:
            return Turn(final_error="model asked for tools after tools were withdrawn", usage=usage)
        calls = [
            ToolCall(f"c{self.calls}_{i}", name, json.dumps(args)) for i, (name, args) in enumerate(step)
        ]
        return Turn(tool_calls=calls, usage=usage)

    def _next(self) -> Step:
        assert isinstance(self.script, list)
        if self.calls >= len(self.script):
            raise ProviderError("script exhausted", transient=False)
        return self.script[self.calls]

    def extend(self, history: list[Any], turn: Turn, results: list[tuple[ToolCall, str]]) -> list[Any]:
        self.seen_outputs.extend(out for _, out in results)
        return history + [{"tool": c.name, "output": out} for c, out in results]

    def note(self, history: list[Any], text: str) -> list[Any]:
        return [*history, {"role": "system", "content": text}]
