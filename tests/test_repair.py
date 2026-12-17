"""A broken generated model is repaired in an isolated copy, and only applied after approval."""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path

import pytest

from pipeline_builder.agents.coordinator import context_from_run, run_investigations
from pipeline_builder.agents.incidents import detect
from pipeline_builder.approvals import ApprovalStore
from pipeline_builder.dbt_run import run_dbt
from pipeline_builder.llm.pricing import Price
from pipeline_builder.llm.settings import LLMSettings
from pipeline_builder.observability import EventLog
from pipeline_builder.orchestrator import RunConfig, RunContext, final_state, run

AS_OF = date(2026, 2, 1)


def _digest(folder: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*.sql")):
        h.update(p.read_bytes())
    return h.hexdigest()


@pytest.fixture(scope="module")
def broken(drop: Path, tmp_path_factory: pytest.TempPathFactory) -> RunContext:
    out = tmp_path_factory.mktemp("repair")
    cfg = RunConfig(drop / "raw", out, AS_OF, force=True)
    assert final_state(run(cfg)) == "DONE"
    model = next((out / "dbt" / "models").rglob("fct_orders.sql"))
    model.write_text(model.read_text().replace("ref('stg_orders')", "ref('stg_order')"))
    # Rebuild from the edited project, the way a hand edit would surface in the next run.
    ctx = run(RunConfig(drop / "raw", out, AS_OF, force=True))
    assert final_state(ctx) == "DONE"  # the builder regenerates models, so a fresh run heals itself
    model.write_text(model.read_text().replace("ref('stg_orders')", "ref('stg_order')"))
    ctx.dbt = run_dbt(ctx.dbt_dir, ctx.warehouse, AS_OF)
    assert not ctx.dbt.ok
    return ctx


def test_repair_is_validated_in_isolation_and_applied_only_after_approval(
    broken: RunContext, tmp_path: Path
) -> None:
    ictx = context_from_run(broken)
    [incident] = [i for i in detect(ictx, broken.fingerprint) if i.kind == "dbt_failure"]
    before = _digest(broken.dbt_dir)
    approvals = ApprovalStore(tmp_path / "a.db")
    [inv] = run_investigations(
        ictx,
        [incident],
        None,
        LLMSettings(provider="none"),
        Price(0, 0),
        None,
        EventLog(None),
        approvals,
        broken.fingerprint,
    )
    r = inv.results[-1]
    assert r.root_cause == "edited_model_bad_ref" and r.outcome == "APPROVAL_REQUIRED"
    assert r.verification["isolated_build_ok"]
    assert _digest(broken.dbt_dir) == before  # the real project is untouched until approval
    assert r.approval_id
    approvals.approve(r.approval_id, "reviewer")
    applied = approvals.apply(r.approval_id, "reviewer", dbt_dir=broken.dbt_dir)
    assert applied.status == "applied"
    assert run_dbt(broken.dbt_dir, broken.warehouse, AS_OF).ok
    approvals.rollback(r.approval_id, "reviewer", dbt_dir=broken.dbt_dir)
    assert _digest(broken.dbt_dir) == before
