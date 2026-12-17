"""Drift between a reviewed contract and a new batch is classified, and breaking drift halts the run."""

import shutil
from pathlib import Path

import pandas as pd
import pytest

from pipeline_builder import contracts
from pipeline_builder.discovery import discover, infer_catalog
from pipeline_builder.drift import compare
from pipeline_builder.orchestrator import RunConfig, final_state, run
from pipeline_builder.validation import build_rules

from .conftest import AS_OF


@pytest.fixture(scope="module")
def base(drop: Path):  # type: ignore[no-untyped-def]
    catalog, frames = discover(drop / "raw")
    return catalog, build_rules(catalog, frames), frames


def _kinds(base, frames: dict[str, pd.DataFrame]) -> dict[tuple[str, str, str], object]:  # type: ignore[no-untyped-def]
    catalog, rules, old = base
    current = infer_catalog({t: (catalog.tables[t].file, df) for t, df in frames.items()})
    return {(f.kind, f.table, f.column): f for f in compare(catalog, rules, current, frames, old)}


def test_unchanged_batch_has_no_breaking_drift(base) -> None:  # type: ignore[no-untyped-def]
    found = _kinds(base, base[2])
    assert not [f for f in found.values() if f.breaking]  # type: ignore[attr-defined]


def test_columns_added_removed_and_renamed(base) -> None:  # type: ignore[no-untyped-def]
    orders = base[2]["orders"].rename(columns={"order_total": "order_amount"}).drop(columns=["discount_code"])
    orders["loyalty_tier"] = "gold"
    found = _kinds(base, {**base[2], "orders": orders})
    rename = found[("column_renamed_candidate", "orders", "order_total")]
    assert rename.current == "order_amount" and rename.breaking  # type: ignore[attr-defined]
    assert found[("column_removed", "orders", "discount_code")].breaking  # type: ignore[attr-defined]
    assert not found[("column_added", "orders", "loyalty_tier")].breaking  # type: ignore[attr-defined]


def test_new_date_and_number_encodings_are_breaking_and_explained(base) -> None:  # type: ignore[no-untyped-def]
    customers = base[2]["customers"].copy()
    d = pd.to_datetime(customers["signup_date"], format="mixed", errors="coerce")
    customers["signup_date"] = d.dt.strftime("%d.%m.%Y").where(d.notna(), None)
    orders = base[2]["orders"].copy()
    num = pd.to_numeric(orders["order_total"].str.replace(r"[$,]", "", regex=True), errors="coerce")
    orders["order_total"] = num.map(
        lambda x: f"{x:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    )
    found = _kinds(base, {**base[2], "customers": customers, "orders": orders})
    date_drift = found[("format_changed", "customers", "signup_date")]
    money_drift = found[("format_changed", "orders", "order_total")]
    assert date_drift.breaking and money_drift.breaking  # type: ignore[attr-defined]
    assert "date_like_unrecognised" in date_drift.evidence  # type: ignore[attr-defined]
    assert "number_like_unrecognised" in money_drift.evidence  # type: ignore[attr-defined]


def test_nulls_categories_and_keys(base) -> None:  # type: ignore[no-untyped-def]
    orders = base[2]["orders"].copy()
    orders.loc[orders.index[:300], "customer_id"] = None
    orders.loc[orders.index[300:500], "status"] = "on_hold"
    orders.loc[orders.index[1:], "order_id"] = orders["order_id"].iloc[0]
    found = _kinds(base, {**base[2], "orders": orders})
    assert ("nullability_changed", "orders", "customer_id") in found
    category = found[("unexpected_category", "orders", "status")]
    assert "on_hold" in category.current  # type: ignore[attr-defined]
    assert ("primary_key_changed", "orders", "order_id") in found
    assert any(k[0] == "foreign_key_removed" for k in found)


def test_breaking_drift_halts_a_contract_run_before_validation(drop: Path, tmp_path: Path) -> None:
    run(RunConfig(raw=drop / "raw", out=tmp_path / "first", as_of=AS_OF, run_dbt=False))
    store = tmp_path / "contracts"
    contracts.freeze(tmp_path / "first", store, "initial")
    raw = tmp_path / "raw"
    shutil.copytree(drop / "raw", raw)
    df = pd.read_csv(raw / "orders.csv", dtype=str, keep_default_na=False)
    df.rename(columns={"order_total": "order_amount"}).to_csv(raw / "orders.csv", index=False)
    ctx = run(RunConfig(raw=raw, out=tmp_path / "next", as_of=AS_OF, contract=store))
    assert final_state(ctx) == "HALTED"
    assert [e["state"] for e in ctx.log] == ["DISCOVER", "HALTED"]
    assert any(f.kind == "column_renamed_candidate" for f in ctx.drift)
    assert (ctx.run_dir / "drift.json").exists()
