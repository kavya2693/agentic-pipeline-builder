"""Structured local event log: one JSON object per line, per run.

Events carry identifiers, the tool chosen with redacted arguments, outcomes, token counts,
estimated cost and latency. They never carry credentials, raw source rows or model
reasoning: arguments and evidence pass through the same redaction as model inputs.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline_builder.agents.redact import clean

ALLOWED_FIELDS = frozenset(
    {
        "run_id",
        "incident_id",
        "agent",
        "provider",
        "model",
        "event",
        "iteration",
        "tool",
        "arguments",
        "outcome",
        "evidence",
        "validation",
        "approval_status",
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "estimated_usd",
        "latency_seconds",
        "retry_count",
        "final_outcome",
        "detail",
        "duplicate",
    }
)

# Fields that can carry text derived from source data or model output.
UNTRUSTED = frozenset({"arguments", "evidence", "validation", "detail"})


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return clean(value, max_len=300)
    if isinstance(value, dict):
        return {str(k)[:64]: _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value[:20]]
    return value


class EventLog:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.events: list[dict[str, Any]] = []

    def emit(self, **fields: Any) -> None:
        unknown = set(fields) - ALLOWED_FIELDS
        if unknown:
            raise ValueError(f"unknown event fields: {sorted(unknown)}")
        clean_fields = {k: _redact(v) if k in UNTRUSTED else v for k, v in fields.items()}
        event = {"at": datetime.now(UTC).isoformat(timespec="milliseconds"), **clean_fields}
        self.events.append(event)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as fh:
                fh.write(json.dumps(event, default=str) + "\n")


def read_events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
