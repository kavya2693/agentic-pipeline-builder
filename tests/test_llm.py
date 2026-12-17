"""Provider request shape, error handling and secret handling, with a fake client: no network."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2 as httpx
import openai
import pytest

from pipeline_builder.agents.specs import SCHEMA_AGENT
from pipeline_builder.llm.base import ProviderError, ToolCall
from pipeline_builder.llm.openai_provider import OpenAIProvider
from pipeline_builder.llm.pricing import BudgetExceededError, Ledger, Price, price_for
from pipeline_builder.llm.settings import LLMSettings, Secret, scrub

KEY = "sk-test-0123456789abcdefghij"


class FakeItem(SimpleNamespace):
    def model_dump(self, exclude_none: bool = False) -> dict[str, Any]:
        return dict(self.__dict__)


class FakeResponses:
    def __init__(self, replies: list[Any]) -> None:
        self.replies = replies
        self.requests: list[dict[str, Any]] = []

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _client(replies: list[Any]) -> Any:
    return SimpleNamespace(responses=FakeResponses(replies))


def _usage(i: int, o: int, r: int = 0) -> Any:
    return SimpleNamespace(
        input_tokens=i, output_tokens=o, output_tokens_details=SimpleNamespace(reasoning_tokens=r)
    )


def _settings() -> LLMSettings:
    return LLMSettings(provider="openai", model="gpt-6.1-terra", api_key=Secret(KEY))


def test_requests_are_strict_unstored_and_carry_reasoning_forward() -> None:
    call = FakeItem(
        type="function_call",
        call_id="call_1",
        name="inspect_column_profile",
        arguments='{"table":"orders","column":"status"}',
        id="fc_1",
        status="completed",
    )
    reasoning = FakeItem(type="reasoning", id="rs_1", summary=[], encrypted_content="opaque")
    final = {"status": "INSUFFICIENT_EVIDENCE"}
    client = _client(
        [
            SimpleNamespace(
                output=[reasoning, call], usage=_usage(900, 120, 80), status="completed", output_text=""
            ),
            SimpleNamespace(
                output=[], usage=_usage(1100, 60), status="completed", output_text=json.dumps(final)
            ),
        ]
    )
    p = OpenAIProvider(_settings(), client)
    tools = [t.spec() for t in SCHEMA_AGENT.tools]
    schema = SCHEMA_AGENT.output_schema()
    h = p.start("system", "user")
    turn = p.respond(h, tools, schema, 2000)
    req = client.responses.requests[0]
    assert req["store"] is False and req["include"] == ["reasoning.encrypted_content"]
    assert req["text"]["format"]["strict"] is True and req["parallel_tool_calls"] is False
    assert all(t["strict"] and t["parameters"]["additionalProperties"] is False for t in req["tools"])
    assert "maxLength" not in json.dumps(req["tools"])  # unsupported keywords stay local
    assert turn.tool_calls == [
        ToolCall("call_1", "inspect_column_profile", '{"table":"orders","column":"status"}')
    ]
    assert turn.usage.reasoning_tokens == 80
    h = p.extend(h, turn, [(turn.tool_calls[0], '{"ok": true}')])
    assert [i.get("type") for i in h[2:]] == ["reasoning", "function_call", "function_call_output"]
    turn = p.respond(h, tools, schema, 2000, allow_tools=False)
    assert client.responses.requests[1]["tool_choice"] == "none"
    assert turn.final == final


def _request() -> httpx.Request:
    return httpx.Request("POST", "https://api.openai.com/v1/responses")


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        (openai.APIConnectionError(request=_request()), True),
        (openai.APITimeoutError(request=_request()), True),
        (
            openai.RateLimitError("slow down", response=httpx.Response(429, request=_request()), body=None),
            True,
        ),
        (
            openai.AuthenticationError(
                f"bad key {KEY}", response=httpx.Response(401, request=_request()), body=None
            ),
            False,
        ),
        (
            openai.BadRequestError("schema", response=httpx.Response(400, request=_request()), body=None),
            False,
        ),
    ],
)
def test_errors_are_classified_and_never_echo_the_key(exc: Exception, transient: bool) -> None:
    p = OpenAIProvider(_settings(), _client([exc]))
    with pytest.raises(ProviderError) as info:
        p.respond(p.start("s", "u"), [], SCHEMA_AGENT.output_schema(), 100)
    assert info.value.transient is transient
    assert KEY not in str(info.value) and info.value.__cause__ is None


def test_truncated_answer_is_reported_not_parsed() -> None:
    reply = SimpleNamespace(
        output=[], usage=_usage(10, 10), status="incomplete", output_text='{"status": "RES'
    )
    turn = OpenAIProvider(_settings(), _client([reply])).respond([], [], SCHEMA_AGENT.output_schema(), 10)
    assert turn.final is None and "incomplete" in turn.final_error


def test_secret_is_masked_everywhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENAI_API_KEY", "LLM_PROVIDER", "OPENAI_MODEL", "LLM_MAX_BUDGET_USD"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text(f"OPENAI_API_KEY={KEY}\nLLM_PROVIDER=openai\nLLM_MAX_BUDGET_USD=2.5\n")
    s = LLMSettings.from_env(env)
    assert s.api_key.reveal() == KEY and s.max_budget_usd == 2.5
    for text in (repr(s), str(s), json.dumps(s.describe())):
        assert KEY not in text
    assert scrub(f"failed with {KEY}") == "failed with sk-****"
    with pytest.raises(ProviderError, match="not set"):
        OpenAIProvider(LLMSettings(api_key=Secret("")))


def test_environment_wins_over_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    env.write_text("LLM_PROVIDER=openai\nOPENAI_MODEL=gpt-6.1-terra\n")
    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert LLMSettings.from_env(env).provider == "none"
    monkeypatch.setenv("LLM_PROVIDER", "other")
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        LLMSettings.from_env(env)


def test_prices_and_ledger(tmp_path: Path) -> None:
    assert price_for(_settings()).cost(1_000_000, 1_000_000) == pytest.approx(6.0)
    with pytest.raises(ValueError, match="no price"):
        price_for(LLMSettings(model="gpt-unknown"))
    assert price_for(LLMSettings(provider="ollama")).cost(10**6, 10**6) == 0.0
    ledger = Ledger(tmp_path / "l.json", limit_usd=0.01)
    ledger.record("gpt-6.1-terra", 10_000, 2_000, Price(0.25, 2.0).cost(10_000, 2_000), "x")
    assert ledger.remaining_usd == pytest.approx(0.01 - 0.0065)
    with pytest.raises(BudgetExceededError):
        ledger.check(0.004)
    assert Ledger(tmp_path / "l.json", 0.01).spent_usd == pytest.approx(0.0065)
