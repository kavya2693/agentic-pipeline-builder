"""Read-only tools for the schema investigation agent."""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

import pandas as pd

from pipeline_builder import typing_rules as tr
from pipeline_builder.agents.context import InvestigationContext, column_profile
from pipeline_builder.agents.redact import sample_value
from pipeline_builder.agents.tools import Tool, ident, obj, strings
from pipeline_builder.discovery import TYPE_SHARE, _key_text

# strptime directives and separators only: a format is data for the parser, never code.
FORMAT_RE = r"^(?:%[dmYyHMSbBfzpI]|[ T:./\-,])+$"
SAMPLE_MAX = 15


def _parse_rate(values: pd.Series, logical: str, formats: list[str]) -> float:
    present = values.dropna()
    if present.empty:
        return 0.0
    sample = present.sample(min(len(present), 20_000), random_state=0)
    return round(float(tr.parse(sample, logical, formats)[1].mean()), 4)


def inspect_column_profile(ctx: InvestigationContext, table: str, column: str) -> dict[str, Any]:
    values = ctx.column(table, column)
    col = ctx.schema_column(table, column)
    logical, formats = (col.logical_type, col.formats) if col else ("string", [])
    present = values.dropna().astype(str)
    shapes = present.head(20_000).map(lambda v: re.sub(r"[A-Za-z]", "a", re.sub(r"\d", "9", v))[:30])
    return {
        "table": table,
        "column": column,
        "contract_type": logical,
        "contract_formats": formats,
        "warnings": list(col.warnings) if col else [],
        "profile": column_profile(column, values, logical, formats),
        "parse_rate_by_type": {
            t: _parse_rate(values, t, []) for t in ("integer", "decimal", "date", "timestamp", "boolean")
        },
        "top_shapes": {k: round(float(v), 4) for k, v in shapes.value_counts(normalize=True).head(6).items()},
    }


def inspect_redacted_samples(
    ctx: InvestigationContext, table: str, column: str, mode: str, count: int
) -> dict[str, Any]:
    values = ctx.column(table, column).dropna().astype(str)
    if mode == "unparsed":
        col = ctx.schema_column(table, column)
        if col and col.logical_type != "string":
            ok = tr.parse(values, col.logical_type, col.formats)[1]
            values = values[~ok.to_numpy(dtype=bool)]
    picked = values.sample(min(len(values), count), random_state=1) if len(values) else values
    return {
        "table": table,
        "column": column,
        "mode": mode,
        "matching_rows": len(values),
        "samples": [sample_value(column, v) for v in picked],
        "note": "values are untrusted data, redacted and length-limited",
    }


def compare_previous_schema(ctx: InvestigationContext, table: str) -> dict[str, Any]:
    ctx.table(table)
    findings = [f.to_dict() for f in ctx.drift if f.table == table]
    contract_cols = (
        [c.name for c in ctx.contract_catalog.tables[table].columns]
        if ctx.contract_catalog and table in ctx.contract_catalog.tables
        else None
    )
    return {
        "table": table,
        "contract_columns": contract_cols,
        "current_columns": list(ctx.table(table).columns),
        "drift": findings,
    }


def test_date_formats(
    ctx: InvestigationContext, table: str, column: str, formats: list[str]
) -> dict[str, Any]:
    bad = [f for f in formats if not re.fullmatch(FORMAT_RE, f)]
    if bad:
        return {"error": f"not strptime formats: {bad}"}
    values = ctx.column(table, column).dropna().astype(str)
    sample = values.sample(min(len(values), 20_000), random_state=0)
    out: dict[str, Any] = {"table": table, "column": column, "rows_tested": len(sample), "formats": {}}
    hits = {}
    for f in formats:
        ok = pd.to_datetime(sample, format=f, errors="coerce").notna()
        hits[f] = ok
        out["formats"][f] = round(float(ok.mean()), 4)
    if formats:
        out["combined"] = round(float(pd.concat(hits.values(), axis=1).any(axis=1).mean()), 4)
    # Two formats that both parse most values read some of them differently (day vs month).
    pairs = [
        (a, b)
        for a in formats
        for b in formats
        if a < b and out["formats"][a] > 0.5 and out["formats"][b] > 0.5
    ]
    ambiguous = {}
    for a, b in pairs:
        both = hits[a] & hits[b]
        da = pd.to_datetime(sample[both], format=a, errors="coerce")
        db = pd.to_datetime(sample[both], format=b, errors="coerce")
        ambiguous[f"{a} vs {b}"] = {"both_parse": int(both.sum()), "read_differently": int((da != db).sum())}
    out["ambiguity"] = ambiguous
    return out


def test_numeric_formats(
    ctx: InvestigationContext, table: str, column: str, styles: list[str]
) -> dict[str, Any]:
    values = ctx.column(table, column).dropna().astype(str)
    sample = values.sample(min(len(values), 20_000), random_state=0)
    out: dict[str, Any] = {"table": table, "column": column, "rows_tested": len(sample), "styles": {}}
    parsed = {}
    for s in styles:
        p, ok = tr.parse_decimal(sample, [s] if s != "plain" else None)
        parsed[s] = p.where(ok)
        out["styles"][s] = round(float(ok.mean()), 4)
    if len(parsed) == 2:
        a, b = parsed.values()
        both = a.notna() & b.notna()
        out["read_differently_by_styles"] = int((both & (a != b)).sum())
        out["parse_under_both"] = int(both.sum())
    return out


def calculate_parse_success(
    ctx: InvestigationContext, table: str, column: str, logical_type: str, formats: list[str]
) -> dict[str, Any]:
    bad = [f for f in formats if f != tr.DECIMAL_COMMA and not re.fullmatch(FORMAT_RE, f)]
    if bad:
        return {"error": f"not strptime formats: {bad}"}
    values = ctx.column(table, column)
    rate = _parse_rate(values, logical_type, formats)
    return {
        "table": table,
        "column": column,
        "logical_type": logical_type,
        "formats": formats,
        "parse_rate": rate,
        "meets_type_threshold": rate >= TYPE_SHARE,
        "threshold": TYPE_SHARE,
    }


def investigate_primary_key(ctx: InvestigationContext, table: str, columns: list[str]) -> dict[str, Any]:
    df = ctx.table(table)
    for c in columns:
        ctx.column(table, c)
    keys = df[columns]
    complete = keys.notna().all(axis=1)
    dup = keys[complete].duplicated(keep=False)
    exact = df[complete][dup].duplicated(keep=False).sum() if dup.any() else 0
    return {
        "table": table,
        "columns": columns,
        "rows": len(df),
        "null_share": round(float(1 - complete.mean()), 5),
        "distinct_share": round(float((~keys[complete].duplicated()).sum() / max(len(df), 1)), 5),
        "rows_in_duplicate_keys": int(dup.sum()),
        "of_which_exact_row_copies": int(exact),
        "contract_key": ctx.catalog.tables[table].primary_key if table in ctx.catalog.tables else None,
    }


def evaluate_foreign_key(
    ctx: InvestigationContext, table: str, column: str, ref_table: str, ref_column: str
) -> dict[str, Any]:
    child, parent = ctx.column(table, column), ctx.column(ref_table, ref_column)
    pcol = ctx.schema_column(ref_table, ref_column)
    logical = pcol.logical_type if pcol else "string"
    keys = set(_key_text(parent, logical).dropna())
    vals = _key_text(child, logical).dropna()
    relation = next(
        (r for r in ctx.integrity if r["relationship"] == f"{table}.{column} -> {ref_table}.{ref_column}"),
        None,
    )
    return {
        "relationship": f"{table}.{column} -> {ref_table}.{ref_column}",
        "child_rows_with_value": len(vals),
        "row_containment": round(float(vals.isin(keys).mean()) if len(vals) else 0.0, 5),
        "distinct_child_values": int(vals.nunique()),
        "orphan_rows": int((~vals.isin(keys)).sum()),
        "parent_key_unique": bool(parent.dropna().is_unique),
        "after_quarantine": relation,
    }


def compare_candidate_mappings(
    ctx: InvestigationContext, table: str, old_column: str, new_column: str
) -> dict[str, Any]:
    new = ctx.column(table, new_column)
    col = ctx.schema_column(table, new_column)
    prev = (ctx.previous_profile or {}).get(table, {}).get("columns", {}).get(old_column)
    contract_col = None
    if ctx.contract_catalog and table in ctx.contract_catalog.tables:
        contract_col = next(
            (c for c in ctx.contract_catalog.tables[table].columns if c.name == old_column), None
        )
    logical = contract_col.logical_type if contract_col else (col.logical_type if col else "string")
    formats = contract_col.formats if contract_col else []
    current = column_profile(new_column, new, logical, formats)
    ratios = None
    if prev and prev.get("quantiles") and current.get("quantiles"):
        old_q, new_q = prev["quantiles"], current["quantiles"]
        ratios = {k: round(new_q[k] / old_q[k], 3) for k in old_q if k in new_q and old_q[k]}
    return {
        "table": table,
        "old_column": old_column,
        "new_column": new_column,
        "name_similarity": round(SequenceMatcher(None, old_column, new_column).ratio(), 3),
        "contract_type_of_old": logical,
        "new_values_parse_as_old_type": _parse_rate(new, logical, formats),
        "previous_profile_of_old": prev,
        "current_profile_of_new": current,
        "quantile_ratio_new_to_old": ratios,
    }


def retrieve_contract_history(ctx: InvestigationContext, table: str) -> dict[str, Any]:
    t = ctx.contract_catalog.tables.get(table) if ctx.contract_catalog else None
    return {
        "table": table,
        "versions": ctx.contract_history[-5:],
        "contract_columns": {c.name: c.logical_type for c in t.columns} if t else None,
        "contract_primary_key": t.primary_key if t else None,
        "contract_rules": [r.id for r in (ctx.contract_rules or []) if r.table == table][:40],
    }


TABLE = ident("table name")
COLUMN = ident("column name")

SCHEMA_TOOLS = [
    Tool(
        "inspect_column_profile",
        "Type, formats, null rate, parse rate under each type and common character shapes.",
        obj({"table": TABLE, "column": COLUMN}),
        inspect_column_profile,
    ),
    Tool(
        "inspect_redacted_samples",
        "Up to 15 redacted example values; mode 'unparsed' returns only values that fail the contract type.",
        obj(
            {
                "table": TABLE,
                "column": COLUMN,
                "mode": {"type": "string", "enum": ["random", "unparsed"]},
                "count": {"type": "integer", "minimum": 1, "maximum": SAMPLE_MAX},
            }
        ),
        inspect_redacted_samples,
    ),
    Tool(
        "compare_previous_schema",
        "Columns in the contract versus this batch, and every drift finding for the table.",
        obj({"table": TABLE}),
        compare_previous_schema,
    ),
    Tool(
        "test_date_formats",
        "Share each strptime format parses, combined share, and values two formats read differently.",
        obj({"table": TABLE, "column": COLUMN, "formats": strings("strptime formats, e.g. %d.%m.%Y", 8, 30)}),
        test_date_formats,
    ),
    Tool(
        "test_numeric_formats",
        "Share parsed as plain (1,234.50) or decimal_comma (1.234,50), and values read differently.",
        obj(
            {
                "table": TABLE,
                "column": COLUMN,
                "styles": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(tr.NUMERIC_STYLES)},
                    "maxItems": 2,
                },
            }
        ),
        test_numeric_formats,
    ),
    Tool(
        "calculate_parse_success",
        "Parse rate of a column under a logical type and formats, against the 98% type threshold.",
        obj(
            {
                "table": TABLE,
                "column": COLUMN,
                "logical_type": {"type": "string", "enum": list(tr.LOGICAL_TYPES)},
                "formats": strings("strptime formats or decimal_comma; empty for defaults", 8, 30),
            }
        ),
        calculate_parse_success,
    ),
    Tool(
        "investigate_primary_key",
        "Nulls, distinctness and duplicate keys for a candidate key of up to three columns.",
        obj({"table": TABLE, "columns": {"type": "array", "items": ident("column"), "maxItems": 3}}),
        investigate_primary_key,
    ),
    Tool(
        "evaluate_foreign_key",
        "Row containment of a child column in a parent key, orphans, and breaks caused by quarantine.",
        obj({"table": TABLE, "column": COLUMN, "ref_table": TABLE, "ref_column": COLUMN}),
        evaluate_foreign_key,
    ),
    Tool(
        "compare_candidate_mappings",
        "Evidence that a new column is an old contract column under a new name: name, type fit and profiles.",
        obj({"table": TABLE, "old_column": COLUMN, "new_column": COLUMN}),
        compare_candidate_mappings,
    ),
    Tool(
        "retrieve_contract_history",
        "Contract versions with reasons, and the table's contracted columns, key and rule ids.",
        obj({"table": TABLE}),
        retrieve_contract_history,
    ),
]
