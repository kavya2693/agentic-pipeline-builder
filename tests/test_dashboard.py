"""Every dashboard page renders, with artifacts present and with none."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import pytest

from pipeline_builder import contracts
from pipeline_builder.agents.coordinator import context_from_batch, run_investigations, write_report
from pipeline_builder.agents.incidents import detect
from pipeline_builder.approvals import ApprovalStore
from pipeline_builder.dashboard.app import PAGES
from pipeline_builder.llm.pricing import Price
from pipeline_builder.llm.settings import LLMSettings
from pipeline_builder.observability import EventLog
from pipeline_builder.orchestrator import RunConfig, run

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
APP = str(Path(__file__).parents[1] / "src" / "pipeline_builder" / "dashboard" / "app.py")
AS_OF = date(2026, 2, 1)


def _render(root: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("PIPELINE_BUILDER_DATA", str(root))
    seen = []
    at = AppTest.from_file(APP, default_timeout=60).run()
    for page in PAGES:
        at.sidebar.radio[0].set_value(page).run()
        assert not at.exception, (page, at.exception)
        seen.append(at.title[0].value)
    return seen


def test_pages_render_without_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _render(tmp_path, monkeypatch) == list(PAGES)


def test_pages_render_real_artifacts(drop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gen = tmp_path / "generated"
    run(RunConfig(drop / "raw", gen, AS_OF, run_dbt=False, force=True))
    store = tmp_path / "contract"
    contracts.freeze(gen, store, "baseline")
    raw = tmp_path / "raw"
    shutil.copytree(drop / "raw", raw)
    ctx, fp = context_from_batch(raw, store, AS_OF)
    invs = run_investigations(
        ctx,
        detect(ctx, fp)[:3],
        None,
        LLMSettings(provider="none"),
        Price(0, 0),
        None,
        EventLog(gen / "investigations" / "r1" / "events.jsonl"),
        ApprovalStore(gen / "approvals.db"),
        fp,
    )
    write_report(gen / "investigations" / "r1", ctx, invs)
    assert _render(tmp_path, monkeypatch) == list(PAGES)
