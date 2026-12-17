"""Task bodies shared by the CLI and the generated Airflow DAG.

The DAG imports these rather than carrying its own copies, so a scheduled run and a local
run land and validate data with the same code. Each scheduled run first snapshots the drop;
landing and validation then read the snapshot and check every file's hash, so the rows that
were validated are the rows that were landed even if the source folder changes mid-run.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import yaml

from pipeline_builder.discovery import Catalog, parse_raw, table_name
from pipeline_builder.validation import read_rules, run_rules, summarise

MANIFEST = "manifest.json"


class DeterministicError(RuntimeError):
    """A failure caused by the data or the project. Retrying it unchanged gives the same result."""


class QuarantineThresholdError(DeterministicError):
    """A table would lose more rows to quarantine than the run allows."""


class BatchIntegrityError(DeterministicError):
    """A snapshot file is missing or its bytes no longer match the hash recorded for the run."""


class DbtTransientError(RuntimeError):
    """dbt failed for an environmental reason (lock, timeout); the scheduler may retry."""


def land_frame(con: duckdb.DuckDBPyConnection, table: str, df: pd.DataFrame) -> int:
    frame = df.copy()
    frame.insert(0, "_row_id", range(len(frame)))
    con.execute("create schema if not exists raw")
    con.register("landing", frame)
    cols = ", ".join(
        ["cast(_row_id as bigint) as _row_id"] + [f'cast("{c}" as varchar) as "{c}"' for c in df.columns]
    )
    con.execute(f"create or replace table raw.{table} as select {cols} from landing")
    con.unregister("landing")
    return len(frame)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot_batch(raw_dir: str, catalog_path: str, batch_dir: str) -> str:
    """Copy the catalog's files into batch_dir with a manifest of hashes. Returns the fingerprint.

    Re-running for the same batch_dir (a scheduler retry) reuses a complete snapshot instead of
    re-copying a source folder that may have changed since.
    """
    target = Path(batch_dir)
    manifest_path = target / MANIFEST
    if manifest_path.exists():
        return str(json.loads(manifest_path.read_text())["fingerprint"])
    catalog = Catalog.from_dict(yaml.safe_load(Path(catalog_path).read_text()))
    target.mkdir(parents=True, exist_ok=True)
    files: dict[str, dict[str, Any]] = {}
    for t, schema in catalog.tables.items():
        src = Path(raw_dir) / schema.file
        if not src.exists():
            raise BatchIntegrityError(f"source file {schema.file} for table {t} is missing from {raw_dir}")
        data = src.read_bytes()
        (target / schema.file).write_bytes(data)
        files[t] = {"file": schema.file, "sha256": _sha256(data), "bytes": len(data)}
    fingerprint = _sha256(
        "".join(f"{files[t]['file']}:{files[t]['sha256']}\n" for t in sorted(files)).encode()
    )
    # The manifest is written last and atomically: its presence means the snapshot is complete.
    tmp = manifest_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"fingerprint": fingerprint, "files": files}, indent=2))
    os.replace(tmp, manifest_path)
    return fingerprint


def read_verified(path: Path) -> bytes:
    """Read a snapshot file and check it against the manifest in the same folder."""
    manifest_path = path.parent / MANIFEST
    if not manifest_path.exists():
        raise BatchIntegrityError(f"no {MANIFEST} beside {path.name}; the batch was not snapshotted")
    entries = {e["file"]: e for e in json.loads(manifest_path.read_text())["files"].values()}
    if path.name not in entries:
        raise BatchIntegrityError(f"{path.name} is not part of the snapshot")
    if not path.exists():
        raise BatchIntegrityError(f"snapshot file {path.name} is missing")
    data = path.read_bytes()
    if _sha256(data) != entries[path.name]["sha256"]:
        raise BatchIntegrityError(f"{path.name} changed after it was snapshotted")
    return data


def land_source(
    path: str, table: str | None = None, warehouse: str = "warehouse.duckdb", verify: bool = False
) -> int:
    p = Path(path)
    data = read_verified(p) if verify else p.read_bytes()
    with duckdb.connect(warehouse) as con:
        return land_frame(con, table or table_name(p), parse_raw(p.name, data))


def validate_drop(
    raw_dir: str,
    catalog_path: str,
    rules_path: str,
    max_quarantine_rate: float = 0.05,
    batch_date: str | None = None,
) -> list[dict[str, Any]]:
    catalog = Catalog.from_dict(yaml.safe_load(Path(catalog_path).read_text()))
    rules = read_rules(Path(rules_path))
    verify = (Path(raw_dir) / MANIFEST).exists()
    frames = {}
    for t, s in catalog.tables.items():
        p = Path(raw_dir) / s.file
        if not p.exists():
            raise BatchIntegrityError(f"source file {s.file} for table {t} is missing from {raw_dir}")
        frames[t] = parse_raw(p.name, read_verified(p) if verify else p.read_bytes())
    when = date.fromisoformat(batch_date) if batch_date else None
    summary = summarise(run_rules(rules, catalog, frames, when), catalog)
    over = summary[summary["quarantine_rate"] > max_quarantine_rate]
    if len(over):
        raise QuarantineThresholdError(json.dumps(over.to_dict(orient="records")))
    return [{str(k): v for k, v in row.items()} for row in summary.to_dict(orient="records")]


def dbt_build(dbt_dir: str, warehouse: str, batch_date: str) -> dict[str, Any]:
    from pipeline_builder.dbt_run import run_dbt

    res = run_dbt(Path(dbt_dir), Path(warehouse), date.fromisoformat(batch_date))
    if res.ok:
        return {"models": dict(res.models), "tests": dict(res.tests), "warned": res.warned_tests}
    reason = res.error or "; ".join(res.failed[:5]) or "dbt build failed"
    if res.transient:
        raise DbtTransientError(reason)
    raise DeterministicError(reason)
