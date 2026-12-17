"""Source-file naming, fingerprints and snapshot integrity."""

import json
from pathlib import Path

import pytest

from pipeline_builder.discovery import SourceNameCollisionError, check_collisions, discover
from pipeline_builder.orchestrator import RunConfig, final_state, run
from pipeline_builder.runtime import BatchIntegrityError, land_source, read_verified, snapshot_batch

from .conftest import AS_OF


@pytest.mark.parametrize(
    "names",
    [
        ["orders-east.csv", "orders_east.csv"],
        ["orders.east.csv", "orders_east.json"],
        ["Orders.csv", "orders.csv"],
        ["ORDERS.CSV", "orders.jsonl"],
        ["orders.csv", "orders.parquet"],
        ["orders.json", "orders.jsonl", "orders.csv"],
    ],
)
def test_names_that_normalise_to_one_table_are_rejected(names: list[str]) -> None:
    with pytest.raises(SourceNameCollisionError) as err:
        check_collisions([Path(n) for n in names])
    for n in names:
        assert n in str(err.value)
    assert "'orders" in str(err.value)


def test_distinct_names_pass() -> None:
    check_collisions([Path("orders.csv"), Path("order_items.parquet"), Path("orders_east.csv")])


def test_collision_stops_the_run_before_anything_is_written(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "orders-east.csv").write_text("order_id,amount\n1,2.50\n")
    (raw / "orders_east.csv").write_text("order_id,amount\n9,1.00\n")
    out = tmp_path / "out"
    ctx = run(RunConfig(raw=raw, out=out, as_of=AS_OF))
    assert final_state(ctx) == "FAILED"
    assert "orders-east.csv, orders_east.csv -> table 'orders_east'" in ctx.log[0]["detail"]
    assert ctx.log[0]["failure_class"] == "deterministic"
    assert not (out / "catalog.yml").exists()
    assert not (out / "warehouse.duckdb").exists()


def test_snapshot_detects_a_file_changed_after_it_was_taken(drop: Path, tmp_path: Path) -> None:
    catalog, _ = discover(drop / "raw")
    catalog.write(tmp_path / "catalog.yml")
    batch = tmp_path / "batch"
    fp = snapshot_batch(str(drop / "raw"), str(tmp_path / "catalog.yml"), str(batch))
    manifest = json.loads((batch / "manifest.json").read_text())
    assert manifest["fingerprint"] == fp and len(manifest["files"]) == len(catalog.tables)
    assert read_verified(batch / "stores.csv")
    # A scheduler retry reuses the complete snapshot rather than re-reading the source folder.
    assert snapshot_batch(str(tmp_path / "nowhere"), str(tmp_path / "catalog.yml"), str(batch)) == fp

    with (batch / "stores.csv").open("a") as fh:
        fh.write("ST-9999,Late Store,north,AE,2026-01-01\n")
    with pytest.raises(BatchIntegrityError, match="changed after it was snapshotted"):
        land_source(str(batch / "stores.csv"), "stores", str(tmp_path / "w.duckdb"), verify=True)
