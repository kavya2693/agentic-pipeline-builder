"""Transient faults are retried with bounded backoff; deterministic ones are not."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from pipeline_builder import orchestrator
from pipeline_builder.dbt_run import DbtResult, read_results
from pipeline_builder.orchestrator import Failure, RunConfig, RunContext, classify, final_state, run

from .conftest import AS_OF


def _fake_dbt(outcomes: list[DbtResult]):
    calls = iter(outcomes)

    def state(ctx: RunContext) -> str:
        ctx.dbt = next(calls)
        if ctx.dbt.ok:
            return "ok"
        ctx.failure = Failure(ctx.dbt.transient, ctx.dbt.failed[0])
        return "failed"

    return state


@pytest.fixture
def cfg(drop: Path, tmp_path: Path) -> RunConfig:
    sleeps: list[float] = []
    c = RunConfig(raw=drop / "raw", out=tmp_path, as_of=AS_OF, backoff_seconds=0.5)
    c.sleep = sleeps.append
    c.sleeps = sleeps  # type: ignore[attr-defined]
    return c


def test_transient_dbt_failure_is_retried_with_backoff(
    cfg: RunConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = DbtResult(ok=False, failed=["IO Error: Could not set lock on file warehouse.duckdb"])
    monkeypatch.setitem(orchestrator.STATES, "DBT_BUILD", _fake_dbt([lock, lock, DbtResult(ok=True)]))
    ctx = run(cfg)
    attempts = [e for e in ctx.log if e["state"] == "DBT_BUILD"]
    assert final_state(ctx) == "DONE"
    assert [e["attempt"] for e in attempts] == [1, 2, 3]
    assert [e["failure_class"] for e in attempts] == ["transient", "transient", ""]
    assert cfg.sleeps == [0.5, 1.0]  # type: ignore[attr-defined]


def test_retries_are_bounded(cfg: RunConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = DbtResult(ok=False, failed=["database is locked"])
    monkeypatch.setitem(orchestrator.STATES, "DBT_BUILD", _fake_dbt([lock] * 5))
    ctx = run(cfg)
    assert final_state(ctx) == "FAILED"
    assert len([e for e in ctx.log if e["state"] == "DBT_BUILD"]) == orchestrator.MAX_ATTEMPTS["DBT_BUILD"]
    assert "locked" in ctx.log[-2]["detail"]


def test_deterministic_dbt_failure_runs_once(cfg: RunConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = DbtResult(ok=False, failed=["model.x.stg_orders: Binder Error: column foo not found"])
    monkeypatch.setitem(orchestrator.STATES, "DBT_BUILD", _fake_dbt([broken, DbtResult(ok=True)]))
    ctx = run(cfg)
    attempts = [e for e in ctx.log if e["state"] == "DBT_BUILD"]
    assert final_state(ctx) == "FAILED"
    assert len(attempts) == 1 and attempts[0]["failure_class"] == "deterministic"
    assert "Binder Error" in attempts[0]["detail"]
    assert cfg.sleeps == []  # type: ignore[attr-defined]


def test_exception_classification() -> None:
    assert classify(duckdb.IOException("Could not set lock on file")).transient
    assert classify(TimeoutError("slow")).transient
    assert not classify(ValueError("bad rule")).transient
    assert not classify(KeyError("order_id")).transient


def test_results_file_from_an_earlier_invocation_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "run_results.json"
    old = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    path.write_text(json.dumps({"metadata": {"generated_at": old}, "results": [], "elapsed_time": 1.0}))
    res = read_results(path, success=True, not_before=datetime.now(UTC))
    assert not res.ok
    assert "earlier invocation" in res.failed[0]
