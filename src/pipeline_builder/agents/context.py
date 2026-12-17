"""Everything an investigation may look at, held read-only, plus the profile of a batch.

Tools receive this object and nothing else: no paths chosen by the model, no database
handles, no write access to source data or contracts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from pipeline_builder import typing_rules as tr
from pipeline_builder.agents.redact import is_personal, sample_value
from pipeline_builder.dbt_run import DbtResult
from pipeline_builder.discovery import Catalog
from pipeline_builder.drift import DriftFinding
from pipeline_builder.validation import Rule

PROFILE_TOP = 25


class UnknownNameError(ValueError):
    pass


@dataclass
class InvestigationContext:
    run_id: str
    batch_date: str
    catalog: Catalog
    frames: dict[str, pd.DataFrame]
    rules: list[Rule]
    flags: pd.DataFrame
    summary: pd.DataFrame
    inferred: Catalog | None = None
    contract_catalog: Catalog | None = None
    contract_rules: list[Rule] | None = None
    contract_store: Path | None = None
    contract_version: str | None = None
    raw: Path | None = None
    contract_history: list[dict[str, Any]] = field(default_factory=list)
    previous_profile: dict[str, Any] | None = None
    drift: list[DriftFinding] = field(default_factory=list)
    integrity: list[dict[str, Any]] = field(default_factory=list)
    dbt: DbtResult | None = None
    dbt_dir: Path | None = None
    warehouse: Path | None = None
    workspace: Path | None = None
    batch_date_obj: Any = None

    def table(self, name: str) -> pd.DataFrame:
        if name not in self.frames:
            raise UnknownNameError(f"unknown table {name!r}; tables: {sorted(self.frames)}")
        return self.frames[name]

    def column(self, table: str, column: str) -> pd.Series:
        df = self.table(table)
        if column not in df.columns:
            raise UnknownNameError(f"unknown column {table}.{column}; columns: {list(df.columns)}")
        return df[column]

    def schema_column(self, table: str, column: str) -> Any:
        for cat in (self.catalog, self.inferred):
            if cat and table in cat.tables:
                for c in cat.tables[table].columns:
                    if c.name == column:
                        return c
        return None


def column_profile(name: str, values: pd.Series, logical: str, formats: list[str]) -> dict[str, Any]:
    present = values.dropna()
    n = max(len(values), 1)
    prof: dict[str, Any] = {
        "logical_type": logical,
        "null_rate": round(1 - len(present) / n, 5),
        "distinct": int(present.nunique()),
    }
    if logical in ("integer", "decimal"):
        parsed, ok = tr.parse(present, logical, formats)
        nums = pd.to_numeric(parsed[ok], errors="coerce").astype(float)
        if len(nums):
            levels = (1, 25, 50, 75, 99)
            prof["quantiles"] = {f"p{p}": round(float(nums.quantile(p / 100)), 4) for p in levels}
            prof["mean"] = round(float(nums.mean()), 4)
            prof["share_negative"] = round(float((nums < 0).mean()), 5)
    elif logical == "string" and not is_personal(name):
        norm = present.astype(str).str.strip().str.lower()
        if norm.nunique() <= 100:
            shares = norm.value_counts(normalize=True).head(PROFILE_TOP)
            prof["top_values"] = {sample_value(name, str(k)): round(float(v), 5) for k, v in shares.items()}
    elif logical in ("date", "timestamp"):
        parsed, ok = tr.parse(present, logical, formats)
        d = pd.to_datetime(parsed[ok])
        if len(d):
            prof["min"], prof["max"] = str(d.min().date()), str(d.max().date())
    return prof


def profile_batch(catalog: Catalog, frames: dict[str, pd.DataFrame]) -> dict[str, Any]:
    """Aggregate statistics only: no row values except the shares of low-cardinality, non-personal codes."""
    return {
        t: {
            "rows": len(frames[t]),
            "columns": {
                c.name: column_profile(c.name, frames[t][c.name], c.logical_type, c.formats)
                for c in s.columns
            },
        }
        for t, s in catalog.tables.items()
        if t in frames
    }


def numeric(ctx: InvestigationContext, table: str, column: str) -> pd.Series:
    col = ctx.schema_column(table, column)
    values = ctx.column(table, column)
    logical = col.logical_type if col and col.logical_type in ("integer", "decimal") else "decimal"
    parsed, ok = tr.parse(values.where(values.notna(), ""), logical, col.formats if col else [])
    return pd.Series(
        np.where(ok, pd.to_numeric(parsed, errors="coerce"), np.nan), index=values.index, dtype=float
    )
