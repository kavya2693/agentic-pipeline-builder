"""Referential integrity after quarantine.

A child row can lose its parent in two different ways, and they need different owners:

- source orphan: the key is not in the parent file at all; the source system sent a bad
  reference, and the exists-in rule already quarantines the child.
- broken by quarantine: the parent row arrived but was itself quarantined, so a clean child
  now points at nothing clean. The child's own data is fine; fixing the parent fixes both.

This module counts both per relationship, measures the money attached where the child has
amount columns, and reproduces the staging models' has_unresolved_parent and hold logic in
pandas so the two can be compared row for row.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from pipeline_builder import typing_rules as tr
from pipeline_builder.builder import parent_links, table_order
from pipeline_builder.discovery import Catalog, _key_text


def blocked_rows(flags: pd.DataFrame) -> dict[str, set[int]]:
    blocked = flags[flags["severity"] == "block"]
    return {str(t): set(g["row"].astype(int)) for t, g in blocked.groupby("table")}


def unresolved_parents(
    catalog: Catalog, frames: dict[str, pd.DataFrame], flags: pd.DataFrame, policy: str
) -> dict[str, set[int]]:
    """Rows per table that staging marks has_unresolved_parent (and, under hold, holds back)."""
    blocked = blocked_rows(flags)
    links = parent_links(catalog)
    clean_keys: dict[tuple[str, str], set[str]] = {}
    unresolved: dict[str, set[int]] = {}
    for t in table_order(catalog):
        df = frames[t]
        clean = ~df.index.isin(list(blocked.get(t, set())))
        flagged = pd.Series(False, index=df.index)
        for fk in links[t]:
            parent = catalog.tables[fk.ref_table]
            logical = parent.column(fk.ref_column).logical_type
            keys = clean_keys[(fk.ref_table, fk.ref_column)]
            child = _key_text(df[fk.column], logical)
            flagged |= child.notna() & ~child.isin(keys)
        unresolved[t] = set(df.index[clean & flagged].astype(int))
        kept = clean & ~flagged if policy == "hold" else clean
        for c in catalog.tables[t].columns:
            if c.logical_type in ("integer", "string"):
                clean_keys[(t, c.name)] = set(_key_text(df.loc[kept, c.name], c.logical_type).dropna())
    return unresolved


def reconcile(
    catalog: Catalog, frames: dict[str, pd.DataFrame], flags: pd.DataFrame, policy: str
) -> list[dict[str, Any]]:
    blocked = blocked_rows(flags)
    held = unresolved_parents(catalog, frames, flags, policy)
    report: list[dict[str, Any]] = []
    for fk in catalog.foreign_keys:
        child_df, parent_df = frames[fk.table], frames[fk.ref_table]
        logical = catalog.tables[fk.ref_table].column(fk.ref_column).logical_type
        child = _key_text(child_df[fk.column], logical)
        parent_all = set(_key_text(parent_df[fk.ref_column], logical).dropna())
        parent_ok_mask = ~parent_df.index.isin(list(blocked.get(fk.ref_table, set())))
        parent_clean = set(_key_text(parent_df.loc[parent_ok_mask, fk.ref_column], logical).dropna())
        child_clean = pd.Series(
            ~child_df.index.isin(list(blocked.get(fk.table, set()))), index=child_df.index
        )
        present = child.notna()
        source_orphan = present & ~child.isin(parent_all)
        broken = child_clean & present & child.isin(parent_all) & ~child.isin(parent_clean)
        entry: dict[str, Any] = {
            "relationship": f"{fk.table}.{fk.column} -> {fk.ref_table}.{fk.ref_column}",
            "child_rows": len(child_df),
            "source_orphans": int(source_orphan.sum()),
            "broken_by_parent_quarantine": int(broken.sum()),
            "parent_keys_quarantined": int(child[broken].nunique()),
            "policy": policy,
            "held_rows": len(held.get(fk.table, set())) if policy == "hold" else 0,
            "impact": _amounts(catalog, fk.table, child_df, broken),
        }
        report.append(entry)
    return report


def _amounts(catalog: Catalog, table: str, df: pd.DataFrame, mask: pd.Series) -> dict[str, float]:
    """Sum of each amount-like column over the affected rows: the money that marts cannot attribute."""
    out: dict[str, float] = {}
    schema = catalog.tables[table]
    for c in schema.columns:
        if c.logical_type != "decimal" or c.is_identifier or c.name in schema.primary_key:
            continue
        parsed, ok = tr.parse(
            df.loc[mask, c.name].where(df.loc[mask, c.name].notna(), ""), "decimal", c.formats
        )
        out[c.name] = round(float(parsed[ok].sum()), 2)
    return out
