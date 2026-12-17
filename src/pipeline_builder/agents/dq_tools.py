"""Read-only tools for the data-quality investigation agent."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from pipeline_builder.agents.context import InvestigationContext, column_profile, numeric
from pipeline_builder.agents.redact import sample_value
from pipeline_builder.agents.tools import Tool, ident, obj, text
from pipeline_builder.builder import table_order
from pipeline_builder.validation import (
    GROUP_MAX_RATIO,
    GROUP_MIN_ROWS,
    Rule,
    _edit_distance,
    build_rules,
    run_rules,
)


def inspect_quarantine_summary(ctx: InvestigationContext, table: str | None) -> dict[str, Any]:
    if table is not None:
        ctx.table(table)
    summary = ctx.summary if table is None else ctx.summary[ctx.summary["table"] == table]
    flags = ctx.flags if table is None else ctx.flags[ctx.flags["table"] == table]
    by_rule = (
        flags.drop_duplicates(["table", "row", "rule_id"])
        .groupby(["rule_id", "severity"])
        .size()
        .sort_values(ascending=False)
        .head(12)
    )
    return {
        "tables": summary.to_dict(orient="records"),
        "top_rules": [
            {"rule_id": str(k[0]), "severity": str(k[1]), "rows": int(n)}  # type: ignore[index]
            for k, n in by_rule.items()
        ],
    }


def compare_historical_distributions(ctx: InvestigationContext, table: str, column: str) -> dict[str, Any]:
    col = ctx.schema_column(table, column)
    current = column_profile(
        column, ctx.column(table, column), col.logical_type if col else "string", col.formats if col else []
    )
    previous = (ctx.previous_profile or {}).get(table, {}).get("columns", {}).get(column)
    return {
        "table": table,
        "column": column,
        "current": current,
        "previous": previous,
        "has_history": previous is not None,
    }


def investigate_null_patterns(ctx: InvestigationContext, table: str, column: str) -> dict[str, Any]:
    df = ctx.table(table)
    is_null = ctx.column(table, column).isna()
    out: dict[str, Any] = {"table": table, "column": column, "null_rate": round(float(is_null.mean()), 5)}
    deciles = pd.Series(np.arange(len(df)) * 10 // max(len(df), 1), index=df.index)
    out["null_rate_by_file_position_decile"] = [round(float(v), 4) for v in is_null.groupby(deciles).mean()]
    by_group: dict[str, Any] = {}
    for c in df.columns:
        if c == column or df[c].nunique() > 12 or df[c].nunique() < 2:
            continue
        rates = is_null.groupby(df[c].fillna("<null>")).mean().sort_values(ascending=False)
        by_group[c] = {sample_value(c, str(k)): round(float(v), 4) for k, v in rates.head(4).items()}
        if len(by_group) >= 4:
            break
    out["null_rate_by_group"] = by_group
    return out


def evaluate_duplicate_records(ctx: InvestigationContext, table: str) -> dict[str, Any]:
    df = ctx.table(table)
    pk = ctx.catalog.tables[table].primary_key
    out: dict[str, Any] = {"table": table, "primary_key": pk, "rows": len(df)}
    if pk:
        dup_key = df.duplicated(subset=pk, keep="first") & df[pk].notna().all(axis=1)
        exact = df.duplicated(keep="first")
        pos = np.flatnonzero(dup_key.to_numpy())
        out.update(
            {
                "later_rows_with_repeated_key": int(dup_key.sum()),
                "of_which_exact_copies": int((dup_key & exact).sum()),
                "first_position_share": round(float(pos.min() / len(df)), 4) if len(pos) else None,
                "share_in_last_tenth_of_file": round(float((pos >= 0.9 * len(df)).mean()), 4)
                if len(pos)
                else None,
            }
        )
    return out


def inspect_relationship_failures(ctx: InvestigationContext, table: str, column: str) -> dict[str, Any]:
    ctx.column(table, column)
    rels = [r for r in ctx.integrity if r["relationship"].startswith(f"{table}.{column} ->")]
    orphan_flags = ctx.flags[
        (ctx.flags["table"] == table) & (ctx.flags["expectation"] == "expect_column_values_to_exist_in")
    ]
    rows = orphan_flags[orphan_flags["column"] == column]["row"].astype(int).head(10)
    examples = [sample_value(column, str(ctx.frames[table].loc[r, column])) for r in rows]
    return {"relationships": rels, "orphan_value_examples": examples}


def analyse_category_drift(ctx: InvestigationContext, table: str, column: str) -> dict[str, Any]:
    values = ctx.column(table, column).dropna().astype(str).str.strip().str.lower()
    share = values.value_counts(normalize=True)
    rule = next(
        (
            r
            for r in (ctx.contract_rules or ctx.rules)
            if r.table == table
            and r.column == column
            and r.expectation == "expect_column_values_to_be_in_set"
        ),
        None,
    )
    allowed = list(rule.kwargs["value_set"]) if rule else []
    prev = (
        (ctx.previous_profile or {}).get(table, {}).get("columns", {}).get(column, {}).get("top_values", {})
    )
    df = ctx.table(table)
    spread_cols = [c for c in df.columns if c != column and 2 <= df[c].nunique() <= 12][:2]
    unexpected = []
    for v, s in share.items():
        if v in allowed:
            continue
        nearest = min(allowed, key=lambda a: _edit_distance(str(v), a)) if allowed else None
        rows = values[values == v].index
        spread = {c: int(df.loc[rows, c].nunique()) for c in spread_cols}
        unexpected.append(
            {
                "value": sample_value(column, str(v)),
                "share": round(float(s), 5),
                "rows": len(rows),
                "nearest_allowed": nearest,
                "edit_distance": _edit_distance(str(v), nearest) if nearest else None,
                "seen_in_previous_batch": sample_value(column, str(v)) in prev,
                "distinct_values_of_other_columns": spread,
            }
        )
        if len(unexpected) >= 10:
            break
    return {
        "table": table,
        "column": column,
        "allowed": allowed,
        "current_top_shares": {
            sample_value(column, str(k)): round(float(v), 5) for k, v in share.head(12).items()
        },
        "previous_top_shares": prev,
        "unexpected_values": unexpected,
    }


def evaluate_numeric_outliers(
    ctx: InvestigationContext, table: str, column: str, method: str, group_by: str | None
) -> dict[str, Any]:
    x = numeric(ctx, table, column)
    out: dict[str, Any] = {"table": table, "column": column, "method": method, "rows": int(x.notna().sum())}
    if method == "group_median":
        if not group_by:
            return {"error": "group_median needs group_by"}
        g = ctx.column(table, group_by)
        med = x.groupby(g).transform("median")
        n = x.groupby(g).transform("count")
        ratio = (x / med).where(med > 0)
        # The same conditions as the contract's group-median rule, so the counts agree with it.
        flagged = g.notna() & (n >= GROUP_MIN_ROWS) & (ratio > GROUP_MAX_RATIO)
        out["flagged"] = int(flagged.sum())
        out["ratio_quantiles_of_flagged"] = (
            {k: round(float(v), 1) for k, v in ratio[flagged].quantile([0.1, 0.5, 0.9]).items()}
            if flagged.any()
            else {}
        )
        groups = g[flagged]
        out["groups_with_flags"] = int(groups.nunique())
        out["max_flags_in_one_group"] = int(groups.value_counts().max()) if len(groups) else 0
        out["share_of_flagged_values_that_are_100x_round"] = (
            round(float(((ratio[flagged] - 100).abs() < 3).mean()), 4) if flagged.any() else 0.0
        )
    else:
        logs = np.log(x.where(x > 0))
        if method == "log_mad":
            mad = (logs - logs.median()).abs().median() * 1.4826
            z = (logs - logs.median()) / mad if mad else logs * 0
            flagged = z > 5
        else:
            flagged = x > x.quantile(0.99) * 10
        out["flagged"] = int(flagged.sum())
    if out.get("flagged"):
        top = x[flagged].sort_values(ascending=False).head(5)
        out["largest_flagged"] = [round(float(v), 2) for v in top]
    out["column_p50_p99"] = [round(float(x.quantile(0.5)), 2), round(float(x.quantile(0.99)), 2)]
    return out


def compare_current_and_previous_rules(ctx: InvestigationContext, table: str) -> dict[str, Any]:
    df = ctx.table(table)
    contract = {r.id: r for r in (ctx.contract_rules or ctx.rules) if r.table == table}
    sub = ctx.catalog.__class__({table: ctx.catalog.tables[table]}, [])
    relearned = {r.id: r for r in build_rules(sub, {table: df})}
    changed = []
    for rid in sorted(set(contract) & set(relearned)):
        if contract[rid].kwargs != relearned[rid].kwargs:
            changed.append(
                {"rule_id": rid, "contract": contract[rid].kwargs, "relearned_now": relearned[rid].kwargs}
            )
    return {
        "table": table,
        "only_in_contract": sorted(set(contract) - set(relearned))[:20],
        "only_if_relearned_now": sorted(set(relearned) - set(contract))[:20],
        "changed": changed[:10],
        "note": "relearning from the current batch absorbs whatever is common in it, defects included",
    }


def simulate_rule_change(
    ctx: InvestigationContext, rule_id: str, change: str, value: str | None
) -> dict[str, Any]:
    rules = {r.id: r for r in ctx.rules}
    if rule_id not in rules:
        return {"error": f"unknown rule {rule_id!r}"}
    rule = rules[rule_id]
    kw = dict(rule.kwargs)
    severity = rule.severity
    if change == "add_value" and rule.expectation == "expect_column_values_to_be_in_set" and value:
        kw["value_set"] = sorted({*kw["value_set"], value.strip().lower()})
    elif change == "remove_value" and rule.expectation == "expect_column_values_to_be_in_set" and value:
        kw["value_set"] = [v for v in kw["value_set"] if v != value.strip().lower()]
    elif change == "set_max_ratio" and "max_ratio" in kw and value:
        kw["max_ratio"] = float(value)
    elif change == "set_severity" and value in ("block", "warn"):
        severity = value
    else:
        return {"error": f"change {change!r} does not apply to {rule.expectation}"}
    candidate = Rule(rule.id, rule.table, rule.expectation, rule.columns, kw, severity, rule.evidence)
    frames = {rule.table: ctx.frames[rule.table]}
    for r in (rule, candidate):
        if r.expectation == "expect_column_values_to_exist_in":
            frames[r.kwargs["ref_table"]] = ctx.frames[r.kwargs["ref_table"]]
    before = run_rules([rule], ctx.catalog, frames, ctx.batch_date_obj)
    after = run_rules([candidate], ctx.catalog, frames, ctx.batch_date_obj)
    return {
        "rule_id": rule_id,
        "change": change,
        "value": value,
        "rows_flagged_before": len(before),
        "rows_flagged_after": len(after),
        "severity_after": severity,
        "note": "simulation only; nothing is changed",
    }


def estimate_downstream_impact(ctx: InvestigationContext, table: str) -> dict[str, Any]:
    ctx.table(table)
    row = ctx.summary[ctx.summary["table"] == table].to_dict(orient="records")
    children = [r for r in ctx.integrity if r["relationship"].split(" -> ")[1].startswith(f"{table}.")]
    order = table_order(ctx.catalog)
    downstream = [t for t in order if any(f.ref_table == table for f in ctx.catalog.parents_of(t))]
    return {
        "table": table,
        "quarantine": row[0] if row else None,
        "child_relationships": children,
        "child_tables": downstream,
        "marts_reading_table": [f"dim_{table}", f"fct_{table}"] + [f"fct_{t}" for t in downstream],
    }


TABLE = ident("table name")
COLUMN = ident("column name")

DQ_TOOLS = [
    Tool(
        "inspect_quarantine_summary",
        "Rows, quarantined rows and rate per table, and the rules flagging most rows. null table = all.",
        obj({"table": ident("table name, or null for all", nullable=True)}),
        inspect_quarantine_summary,
    ),
    Tool(
        "compare_historical_distributions",
        "A column's profile in this batch next to the previous batch's profile, when one exists.",
        obj({"table": TABLE, "column": COLUMN}),
        compare_historical_distributions,
    ),
    Tool(
        "investigate_null_patterns",
        "Null rate overall, by position in the file and by low-cardinality columns.",
        obj({"table": TABLE, "column": COLUMN}),
        investigate_null_patterns,
    ),
    Tool(
        "evaluate_duplicate_records",
        "Rows repeating an earlier key, how many are exact copies, and where in the file they sit.",
        obj({"table": TABLE}),
        evaluate_duplicate_records,
    ),
    Tool(
        "inspect_relationship_failures",
        "Source orphans versus children of quarantined parents, with orphan examples.",
        obj({"table": TABLE, "column": COLUMN}),
        inspect_relationship_failures,
    ),
    Tool(
        "analyse_category_drift",
        "Values outside the allowed set: share, nearest allowed value, presence in the last batch.",
        obj({"table": TABLE, "column": COLUMN}),
        analyse_category_drift,
    ),
    Tool(
        "evaluate_numeric_outliers",
        "Flag counts and ratios for large values by method: group_median (needs group_by), log_mad or p99.",
        obj(
            {
                "table": TABLE,
                "column": COLUMN,
                "method": {"type": "string", "enum": ["group_median", "log_mad", "p99"]},
                "group_by": ident("grouping column for group_median, else null", nullable=True),
            }
        ),
        evaluate_numeric_outliers,
    ),
    Tool(
        "compare_current_and_previous_rules",
        "Contract rules for a table versus the rules that would be learned from this batch alone.",
        obj({"table": TABLE}),
        compare_current_and_previous_rules,
    ),
    Tool(
        "simulate_rule_change",
        "Rows a rule flags now and after a hypothetical change. Read-only: nothing is applied.",
        obj(
            {
                "rule_id": text("rule id", 120),
                "change": {
                    "type": "string",
                    "enum": ["add_value", "remove_value", "set_max_ratio", "set_severity"],
                },
                "value": text("new value, ratio or severity", 40, nullable=True),
            }
        ),
        simulate_rule_change,
    ),
    Tool(
        "estimate_downstream_impact",
        "Quarantine for a table, child relationships it breaks, child tables and marts that read it.",
        obj({"table": TABLE}),
        estimate_downstream_impact,
    ),
]
