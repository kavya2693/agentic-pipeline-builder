"""Provider-neutral types for a tool-using model conversation.

Business logic sees only these types. A provider turns them into its own request format and
keeps whatever continuation state it needs (for OpenAI, the encrypted reasoning items that
must be passed back when responses are not stored) inside the opaque history list.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ToolCall:
    call_id: str
    name: str
    arguments: str


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass
class Turn:
    tool_calls: list[ToolCall] = field(default_factory=list)
    final: dict[str, Any] | None = None
    final_error: str = ""
    usage: Usage = field(default_factory=Usage)
    latency_seconds: float = 0.0
    raw: Any = None


class ProviderError(RuntimeError):
    def __init__(self, message: str, transient: bool) -> None:
        super().__init__(message)
        self.transient = transient


class Provider(Protocol):
    name: str
    model: str

    def start(self, system: str, user: str) -> list[Any]: ...

    def respond(
        self,
        history: list[Any],
        tools: list[ToolSpec],
        output_schema: dict[str, Any],
        max_output_tokens: int,
        allow_tools: bool = True,
    ) -> Turn: ...

    def extend(self, history: list[Any], turn: Turn, results: list[tuple[ToolCall, str]]) -> list[Any]: ...

    def note(self, history: list[Any], text: str) -> list[Any]: ...
