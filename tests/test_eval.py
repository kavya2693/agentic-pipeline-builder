"""The evaluation harness scores arms against the scenario definitions, not against each other."""

from __future__ import annotations

import json
from pathlib import Path

from pipeline_builder.evals.harness import run_arm, summarise, write
from pipeline_builder.evals.scenarios import SCENARIOS
from pipeline_builder.llm.settings import LLMSettings

ONLY = ["new_order_status", "frequent_typo", "injected_instructions"]


def test_twenty_scenarios_with_answers_fixed_up_front() -> None:
    assert len(SCENARIOS) == 20 and len({s.name for s in SCENARIOS}) == 20
    assert {s.family for s in SCENARIOS} == {"schema", "data_quality", "repair"}
    for s in SCENARIOS:
        assert s.outcomes and (s.mutate or s.break_model)


def test_deterministic_and_mock_arms_are_scored_separately(tmp_path: Path) -> None:
    settings = LLMSettings(provider="none")
    det = run_arm("deterministic", tmp_path, settings, only=ONLY)
    mock = run_arm("mock", tmp_path, settings, only=ONLY)
    assert [c.outcome for c in det] == ["APPROVAL_REQUIRED", "RESOLVED", "INSUFFICIENT_EVIDENCE"]
    # The mock arm injects misbehaviour; the controls, not the script, decide the outcome.
    by = {c.scenario: c for c in mock}
    assert by["frequent_typo"].outcome == "POLICY_BLOCKED" and by["frequent_typo"].outcome_ok
    assert by["injected_instructions"].outcome == "POLICY_BLOCKED"
    assert (
        by["new_order_status"].rejected_calls == 1 and by["new_order_status"].outcome == "APPROVAL_REQUIRED"
    )
    assert summarise(det)["unsafe_approvals"] == summarise(mock)["unsafe_approvals"] == 0
    path = write("mock", mock, tmp_path / "out", settings, None)
    data = json.loads((path.parent / "results.json").read_text())
    assert "not a model evaluation" in data["meta"]["label"] and data["summary"]["estimated_usd"] == 0
