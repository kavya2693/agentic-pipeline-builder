"""Children of quarantined parents: counted apart from source orphans, held or flagged by policy."""

from pathlib import Path

import duckdb
import pandas as pd
import pytest

from pipeline_builder.discovery import Catalog, ColumnSchema, ForeignKey, TableSchema
from pipeline_builder.integrity import reconcile, unresolved_parents
from pipeline_builder.orchestrator import RunConfig, RunContext, final_state, run

from .conftest import AS_OF


def _catalog() -> Catalog:
    customers = TableSchema(
        "customers",
        "customers.csv",
        3,
        [ColumnSchema("customer_id", "integer", is_identifier=True), ColumnSchema("email", "string")],
        ["customer_id"],
    )
    orders = TableSchema(
        "orders",
        "orders.csv",
        4,
        [
            ColumnSchema("order_id", "integer", is_identifier=True),
            ColumnSchema("customer_id", "integer", is_identifier=True),
            ColumnSchema("total", "decimal"),
        ],
        ["order_id"],
    )
    items = TableSchema(
        "items",
        "items.csv",
        2,
        [ColumnSchema("item_id", "integer"), ColumnSchema("order_id", "integer", is_identifier=True)],
        ["item_id"],
    )
    fks = [
        ForeignKey("orders", "customer_id", "customers", "customer_id", 1.0, True),
        ForeignKey("items", "order_id", "orders", "order_id", 1.0, True),
    ]
    return Catalog({"customers": customers, "orders": orders, "items": items}, fks)


FRAMES = {
    "customers": pd.DataFrame({"customer_id": ["1", "2", "3"], "email": ["a@x.io", None, "c@x.io"]}),
    "orders": pd.DataFrame(
        {
            "order_id": ["10", "11", "12", "13"],
            "customer_id": ["1", "2", "2", "99"],
            "total": ["5.00", "7.50", "2.50", "1.00"],
        }
    ),
    "items": pd.DataFrame({"item_id": ["100", "101"], "order_id": ["10", "11"]}),
}
# Customer 2 is quarantined (no email); order 13 points at a customer that never existed and is
# itself quarantined by its exists-in rule.
FLAGS = pd.DataFrame(
    [
        ("customers", 1, "email", "r1", "expect_column_values_to_not_be_null", "block"),
        ("orders", 3, "customer_id", "r2", "expect_column_values_to_exist_in", "block"),
    ],
    columns=["table", "row", "column", "rule_id", "expectation", "severity"],
)


def test_source_orphans_and_quarantine_breaks_are_counted_apart() -> None:
    report = {r["relationship"]: r for r in reconcile(_catalog(), FRAMES, FLAGS, "keep_flagged")}
    orders = report["orders.customer_id -> customers.customer_id"]
    assert orders["source_orphans"] == 1
    assert orders["broken_by_parent_quarantine"] == 2
    assert orders["parent_keys_quarantined"] == 1
    assert orders["impact"] == {"total": 10.0}


def test_keep_flagged_marks_direct_children_only() -> None:
    marked = unresolved_parents(_catalog(), FRAMES, FLAGS, "keep_flagged")
    assert marked["orders"] == {1, 2}
    assert marked["items"] == set()


def test_hold_cascades_to_grandchildren() -> None:
    held = unresolved_parents(_catalog(), FRAMES, FLAGS, "hold")
    assert held["orders"] == {1, 2}
    # Order 11 is held, so its item has no clean parent either.
    assert held["items"] == {1}


@pytest.fixture(scope="module", params=["keep_flagged", "hold"])
def policy_run(
    request: pytest.FixtureRequest, drop: Path, tmp_path_factory: pytest.TempPathFactory
) -> RunContext:
    out = tmp_path_factory.mktemp(f"policy_{request.param}")
    return run(RunConfig(raw=drop / "raw", out=out, as_of=AS_OF, parent_policy=request.param))


def test_sql_staging_matches_pandas_unresolved_rows(policy_run: RunContext) -> None:
    assert final_state(policy_run) == "DONE", policy_run.log
    held = policy_run.cfg.parent_policy == "hold"
    with duckdb.connect(str(policy_run.warehouse)) as con:
        for t, rows in policy_run.unresolved.items():
            if held and rows:
                sql = {r[0] for r in con.execute(f"select _row_id from main.stg_{t}__held").fetchall()}
                in_stg = con.execute(
                    f"select count(*) from main.stg_{t} where has_unresolved_parent"
                ).fetchone()
                assert in_stg == (0,), t
            else:
                sql = {
                    r[0]
                    for r in con.execute(
                        f"select _row_id from main.stg_{t} where has_unresolved_parent"
                    ).fetchall()
                }
            assert sql == rows, t
    assert any(policy_run.unresolved.values())
