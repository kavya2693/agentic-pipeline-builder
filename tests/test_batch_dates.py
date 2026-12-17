"""Date windows resolve against each batch's own date, in pandas, in SQL and in the DAG."""

import shutil
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from pipeline_builder import contracts, sql
from pipeline_builder.cli import sql_vs_pandas
from pipeline_builder.discovery import discover
from pipeline_builder.orchestrator import RunConfig, final_state, run
from pipeline_builder.validation import Rule, build_rules, date_bounds, read_rules, run_rules, write_rules

from .conftest import AS_OF

RULE = "orders__ordered_at__window"


def _window_rows(frames: dict[str, pd.DataFrame], batch: date, drop: Path) -> set[int]:
    catalog, _ = discover(drop / "raw")
    flags = run_rules(build_rules(catalog, frames), catalog, frames, batch)
    return set(flags.loc[flags["rule_id"] == RULE, "row"].astype(int))


@pytest.fixture(scope="module")
def frames(drop: Path) -> dict[str, pd.DataFrame]:
    return discover(drop / "raw")[1]


def test_generated_window_has_a_dynamic_upper_bound(drop: Path, frames: dict[str, pd.DataFrame]) -> None:
    catalog, _ = discover(drop / "raw")
    rule = next(r for r in build_rules(catalog, frames) if r.id == RULE)
    assert "max_value" not in rule.kwargs
    assert rule.kwargs["max_value_ref"] == "batch_date"
    assert date_bounds(rule, date(2026, 2, 2)) == ("1990-01-01", "2026-02-02")
    with pytest.raises(ValueError, match="batch date"):
        date_bounds(rule, None)


def test_consecutive_daily_batches_pass_and_future_rows_do_not(
    drop: Path, frames: dict[str, pd.DataFrame]
) -> None:
    orders = frames["orders"].copy()
    orders.loc[0, "ordered_at"] = "2026-02-02 09:15:00"  # valid in the next day's batch
    orders.loc[1, "ordered_at"] = "2026-02-03 09:15:00"  # in the future for that batch
    batch = {**frames, "orders": orders}
    flagged = _window_rows(batch, date(2026, 2, 2), drop)
    assert 0 not in flagged
    assert 1 in flagged
    # The bound frozen at the first day would have rejected the next day's valid row.
    assert 0 in _window_rows(batch, AS_OF, drop)


def test_backfill_accepts_its_own_dates_and_rejects_later_ones(
    drop: Path, frames: dict[str, pd.DataFrame]
) -> None:
    orders = frames["orders"].copy()
    orders.loc[0, "ordered_at"] = "2025-06-15 23:59:00"
    orders.loc[1, "ordered_at"] = "2025-06-20 10:00:00"
    flagged = _window_rows({**frames, "orders": orders}, date(2025, 6, 15), drop)
    assert 0 not in flagged
    assert 1 in flagged


def test_explicit_historical_boundary_is_kept(tmp_path: Path) -> None:
    hand_set = Rule(
        "t__d__window",
        "t",
        "expect_column_values_to_be_between",
        ["d"],
        {"min_value": "2020-01-01", "max_value": "2024-12-31"},
        evidence="programme closed at the end of 2024",
    )
    write_rules([hand_set], tmp_path / "rules.yml")
    [back] = read_rules(tmp_path / "rules.yml")
    assert back.kwargs == {"min_value": "2020-01-01", "max_value": "2024-12-31"}
    assert date_bounds(back, date(2026, 2, 2)) == ("2020-01-01", "2024-12-31")
    assert "2024-12-31" in sql.violation_expr(back)


def test_contract_written_before_dynamic_windows_is_migrated(tmp_path: Path) -> None:
    legacy = Rule(
        RULE,
        "orders",
        "expect_column_values_to_be_between",
        ["ordered_at"],
        {"min_value": "1990-01-01", "max_value": "2026-02-01"},
        evidence="dates must fall between 1990-01-01 and the run date 2026-02-01",
    )
    write_rules([legacy], tmp_path / "rules.yml")
    [back] = read_rules(tmp_path / "rules.yml")
    assert back.kwargs == {"min_value": "1990-01-01", "max_value_ref": "batch_date"}


def test_sql_window_reads_the_dbt_var() -> None:
    rule = Rule(
        RULE, "orders", "expect_column_values_to_be_between", ["ordered_at"], {"max_value_ref": "batch_date"}
    )
    assert 'var("batch_date")' in sql.violation_expr(rule)


def test_next_day_batch_through_frozen_contract_and_dbt(drop: Path, tmp_path: Path) -> None:
    first = run(RunConfig(raw=drop / "raw", out=tmp_path / "day1", as_of=AS_OF, run_dbt=False))
    store = tmp_path / "contracts"
    contracts.freeze(tmp_path / "day1", store, "first reviewed contract", first.run_id)

    raw2 = tmp_path / "raw2"
    shutil.copytree(drop / "raw", raw2)
    orders = pd.read_csv(raw2 / "orders.csv", dtype=str, keep_default_na=False)
    orders.loc[0, "ordered_at"] = "2026-02-02 09:15:00"
    orders.loc[1, "ordered_at"] = "2026-02-03 09:15:00"
    orders.to_csv(raw2 / "orders.csv", index=False)

    ctx = run(RunConfig(raw=raw2, out=tmp_path / "day2", as_of=date(2026, 2, 2), contract=store, force=True))
    assert final_state(ctx) == "DONE", ctx.log
    assert ctx.contract_version == "v0001"
    assert ctx.flags is not None
    window = set(ctx.flags.loc[ctx.flags["rule_id"] == RULE, "row"].astype(int))
    assert 0 not in window and 1 in window
    # The generated SQL resolved the same bound from the dbt var: quarantine sets agree exactly.
    for table, counts in sql_vs_pandas(ctx).items():
        assert counts["only_sql"] == 0 and counts["only_pandas"] == 0, (table, counts)
