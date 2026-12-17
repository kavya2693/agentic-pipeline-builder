"""The run as an explicit state machine.

Each state is a function that does one job and returns an event; a transition table maps
(state, event) to the next state. Nothing calls the next step directly, so the order, the
stop conditions and the retry policy are all in the table and the log, not buried in a call
chain. docs/aws-mapping.md shows how the same table maps onto AWS Step Functions.

Every run gets an id, a fingerprint of the exact bytes it read, and its own folder under
<out>/runs/. The warehouse is stamped with the run id at landing, so checks that read it
afterwards can tell this run's tables from a previous run's.
"""

from __future__ import annotations

import json
import shutil
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from pipeline_builder import builder, contracts, describe, drift, integrity, validation
from pipeline_builder.dbt_run import TRANSIENT_MARKERS, DbtResult, run_dbt
from pipeline_builder.discovery import Catalog, SourceFile, batch_fingerprint, infer_catalog, load_batch
from pipeline_builder.runtime import DbtTransientError, land_frame


@dataclass
class RunConfig:
    raw: Path
    out: Path
    # The batch's effective date: the upper bound of every dynamic date window.
    as_of: date
    max_quarantine_rate: float = 0.05
    force: bool = False
    generate: describe.Generate | None = None
    run_dbt: bool = True
    # A contract store (versions + CURRENT) or a folder holding a reviewed catalog.yml and
    # rules.yml. When set, the run enforces that contract instead of re-learning it from
    # today's (possibly dirty) drop, and reports drift against it.
    contract: Path | None = None
    parent_policy: str = "keep_flagged"
    detect_drift: bool = True
    backoff_seconds: float = 1.0
    backoff_max_seconds: float = 30.0
    sleep: Callable[[float], None] = time.sleep


@dataclass
class Failure:
    transient: bool
    reason: str


@dataclass
class RunContext:
    cfg: RunConfig
    run_id: str = ""
    catalog: Catalog | None = None
    frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    files: dict[str, SourceFile] = field(default_factory=dict)
    fingerprint: str = ""
    contract_version: str | None = None
    rules: list[validation.Rule] = field(default_factory=list)
    flags: pd.DataFrame | None = None
    summary: pd.DataFrame | None = None
    drift: list[drift.DriftFinding] = field(default_factory=list)
    integrity: list[dict[str, Any]] = field(default_factory=list)
    unresolved: dict[str, set[int]] = field(default_factory=dict)
    descriptions: describe.Descriptions | None = None
    plan: builder.BuildPlan | None = None
    dbt: DbtResult | None = None
    failure: Failure | None = None
    log: list[dict[str, Any]] = field(default_factory=list)

    @property
    def warehouse(self) -> Path:
        return self.cfg.out / "warehouse.duckdb"

    @property
    def dbt_dir(self) -> Path:
        return self.cfg.out / "dbt"

    @property
    def run_dir(self) -> Path:
        return self.cfg.out / "runs" / self.run_id


Handler = Callable[[RunContext], str]


def new_run_id() -> str:
    return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"


def discover_state(ctx: RunContext) -> str:
    loaded = load_batch(ctx.cfg.raw)
    if ctx.cfg.contract is not None:
        catalog, contract_rules = contracts.load(ctx.cfg.contract)
        ctx.contract_version = contracts.current_version(ctx.cfg.contract)
        by_file = {f.file: t for t, (_, _, f) in loaded.items()}
        missing = [s.file for s in catalog.tables.values() if s.file not in by_file]
        if missing:
            ctx.failure = Failure(False, f"contract files missing from the batch: {', '.join(missing)}")
            return "empty"
        all_frames = {t: df for t, (_, df, _) in loaded.items()}
        ctx.frames = {t: all_frames[by_file[s.file]] for t, s in catalog.tables.items()}
        ctx.files = {t: loaded[by_file[s.file]][2] for t, s in catalog.tables.items()}
        for t, df in ctx.frames.items():
            catalog.tables[t].row_count = len(df)
        ctx.catalog = catalog
        if ctx.cfg.detect_drift:
            current = infer_catalog({t: (p.name, df) for t, (p, df, _) in loaded.items()})
            ctx.drift = drift.compare(catalog, contract_rules, current, all_frames)
    else:
        ctx.frames = {t: df for t, (_, df, _) in loaded.items()}
        ctx.files = {t: f for t, (_, _, f) in loaded.items()}
        ctx.catalog = infer_catalog({t: (p.name, df) for t, (p, df, _) in loaded.items()})
    ctx.fingerprint = batch_fingerprint(ctx.files)
    ctx.catalog.write(ctx.cfg.out / "catalog.yml")
    if not ctx.catalog.tables:
        ctx.failure = Failure(False, f"no supported source files in {ctx.cfg.raw}")
        return "empty"
    if drift.breaking(ctx.drift):
        ctx.failure = Failure(False, "breaking schema drift against the contract")
        return "drift"
    return "ok"


def validate_state(ctx: RunContext) -> str:
    assert ctx.catalog is not None
    if ctx.cfg.contract is not None:
        ctx.rules = contracts.load(ctx.cfg.contract)[1]
    else:
        ctx.rules = validation.build_rules(ctx.catalog, ctx.frames)
    validation.write_rules(ctx.rules, ctx.cfg.out / "rules.yml")
    ctx.flags = validation.run_rules(ctx.rules, ctx.catalog, ctx.frames, ctx.cfg.as_of)
    ctx.summary = validation.summarise(ctx.flags, ctx.catalog)
    ctx.integrity = integrity.reconcile(ctx.catalog, ctx.frames, ctx.flags, ctx.cfg.parent_policy)
    ctx.unresolved = integrity.unresolved_parents(ctx.catalog, ctx.frames, ctx.flags, ctx.cfg.parent_policy)
    over = ctx.summary["quarantine_rate"] > ctx.cfg.max_quarantine_rate
    if over.any() and not ctx.cfg.force:
        tables = ", ".join(ctx.summary.loc[over, "table"])
        ctx.failure = Failure(False, f"quarantine above {ctx.cfg.max_quarantine_rate:.1%} in {tables}")
        return "too_many_rejects"
    return "ok"


def build_state(ctx: RunContext) -> str:
    assert ctx.catalog is not None
    ctx.descriptions = describe.describe(ctx.catalog, ctx.rules, ctx.cfg.generate)
    ctx.plan = builder.write_dbt_project(
        ctx.dbt_dir, ctx.catalog, ctx.rules, ctx.descriptions, ctx.warehouse.resolve(), ctx.cfg.parent_policy
    )
    builder.write_airflow_dag(
        ctx.cfg.out / "airflow" / "dags",
        ctx.catalog,
        ctx.cfg.raw.resolve(),
        ctx.warehouse.resolve(),
        ctx.dbt_dir.resolve(),
        (ctx.cfg.out / "rules.yml").resolve(),
        (ctx.cfg.out / "catalog.yml").resolve(),
        ctx.cfg.max_quarantine_rate,
    )
    (ctx.dbt_dir / "build_info.json").write_text(json.dumps(_stamp(ctx), indent=2))
    return "ok"


def _stamp(ctx: RunContext) -> dict[str, Any]:
    return {
        "run_id": ctx.run_id,
        "fingerprint": ctx.fingerprint,
        "batch_date": ctx.cfg.as_of.isoformat(),
        "contract_version": ctx.contract_version,
    }


def _reset(con: duckdb.DuckDBPyConnection) -> None:
    """Empty the warehouse in place. Deleting the file is not safe: a database still open in this
    process (dbt-duckdb keeps one between invocations) goes on writing to the deleted file."""
    schemas = con.execute(
        "select schema_name from information_schema.schemata where catalog_name = current_database() "
        "and schema_name not in ('main', 'information_schema', 'pg_catalog')"
    ).fetchall()
    for (schema,) in schemas:
        con.execute(f'drop schema if exists "{schema}" cascade')
    objects = con.execute(
        "select table_name, table_type from information_schema.tables "
        "where table_catalog = current_database() and table_schema = 'main'"
    ).fetchall()
    for name, kind in objects:
        con.execute(f'drop {"view" if kind == "VIEW" else "table"} if exists main."{name}" cascade')


def land_state(ctx: RunContext) -> str:
    with duckdb.connect(str(ctx.warehouse)) as con:
        _reset(con)
        for t, df in ctx.frames.items():
            land_frame(con, t, df)
        con.execute("create schema if not exists meta")
        con.execute(
            "create or replace table meta.run as select ? as run_id, ? as fingerprint",
            [ctx.run_id, ctx.fingerprint],
        )
    return "ok" if ctx.cfg.run_dbt else "skip_dbt"


def dbt_state(ctx: RunContext) -> str:
    ctx.dbt = run_dbt(ctx.dbt_dir, ctx.warehouse, ctx.cfg.as_of)
    if ctx.dbt.ok:
        return "ok"
    reason = ctx.dbt.error or "; ".join(ctx.dbt.failed[:3]) or "dbt build failed"
    ctx.failure = Failure(ctx.dbt.transient, reason)
    return "failed"


STATES: dict[str, Handler] = {
    "DISCOVER": discover_state,
    "VALIDATE": validate_state,
    "BUILD": build_state,
    "LAND": land_state,
    "DBT_BUILD": dbt_state,
}

TRANSITIONS: dict[tuple[str, str], str] = {
    ("DISCOVER", "ok"): "VALIDATE",
    ("DISCOVER", "empty"): "FAILED",
    ("DISCOVER", "drift"): "HALTED",
    ("VALIDATE", "ok"): "BUILD",
    ("VALIDATE", "too_many_rejects"): "HALTED",
    ("BUILD", "ok"): "LAND",
    ("LAND", "ok"): "DBT_BUILD",
    ("LAND", "skip_dbt"): "DONE",
    ("DBT_BUILD", "ok"): "DONE",
    ("DBT_BUILD", "failed"): "FAILED",
}
TERMINAL = {"DONE", "HALTED", "FAILED"}
# Only steps that touch an external process are retried, and only for transient faults:
# a rule that fails on the data, or a model that does not compile, fails the same way again.
MAX_ATTEMPTS = {"DBT_BUILD": 3, "LAND": 3}


def classify(exc: BaseException) -> Failure:
    text = f"{type(exc).__name__}: {exc}"
    transient = isinstance(exc, TimeoutError | ConnectionError | BlockingIOError | DbtTransientError) or (
        isinstance(exc, OSError | duckdb.IOException) and any(m in text.lower() for m in TRANSIENT_MARKERS)
    )
    return Failure(transient, text)


def run(cfg: RunConfig) -> RunContext:
    cfg.out.mkdir(parents=True, exist_ok=True)
    ctx = RunContext(cfg, run_id=new_run_id())
    ctx.run_dir.mkdir(parents=True, exist_ok=True)
    (cfg.out / "latest_run.json").write_text(json.dumps({"run_id": ctx.run_id, "final_state": "RUNNING"}))
    state = "DISCOVER"
    while state not in TERMINAL:
        attempts = MAX_ATTEMPTS.get(state, 1)
        event = "error"
        for attempt in range(1, attempts + 1):
            t0 = time.perf_counter()
            ctx.failure = None
            try:
                event = STATES[state](ctx)
            except Exception as exc:
                event = "error"
                ctx.failure = classify(exc)
                ctx.failure.reason += "\n" + "".join(traceback.format_exception_only(exc)).strip()
            retry = (
                ctx.failure is not None
                and ctx.failure.transient
                and event in ("error", "failed")
                and attempt < attempts
            )
            backoff = min(cfg.backoff_seconds * 2 ** (attempt - 1), cfg.backoff_max_seconds) if retry else 0.0
            ctx.log.append(
                {
                    "state": state,
                    "attempt": attempt,
                    "event": event,
                    "seconds": round(time.perf_counter() - t0, 2),
                    "detail": ctx.failure.reason.splitlines()[0] if ctx.failure else "",
                    "failure_class": (
                        ("transient" if ctx.failure.transient else "deterministic") if ctx.failure else ""
                    ),
                    "backoff_seconds": backoff,
                }
            )
            if not retry:
                break
            cfg.sleep(backoff)
        state = TRANSITIONS.get((state, event), "FAILED")
    ctx.log.append(
        {
            "state": state,
            "attempt": 1,
            "event": "end",
            "seconds": 0.0,
            "detail": "",
            "failure_class": "",
            "backoff_seconds": 0.0,
        }
    )
    _write_artifacts(ctx, state)
    return ctx


def _write_artifacts(ctx: RunContext, state: str) -> None:
    out, rd = ctx.cfg.out, ctx.run_dir
    (out / "run_state.json").write_text(json.dumps(ctx.log, indent=2))
    manifest = {
        **_stamp(ctx),
        "final_state": state,
        "raw": str(ctx.cfg.raw),
        "files": {t: asdict(f) for t, f in ctx.files.items()},
        "parent_policy": ctx.cfg.parent_policy,
    }
    (rd / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (rd / "run_state.json").write_text(json.dumps(ctx.log, indent=2))
    (rd / "drift.json").write_text(json.dumps([f.to_dict() for f in ctx.drift], indent=2, default=str))
    (rd / "integrity.json").write_text(json.dumps(ctx.integrity, indent=2))
    if ctx.summary is not None:
        (rd / "quarantine.json").write_text(json.dumps(ctx.summary.to_dict(orient="records"), indent=2))
    for name in ("catalog.yml", "rules.yml"):
        if (out / name).exists():
            shutil.copy2(out / name, rd / name)
    (out / "latest_run.json").write_text(json.dumps({"run_id": ctx.run_id, "final_state": state}))


def final_state(ctx: RunContext) -> str:
    return str(ctx.log[-1]["state"]) if ctx.log else "NOT_STARTED"


def warehouse_run_id(warehouse: Path) -> str | None:
    """The run that last landed this warehouse, or None if it predates run stamping."""
    # Not read_only: DuckDB refuses a second connection with a different mode in one process,
    # and dbt-duckdb may still hold one after an in-process build.
    with duckdb.connect(str(warehouse)) as con:
        try:
            row = con.execute("select run_id from meta.run").fetchone()
        except duckdb.CatalogException:
            return None
    return str(row[0]) if row else None
